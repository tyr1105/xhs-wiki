"""LLM Wiki 整理失败后的自动重新排队（v0.4.3）。

背景：LLM Wiki 自己重试 3 次就放弃，任务停在「失败」；它的接口和 MCP 都
不能重试整理任务，只有来源文件内容变了，它才会把失败任务改回待处理。
xhs-wiki 记下一次整理失败后，只要这条还有重试次数，就改写来源文件末尾
的标记让应用重新排队；密钥无效、余额不足另外提示用户处理。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from xhs_wiki import runner
from xhs_wiki.engines.llmwiki_app import project
from xhs_wiki.ledger import MAX_ATTEMPTS, Ledger

from test_runner import FIXED_NOW, FakeEngine, fake_items, nid
from test_y3_runner import make_rig  # noqa: F401  （pytest 夹具）


# ---------------------------------------------------------------------------
# 来源文件的重新整理标记
# ---------------------------------------------------------------------------

def _write_source(kb, note_id, text):
    path = project.source_path(kb, note_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_mark_appends_then_replaces_marker(tmp_path):
    # 第一次加一行标记；第二次换成新次数，不叠加，正文不变。
    path = _write_source(tmp_path, "n1", "---\ntitle: \"虚构\"\n---\n\n正文\n")
    before = project.file_sha256(path)
    assert project.mark_source_for_requeue(tmp_path, "n1", 1)
    first = path.read_text(encoding="utf-8")
    assert first.endswith("\n\n<!-- xhs-wiki 重新整理：第 1 次 -->\n")
    assert project.file_sha256(path) != before   # 内容确实变了，应用才会重新排队

    assert project.mark_source_for_requeue(tmp_path, "n1", 2)
    second = path.read_text(encoding="utf-8")
    assert second.count("xhs-wiki 重新整理") == 1
    assert second.endswith("<!-- xhs-wiki 重新整理：第 2 次 -->\n")
    assert second.startswith("---\ntitle: \"虚构\"\n---\n\n正文\n")


def test_mark_missing_source_returns_false(tmp_path):
    assert project.mark_source_for_requeue(tmp_path, "missing", 1) is False


# ---------------------------------------------------------------------------
# runner：记失败后按剩余次数重新排队
# ---------------------------------------------------------------------------

class RequeueEngine:
    """只记下 requeue_failed 调用的假引擎。"""

    def __init__(self):
        self.calls = []

    def requeue_failed(self, note_id, attempt):
        self.calls.append((note_id, attempt))
        return True


def _failed(code="llmwiki_ingest_failed"):
    return SimpleNamespace(status="partial", errors=[],
                           per_note={nid(0): {"status": "failed", "code": code}})


def test_failure_with_retries_left_is_requeued(tmp_path):
    engine = RequeueEngine()
    with Ledger(tmp_path / "ledger.sqlite3") as ledger:
        ledger.upsert_discovered(fake_items(1))
        ledger.advance(nid(0), "ingested")
        record = runner._base_record("generated-run", "manual", FIXED_NOW)
        runner._apply_distill(ledger, record, [nid(0)], _failed(), engine)
        assert ledger.get(nid(0))["stage"] == "ingested"
        assert engine.calls == [(nid(0), 2)]   # 第 1 次失败后排第 2 轮


def test_last_failure_is_not_requeued(tmp_path):
    # 用完次数（停在 failed:distill）就不再让应用整理，避免继续消耗额度。
    engine = RequeueEngine()
    with Ledger(tmp_path / "ledger.sqlite3") as ledger:
        ledger.upsert_discovered(fake_items(1))
        ledger.advance(nid(0), "ingested")
        record = runner._base_record("generated-run", "manual", FIXED_NOW)
        for _ in range(MAX_ATTEMPTS):
            runner._apply_distill(ledger, record, [nid(0)], _failed(), engine)
        assert ledger.get(nid(0))["stage"] == "failed:distill"
        assert [a for _, a in engine.calls] == list(range(2, MAX_ATTEMPTS + 1))


def test_engine_without_requeue_is_fine(tmp_path):
    # 轻量 Markdown 引擎没有 requeue_failed：照常记失败，不报错。
    with Ledger(tmp_path / "ledger.sqlite3") as ledger:
        ledger.upsert_discovered(fake_items(1))
        ledger.advance(nid(0), "ingested")
        record = runner._base_record("generated-run", "manual", FIXED_NOW)
        runner._apply_distill(ledger, record, [nid(0)], _failed(), object())
        assert ledger.get(nid(0))["attempts"] == 1


def test_requeue_error_does_not_break_run(tmp_path):
    class Broken:
        def requeue_failed(self, note_id, attempt):
            raise OSError("disk")
    with Ledger(tmp_path / "ledger.sqlite3") as ledger:
        ledger.upsert_discovered(fake_items(1))
        ledger.advance(nid(0), "ingested")
        record = runner._base_record("generated-run", "manual", FIXED_NOW)
        runner._apply_distill(ledger, record, [nid(0)], _failed(), Broken())
        assert ledger.get(nid(0))["attempts"] == 1


# ---------------------------------------------------------------------------
# 整轮运行：密钥无效、余额不足提示用户
# ---------------------------------------------------------------------------

class CodedFailEngine(FakeEngine):
    """distill 全部按给定错误代码失败的假引擎。"""

    def __init__(self, code):
        super().__init__()
        self.code = code

    def distill(self, note_ids):
        self.distill_calls.append(list(note_ids))
        return SimpleNamespace(status="partial", errors=[], per_note={
            i: {"status": "failed", "code": self.code} for i in note_ids})


@pytest.mark.parametrize("code", ["llmwiki_auth_failed", "llmwiki_quota"])
def test_auth_or_quota_failure_needs_user(make_rig, code):
    rig = make_rig(scan_items=fake_items(2), engine=CodedFailEngine(code))
    record = rig.run()
    assert record["result"] == "needs_user"
    codes = [item["code"] for item in rig.store.read_status()["needs_user"]]
    assert code in codes


def test_ordinary_failure_does_not_need_user(make_rig):
    rig = make_rig(scan_items=fake_items(2),
                   engine=CodedFailEngine("llmwiki_ingest_failed"))
    record = rig.run()
    assert record["result"] != "needs_user"
    assert not rig.store.read_status().get("needs_user")


# ---------------------------------------------------------------------------
# 来源文件不在时立即判失败（不再拖住整轮最多 60 分钟）
# ---------------------------------------------------------------------------

def test_distill_fails_fast_when_source_missing(tmp_path):
    from test_llmwiki_app import (
        cache_entry_for, make_engine, make_project, seed_ingested, touch,
        write_cache)

    engine, _app, kb = make_engine(tmp_path)
    make_project(kb)
    seed_ingested(engine, "xhs-test-001")
    pages = ["wiki/sources/source-1.md"]
    for rel in pages:
        touch(kb, rel)
    write_cache(kb, cache_entry_for(kb, "xhs-test-001", pages))
    # 第二条只在台账里，来源文件不存在（模拟早期版本导入、放在别处的笔记）。
    started = engine.monotonic()   # 入库时的逐条等待也会推进假时钟，从这里起算
    result = engine.distill(["xhs-test-001", "xhs-test-002"], timeout_s=3600)
    assert result.per_note["xhs-test-001"]["status"] == "ok"
    assert result.per_note["xhs-test-002"] == {
        "status": "failed", "code": "llmwiki_source_missing"}
    # 没有等到总时长：假时钟每次轮询前进 1 秒多，判完就返回。
    assert engine.monotonic() - started < 100
