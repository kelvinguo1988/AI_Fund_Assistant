"""周报叙事层回归 — 数字回查 / 标注 / 政策过滤 / 叙事降级（零网络零 LLM）"""

import sys, os
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.services import weekly_narrative as wn
from backend.services import weekly_report_service as wrs

FACTS = {
    "week_range": ["2026-11-23", "2026-11-29"],
    "indices": [{"name": "上证综指", "weekly_pct": 2.06},
                {"name": "创业板指", "weekly_pct": 10.48}],
    "sentiment": {"limit_up_count": 417},
    "sectors": {"net_total": 827.04},
    "valuation": {"pb_pct_all": 16.5},
}


class TestAuditNumbers:
    def test_all_verified(self):
        t = "上证综指 +2.06%，创业板指 +10.48%，涨停 417 只，主力净流入 827.04 亿。"
        a = wn.audit_numbers(t, FACTS)
        assert a["unverified"] == [] and a["coverage"] == 1.0

    def test_fabricated_numbers_caught(self):
        """外部周报里那些"看着很像真的"的数字——facts 里没有就必须抓出来"""
        t = "创业板指 PE 处 2010 年以来 0% 分位，主力净流入 651.19 亿，5382 只个股上涨。"
        a = wn.audit_numbers(t, FACTS)
        assert a["verified"] == 0 and a["checked"] == 4
        assert set(a["unverified"]) == {"2010", "0", "651.19", "5382"}
        assert a["coverage"] == 0.0

    def test_no_numbers_is_safe(self):
        a = wn.audit_numbers("本周市场普涨，情绪显著回暖。", FACTS)
        assert a["checked"] == 0 and a["coverage"] == 1.0

    def test_ordinal_numbers_not_counted(self):
        """中文序数不是数据，不计入对账"""
        a = wn.audit_numbers("第一和第二个观察", FACTS)
        assert a["checked"] == 0


class TestAnnotate:
    def test_does_not_split_verified_number(self):
        """回归：replace('0', ...) 曾把 +2.06% 切成 +2.0「未经核实」6%"""
        t = "上证综指 +2.06% 领涨。"
        assert wn.annotate_unverified(t, FACTS) == t

    def test_marks_only_unverified(self):
        t = "上证综指 +2.06% 领涨，但创业板 PE 仅 21 倍（0% 分位），涨停 417 只。"
        out = wn.annotate_unverified(t, FACTS)
        assert "+2.06%" in out and "417 只" in out
        assert "21「未经核实」" in out and "0「未经核实」%" in out
        assert out.count("「未经核实」") == 2

    def test_marks_consistent_with_audit(self):
        """标注处数 == 审计的未核实个数（两种操作共用同一判定）"""
        t = "PE 21 倍，0% 分位，651.19 亿，5382 只，涨 2.06%。"
        out = wn.annotate_unverified(t, FACTS)
        assert out.count("「未经核实」") == len(wn.audit_numbers(t, FACTS)["unverified"])

    def test_escapes_llm_output(self):
        """LLM 输出不可信：渲染层必须转义"""
        from backend.services.weekly_report_render import render_summary
        html = render_summary({}, {"text": "<script>x</script>", "audit": None,
                                   "model": "m", "error": ""})
        assert "<script>" not in html and "&lt;script&gt;" in html
        assert "AI 综述" in html


class TestCompactFacts:
    def test_new_blocks_in_daily_details_out(self):
        """给 LLM 的 facts：新块（美股 / 成交额 / 利率汇率 / 整体统计）要带上，
        逐日明细与全量行不带（控 token）"""
        import json

        facts = {
            "week_range": ["2026-12-07", "2026-12-13"],
            "indices": [{"name": "上证综指", "weekly_pct": 0.29, "last_close": 3606.49,
                       "prev_date": "2026-12-04", "daily": [{"date": "2026-12-07", "pct": 0.1}]}],
            "us_indices": [{"name": "纳斯达克", "weekly_pct": -0.5, "daily": []}],
            "turnover": {"days": [{"date": "2026-12-07"}], "week_total_yi": 77000.0,
                       "avg_yi": 15400.0, "prev_avg_yi": 18000.0, "wow_pct": -14.44},
            "macro": {"cn10y": {"value": 1.85, "chg": -5.0}, "us10y": None, "usdcny": None},
            "sectors": {"top": [{"name": "元件", "pct": 13.82, "net_flow": 30.0}],
                     "bottom": [{"name": "银行", "pct": -1.2}],
                     "count": 90, "up_count": 60, "down_count": 30, "net_total": -651.19},
            "sentiment": {"limit_up_count": 76},
            "valuation": {"pb_pct_all": 16.5},
            "pool": {"top": [{"code": "1", "name": "a", "weekly_pct": 9.0, "excess": 9.4}],
                   "bottom": [], "count": 2,
                   "stats": {"n": 2, "avg": 9.08, "excess": 9.48},
                   "rows": [{"name": "a"}, {"name": "b"}]},
            "sector_map": [],
        }
        slim = json.loads(wn._compact_facts(facts))
        assert slim["indices"][0] == {"name": "上证综指", "weekly_pct": 0.29, "last_close": 3606.49}
        assert slim["us_indices"] == [{"name": "纳斯达克", "weekly_pct": -0.5}]
        assert slim["turnover"] == {"week_total_yi": 77000.0, "avg_yi": 15400.0, "wow_pct": -14.44}
        assert slim["macro"]["cn10y"] == {"value": 1.85, "chg": -5.0}
        assert "net_total" not in slim["sectors"]           # 同花顺双边口径，不传给叙事
        assert slim["sectors"]["down_count"] == 30
        assert slim["pool"]["stats"]["avg"] == 9.08 and "rows" not in slim["pool"]
        assert "policy" not in slim                     # 未开启政策采集时不塞空块
