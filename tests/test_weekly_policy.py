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

    def test_each_item_carries_a_kind(self):
        out = wrs.filter_policy_titles(self.TITLES)
        assert {x["kind"] for x in out} == {"宏观/市场"}

    def test_industry_news_tagged_with_its_industry(self):
        out = wrs.filter_policy_titles([
            dict(date="2026-12-08", title="国产半导体设备获新突破"),
            dict(date="2026-12-09", title="多地出台人形机器人产业扶持方案"),
        ])
        assert [(x["title"], x["kind"]) for x in out] == [
            ("国产半导体设备获新突破", "产业:半导体"),
            ("多地出台人形机器人产业扶持方案", "产业:机器人"),
        ]

    def test_derivative_and_ceremonial_stories_dropped(self):
        """2026-12-06 那期把"最美医生代表见面会"当成了政策信号；同一事件的
        学习心得 / 反响报道也不收（事件本身那一条已经收了）"""
        out = wrs.filter_policy_titles([
            dict(date="2026-12-08", title="李强主持召开国务院常务会议 部署促消费工作"),
            dict(date="2026-12-08", title="中央经济工作会议精神在各地引发热烈反响"),
            dict(date="2026-12-09", title="国务院新闻办举行最美医生代表见面会"),
            dict(date="2026-12-09", title="多部门联合召开新闻发布会 答记者问"),
        ])
        assert [(x["title"], x["kind"]) for x in out] == [
            ("李强主持召开国务院常务会议 部署促消费工作", "宏观/市场"),
        ]

    def test_bare_ministry_words_no_longer_match(self):
        """裸的"国务院""金融"谁都会命中（见面会、发布会全中）——只认具体事件"""
        out = wrs.filter_policy_titles([
            dict(date="2026-12-08", title="国务院新闻办举行新闻发布会"),
            dict(date="2026-12-08", title="金融知识普及活动走进社区"),
            dict(date="2026-12-09", title="证监会就程序化交易管理规定公开征求意见"),
        ])
        assert [x["title"] for x in out] == ["证监会就程序化交易管理规定公开征求意见"]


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
    async def test_expired_credential_reads_as_actionable_reason(self, db_session):
        """线上 2026-12-12：模型走 Trae 凭证、refresh token 失效。报告里原先只写
        "模型调用失败: RuntimeError"，读者看不出该去重新登录"""
        class P:
            model_name = "deepseek-v4.1-flash"

            async def chat(self, **kw):
                raise RuntimeError(
                    'Trae CN 换 token 失败: HTTP 401 {"Error":"Token 无效：refresh token is invalid."}')
        r = await wn.narrate(db_session, {"indices": []}, provider=P())
        assert r["error"] == "模型凭证失效（凭证库模型需重新登录，或在系统设置里换一个模型）"
        assert "token" not in r["error"]            # 不回显原始报错

    def test_failure_reason_classes(self):
        import asyncio

        assert wn._failure_reason(RuntimeError("boom")) == "模型调用失败: RuntimeError"
        assert wn._failure_reason(asyncio.TimeoutError()) == "模型调用超时"
        assert wn._failure_reason(RuntimeError("request timeout after 25s")) == "模型调用超时"
        assert wn._failure_reason(RuntimeError("HTTP 401 Unauthorized")) == \
            "模型凭证失效（凭证库模型需重新登录，或在系统设置里换一个模型）"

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
