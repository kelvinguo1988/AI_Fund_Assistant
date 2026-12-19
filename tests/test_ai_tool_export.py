"""Agent 工具结果纪律（M7）回归 — 截断时落盘、不截断不落盘、清理、提示语

落盘目录用 `AGENT_TOOL_EXPORT_DIR` 环境变量指到 tmp_path，不碰开发目录。
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.ai import discipline
from backend.ai_tools import registry as reg


@pytest.fixture(autouse=True)
def _export_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TOOL_EXPORT_DIR", str(tmp_path))
    yield tmp_path
    for name in list(reg._REGISTRY):
        if name.startswith("_test_"):
            reg._REGISTRY.pop(name, None)


def _register(name, handler):
    reg.tool(name, "测试工具", {"type": "object", "properties": {}})(handler)


async def _run(name, args=None):
    return json.loads(await reg.execute_tool(None, name, args or {}))


class TestTruncation:
    async def test_row_truncation_saves_full_payload(self, _export_dir):
        async def _many(db, **kw):
            return {"rows": [{"i": i} for i in range(reg.MAX_TOOL_ROWS + 1)]}
        _register("_test_many", _many)
        out = await _run("_test_many")
        assert out["truncated"] is True
        assert out["rows_total"] == reg.MAX_TOOL_ROWS + 1
        assert len(out["data"]["rows"]) == reg.MAX_TOOL_ROWS
        assert out["saved_path"] and os.path.exists(out["saved_path"])
        saved = json.load(open(out["saved_path"], encoding="utf-8"))
        assert len(saved["rows"]) == reg.MAX_TOOL_ROWS + 1
        assert "全量在" in out["note"]

    async def test_char_truncation_saves_full_payload(self, _export_dir):
        async def _wide(db, **kw):
            return {"rows": [{"text": "x" * 200} for _ in range(200)]}
        _register("_test_wide", _wide)
        out = await _run("_test_wide")
        assert out["truncated"] is True
        assert out["preview"] and "缩小 days/codes 范围" in out["note"]
        assert out["saved_path"] and os.path.exists(out["saved_path"])

    async def test_small_result_is_not_saved(self, _export_dir):
        async def _small(db, **kw):
            return {"rows": [{"i": 1}]}
        _register("_test_small", _small)
        out = await _run("_test_small")
        assert out["truncated"] is False and "saved_path" not in out
        assert list(_export_dir.glob("*.json")) == []

    async def test_save_failure_does_not_break_call(self, _export_dir, monkeypatch):
        async def _many(db, **kw):
            return {"rows": [{"i": i} for i in range(reg.MAX_TOOL_ROWS + 1)]}
        _register("_test_many", _many)
        monkeypatch.setattr(reg, "_save_export", lambda name, payload: None)
        out = await _run("_test_many")
        assert out["truncated"] is True and out["saved_path"] is None
        assert "全量落盘失败" in out["note"]

    async def test_prune_keeps_latest(self, _export_dir):
        for i in range(reg.EXPORT_KEEP + 5):
            (_export_dir / f"f{i:03d}.json").write_text("{}", encoding="utf-8")
        reg._prune_exports(_export_dir)
        left = sorted(p.name for p in _export_dir.glob("*.json"))
        assert len(left) == reg.EXPORT_KEEP
        assert left[-1] == f"f{reg.EXPORT_KEEP + 4:03d}.json"


class TestPrompt:
    def test_truncation_rule_in_agent_prompt(self):
        text = discipline.AGENT_DISCIPLINE_EXTRA
        assert "saved_path" in text
        assert "主力净流入" in text
        assert "不作收益承诺" in text

    def test_agent_prompt_uses_the_constant(self):
        from backend.ai import agent_runner

        assert discipline.AGENT_DISCIPLINE_EXTRA in agent_runner.SYSTEM_PROMPT
