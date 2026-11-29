"""周报叙事层回归 — 数字回查 / 标注 / 政策过滤 / 叙事降级（零网络零 LLM）"""

import sys, os
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.services import weekly_narrative as wn
from datetime import date

from backend.services import weekly_calendar as wc


class TestRuleEvents:
    def test_first_friday(self):
        assert wc.first_friday(2026, 12) == date(2026, 12, 4)
        # 2026-11-01 是周日 → 第一个周五是 11-06
        assert wc.first_friday(2026, 11) == date(2026, 11, 6)

    def test_nfp_in_window(self):
        ev = wc.rule_events(date(2026, 11, 30), date(2026, 12, 6))
        assert len(ev) == 1
        assert ev[0]["date"] == "2026-12-04"
        assert ev[0]["confidence"] == "rule"
        assert "21:30" in ev[0]["detail"]   # 冬令时

    def test_nfp_out_of_window(self):
        # 11-23~11-29 这周没有第一个周五 (12 月的在 12-04)
        assert wc.rule_events(date(2026, 11, 23), date(2026, 11, 29)) == []

    def test_nfp_bj_time_dst(self):
        assert wc._nfp_bj_time(date(2026, 7, 3)) == "20:30"   # 夏令时
        assert wc._nfp_bj_time(date(2026, 1, 2)) == "21:30"   # 冬令时


class TestTableEvents:
    def test_fomc_timezone_shift(self):
        """决议美东 14:00 = 北京次日 03:00 → 北京日期是决议日 +1 天"""
        ev = wc.table_events(date(2026, 12, 8), date(2026, 12, 12))
        assert len(ev) == 1
        assert ev[0]["date"] == "2026-12-10"
        assert ev[0]["confidence"] == "table"
        assert "点阵图" in ev[0]["detail"]   # 12 月会议带 SEP

    def test_fomc_not_in_next_week(self):
        assert wc.table_events(date(2026, 11, 30), date(2026, 12, 6)) == []

    def test_unknown_year_yields_nothing(self):
        """表没维护的年份：不猜、不出事件"""
        assert wc.table_events(date(2031, 3, 1), date(2031, 3, 7)) == []


class TestRelease:
    @pytest.mark.asyncio
    async def test_parse_summary(self, monkeypatch):
        import pandas as pd
        df = pd.DataFrame({
            "解禁时间": ["2026-11-30", "2026-12-03"],
            "当日解禁股票家数": ["19", "1"],
            "实际解禁市值": [10364513107.86, float("nan")],
        })
        import akshare as ak
        from backend.data_sources import akshare_adapter as aa

        async def _call(self, func, *a, **k):
            return df
        monkeypatch.setattr(aa.AKShareAdapter, "_call", _call)
        r = await wc.release_events(date(2026, 11, 30), date(2026, 12, 6))
        assert r["total_count"] == 20
        assert r["total_value"] == 103.65       # 元 → 亿
        assert r["days"][1]["value_yi"] == 0.0   # NaN 不能传染求和

    @pytest.mark.asyncio
    async def test_source_failure_degrades(self, monkeypatch):
        from backend.data_sources import akshare_adapter as aa

        async def _call(self, func, *a, **k):
            raise RuntimeError("upstream down")
        monkeypatch.setattr(aa.AKShareAdapter, "_call", _call)
        r = await wc.release_events(date(2026, 11, 30), date(2026, 12, 6))
        assert r["days"] == [] and r["total_count"] is None
        assert "不可用" in r["note"]


class TestBuildCalendar:
    def test_merges_sources_sorted(self):
        rel = {"days": [{"date": "2026-11-30", "count": 19, "value_yi": 103.65}],
               "total_count": 19, "total_value": 103.65, "note": "n"}
        cal = wc.build_calendar(date(2026, 11, 29), release=rel)
        assert cal["range"] == ["2026-11-30", "2026-12-06"]
        assert [e["date"] for e in cal["events"]] == ["2026-12-04"]
        assert cal["events"][0]["confidence"] == "rule"
        assert cal["release"] is rel

    def test_render_marks_source(self):
        from backend.services.weekly_report_render import render_calendar, render_html
        cal = wc.build_calendar(date(2026, 11, 29), release={
            "days": [{"date": "2026-11-30", "count": 19, "value_yi": 103.65}],
            "total_count": 19, "total_value": 103.65, "note": "n"})
        html = render_calendar(cal)
        assert "规律推算" in html          # 来源标注
        assert "103.65" in html and "19" in html
        # 未启用时整块不出现
        assert render_calendar(None) == ""
        assert "下周事件日历" not in render_html({"week_range": ["a", "b"]})
