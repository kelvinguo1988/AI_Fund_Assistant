"""周报叙事层回归 — 数字回查 / 标注 / 政策过滤 / 叙事降级（零网络零 LLM）"""

import sys, os
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.services import weekly_narrative as wn
from backend.services import weekly_report_service as wrs



class TestPolicyFilter:
    TITLES = [
        dict(date="2026-11-27", title="李强主持召开国务院常务会议"),
        dict(date="2026-11-24", title="某地举办文化艺术晚会"),
        dict(date="2026-11-25", title="央行发布货币政策执行报告"),
    ]

    def test_matches_policy_drops_noise(self):
        out = wrs.filter_policy_titles(self.TITLES)
        titles = [x["title"] for x in out]
        assert len(out) == 2
        assert self.TITLES[0]["title"] in titles
        assert self.TITLES[1]["title"] not in titles

    def test_dedupe_and_sort(self):
        t = self.TITLES + [dict(date="2026-11-26", title=self.TITLES[0]["title"])]
        out = wrs.filter_policy_titles(t)
        assert out[0]["date"] == "2026-11-25"
        assert sum(1 for x in out if x["title"] == self.TITLES[0]["title"]) == 1


class TestNarrate:
    @pytest.mark.asyncio
    async def test_no_provider_returns_reason(self, db_session, monkeypatch):
        async def _none(_db):
            return None
        monkeypatch.setattr(wn, "_default_provider", _none)
        r = await wn.narrate(db_session, {"indices": []})
        assert r["text"] == "" and r["error"]

    @pytest.mark.asyncio
    async def test_provider_error_does_not_fake_text(self, db_session):
        class P:
            model_name = "fake"
            async def chat(self, **kw):
                raise RuntimeError("boom")
        r = await wn.narrate(db_session, {"indices": []}, provider=P())
        assert r["text"] == "" and "RuntimeError" in r["error"]

    @pytest.mark.asyncio
    async def test_fabricated_number_is_annotated(self, db_session):
        class P:
            model_name = "fake"
            async def chat(self, **kw):
                return "A +2.06%, B 651.19"
        facts = {"indices": [{"weekly_pct": 2.06}]}
        r = await wn.narrate(db_session, facts, provider=P())
        assert r["error"] == ""
        assert "+2.06%" in r["text"]
        assert "651.19" in r["audit"]["unverified"]
        assert r["audit"]["coverage"] == 0.5
        assert r["text"].count("「未经核实」") == 1
