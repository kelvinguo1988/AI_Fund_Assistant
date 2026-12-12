"""周报「下周关注」回归 — 官方日程表 / 规律推算 / 休市 / 解禁 / 编排（零网络）"""

import sys, os
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.services import weekly_calendar as wc


class TestTimeHelpers:
    def test_first_friday(self):
        assert wc.first_friday(2026, 12) == date(2026, 12, 4)
        # 2026-11-01 是周日 → 第一个周五是 11-06
        assert wc.first_friday(2026, 11) == date(2026, 11, 6)
        # 2026-05-01 本身是周五
        assert wc.first_friday(2026, 5) == date(2026, 5, 1)

    def test_us_0830_in_beijing_time(self):
        """美东 08:30 = 北京夏令时 20:30 / 冬令时 21:30（2026：03-08 ~ 11-01 为夏令时）"""
        assert wc._bj_0830_us(date(2026, 3, 8)) == "20:30"
        assert wc._bj_0830_us(date(2026, 7, 3)) == "20:30"
        assert wc._bj_0830_us(date(2026, 11, 1)) == "21:30"
        assert wc._bj_0830_us(date(2026, 12, 4)) == "21:30"
        assert wc._nfp_bj_time(date(2026, 12, 4)) == "21:30"    # 兼容旧调用

    def test_months_touching_crosses_year(self):
        assert wc._months_touching(date(2026, 12, 28), date(2027, 1, 3)) == [
            (2026, 12), (2027, 1)]
        assert wc._months_touching(date(2026, 12, 7), date(2026, 12, 13)) == [(2026, 12)]

    def test_next_trading_falls_back_to_weekend_skip(self):
        # 2026-12-20 是周日：没有日历时也要挪到周一，不能把 LPR 写在周日
        assert wc._next_trading(date(2026, 12, 20), None) == date(2026, 12, 21)
        # 日历里 12-21 休市 → 12-22
        assert wc._next_trading(date(2026, 12, 20), ["2026-12-22", "2026-12-23"]) == date(2026, 12, 22)
        # 日历没覆盖到（往后 10 天都没有）→ 退回只跳周末
        assert wc._next_trading(date(2026, 12, 17), []) == date(2026, 12, 17)


class TestNfp:
    def test_comes_from_official_table(self):
        ev = wc.nfp_events(date(2026, 11, 30), date(2026, 12, 6))
        assert [(e["date"], e["confidence"], e["impact"]) for e in ev] == [
            ("2026-12-04", "table", "high")]
        assert "21:30" in ev[0]["detail"] and ev[0]["related_us"] is True

    def test_not_first_friday_in_january(self):
        """非农不是"每月第一个周五"：2027 年 1 月因元旦顺延到 01-08。
        12-28~01-03 那周不能按规律推出一个 01-01 的假非农。"""
        assert wc.nfp_events(date(2026, 12, 28), date(2027, 1, 3)) == []
        ev = wc.nfp_events(date(2027, 1, 4), date(2027, 1, 10))
        assert [e["date"] for e in ev] == ["2027-01-08"] and ev[0]["confidence"] == "table"

    def test_out_of_window(self):
        assert wc.nfp_events(date(2026, 11, 23), date(2026, 11, 29)) == []

    def test_rule_only_where_table_has_no_entry(self, monkeypatch):
        monkeypatch.setattr(wc, "BLS_NFP_DATES", {})
        ev = wc.nfp_events(date(2026, 11, 30), date(2026, 12, 6))
        assert [(e["date"], e["confidence"]) for e in ev] == [("2026-12-04", "rule")]
        assert "第一个周五" in ev[0]["detail"]


class TestUsDataEvents:
    def test_cpi_ppi_pce_follow_official_schedules(self):
        got = wc.us_data_events(date(2026, 12, 7), date(2026, 12, 13))
        assert [(e["date"], e["title"], e["impact"]) for e in got] == [
            ("2026-12-10", "美国 CPI（11 月）", "mh")]

        got = wc.us_data_events(date(2026, 12, 14), date(2026, 12, 20))
        assert [(e["date"], e["title"], e["impact"]) for e in got] == [
            ("2026-12-15", "美国 PPI（11 月）", "mid")]

        # PCE 以 BEA 日程为准（11 月数据是 12-23）
        got = wc.us_data_events(date(2026, 12, 21), date(2026, 12, 27))
        assert [(e["date"], e["title"]) for e in got] == [("2026-12-23", "美国 PCE 物价指数（11 月）")]

    def test_all_us_related(self):
        for e in wc.us_data_events(date(2026, 11, 1), date(2027, 1, 31)):
            assert e["related_us"] is True and e["confidence"] == "table"


class TestFomc:
    def test_timezone_shift(self):
        """决议美东 14:00 = 北京次日 03:00 → 北京日期是决议日 +1 天"""
        ev = wc.table_events(date(2026, 12, 8), date(2026, 12, 12))
        assert len(ev) == 1
        assert ev[0]["date"] == "2026-12-10"
        assert ev[0]["confidence"] == "table" and ev[0]["impact"] == "high"
        assert "点阵图" in ev[0]["detail"]   # 12 月会议带 SEP

    def test_not_in_next_week(self):
        assert wc.table_events(date(2026, 11, 30), date(2026, 12, 6)) == []

    def test_2027_table(self):
        ev = wc.table_events(date(2027, 3, 14), date(2027, 3, 20))
        assert [e["date"] for e in ev] == ["2027-03-18"] and "点阵图" in ev[0]["detail"]
        ev = wc.table_events(date(2027, 1, 1), date(2027, 12, 31))
        assert len(ev) == 8

    def test_unknown_year_yields_nothing(self):
        """表没维护的年份：不猜、不出事件"""
        assert wc.table_events(date(2031, 3, 1), date(2031, 3, 7)) == []


class TestCnRuleEvents:
    def test_month_end_week_only_pmi(self):
        # 11-30~12-06：11 月 PMI 在月末最后一天；LPR / 经济数据 / 金融数据都不在这周
        ev = wc.cn_rule_events(date(2026, 11, 30), date(2026, 12, 6))
        assert [(e["date"], e["title"], e["impact"]) for e in ev] == [
            ("2026-11-30", "官方制造业 PMI（11 月）", "mid")]
        assert ev[0]["confidence"] == "rule" and "09:30" in ev[0]["detail"]

    def test_lpr_on_sunday_moves_to_monday(self):
        # 2026-12-20 是周日 → LPR 报价顺延到 12-21
        ev = wc.cn_rule_events(date(2026, 12, 14), date(2026, 12, 27))
        assert [e["date"] for e in ev if e["title"] == "LPR 报价"] == ["2026-12-21"]
        ev = wc.cn_rule_events(date(2026, 12, 14), date(2026, 12, 27),
                               trade_dates=["2026-12-22", "2026-12-23"])
        assert [e["date"] for e in ev if e["title"] == "LPR 报价"] == ["2026-12-22"]

    def test_december_week(self):
        ev = wc.cn_rule_events(date(2026, 12, 7), date(2026, 12, 13))
        assert len(ev) == 1
        # 金融数据 9~15 日窗口被截到本周
        assert ev[0]["date"] == "2026-12-09" and ev[0]["date_end"] == "2026-12-13"
        assert "11 月社融" in ev[0]["title"] and ev[0]["confidence"] == "rule"

    def test_march_skips_monthly_data(self):
        """1~2 月数据合并在 3 月中下旬发布，日期不固定——3 月那次不推算"""
        ev = wc.cn_rule_events(date(2027, 3, 1), date(2027, 3, 31))
        assert [e["title"] for e in ev if e["title"].startswith("月度经济数据")] == []
        assert [e["title"] for e in ev if e["title"].startswith("官方制造业 PMI")] == ["官方制造业 PMI（3 月）"]

    def test_january_reports_december_data(self):
        ev = wc.cn_rule_events(date(2027, 1, 15), date(2027, 1, 15))
        assert [e["title"] for e in ev if e["title"].startswith("月度经济数据")] == [
            "月度经济数据（12 月：工业增加值 / 社零 / 固定资产投资）"]


class TestManualEvents:
    def test_g20_appears_while_overlapping(self):
        ev = wc.manual_events(date(2026, 12, 14), date(2026, 12, 20))
        assert [(e["date"], e["date_end"], e["impact"], e["confidence"]) for e in ev] == [
            ("2026-12-14", "2026-12-15", "mh", "table")]
        assert "g20.org" in ev[0]["note"]
        assert wc.manual_events(date(2026, 12, 21), date(2026, 12, 27)) == []


class TestHolidays:
    def test_us_market_holidays_2026(self):
        hol = {name: d for d, name in wc.us_market_holidays(2026)}
        assert hol["元旦"] == date(2026, 1, 1)
        assert hol["马丁·路德·金纪念日"] == date(2026, 1, 19)      # 1 月第三个周一
        assert hol["耶稣受难日"] == date(2026, 4, 3)
        assert hol["感恩节"] == date(2026, 11, 26)                  # 11 月第四个周四
        assert hol["圣诞节"] == date(2026, 12, 25)

    def test_weekend_holiday_observance(self):
        hol26 = {name: d for d, name in wc.us_market_holidays(2026)}
        assert hol26["独立日"] == date(2026, 7, 3)      # 07-04 周六 → 周五休市
        assert hol26["六月节"] == date(2026, 6, 19)
        hol23 = {name: d for d, name in wc.us_market_holidays(2023)}
        assert hol23["元旦"] == date(2023, 1, 2)       # 01-01 周日 → 周一休市
        # 周六的圣诞节纽交所不补休
        assert {name: d for d, name in wc.us_market_holidays(2027)}["圣诞节"] == date(2027, 12, 25)

    def test_easter(self):
        assert wc._easter(2026) == date(2026, 4, 5)
        assert wc._easter(2027) == date(2027, 3, 28)

    def test_a_share_closed_days_from_trade_calendar(self):
        td = ["2026-12-14", "2026-12-16", "2026-12-18", "2026-12-21"]
        ev = wc.holiday_events(date(2026, 12, 14), date(2026, 12, 20), trade_dates=td)
        assert [(e["date"], e["title"], e["confidence"], e["impact"]) for e in ev] == [
            ("2026-12-15", "A 股休市", "cal", "low"),
            ("2026-12-17", "A 股休市", "cal", "low")]
        for e in ev:
            assert "date_end" not in e          # 单日休市不带区间

    def test_consecutive_closed_days_merge(self):
        ev = wc.holiday_events(date(2026, 12, 14), date(2026, 12, 20),
                               trade_dates=["2026-12-14", "2026-12-18"])
        assert [(e["date"], e["date_end"]) for e in ev] == [("2026-12-15", "2026-12-17")]

    def test_no_calendar_no_guessing(self):
        # 没有交易日历：不猜 A 股休市（只给美股）
        ev = wc.holiday_events(date(2026, 12, 21), date(2026, 12, 27))
        assert [(e["date"], e["title"]) for e in ev] == [("2026-12-25", "美股休市（圣诞节）")]
        # 日历没覆盖到的日期也不猜
        ev = wc.holiday_events(date(2026, 12, 14), date(2026, 12, 25),
                               trade_dates=["2026-12-14"])
        assert [e["title"] for e in ev] == ["美股休市（圣诞节）"]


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
    REL = {"days": [{"date": "2026-11-30", "count": 19, "value_yi": 103.65}],
           "total_count": 19, "total_value": 103.65, "note": "n"}

    def test_merges_sources_sorted(self):
        cal = wc.build_calendar(date(2026, 11, 29), release=self.REL)
        assert cal["range"] == ["2026-11-30", "2026-12-06"]
        assert [(e["date"], e["title"], e["confidence"]) for e in cal["events"]] == [
            ("2026-11-30", "官方制造业 PMI（11 月）", "rule"),
            ("2026-12-04", "美国非农就业报告（11 月）", "table")]
        assert cal["release"] is self.REL and cal["overseas_funds"] == []

    def test_same_day_sorted_by_impact(self):
        """2026-12-14~12-20 这周（线上实际会出的一期）：G20 峰会 + 金融数据窗口 +
        15 日的月度经济数据与美国 PPI；同一天按星级排"""
        cal = wc.build_calendar(date(2026, 12, 13))
        assert cal["range"] == ["2026-12-14", "2026-12-20"]
        assert [(e["date"], e["title"], e["impact"]) for e in cal["events"]] == [
            ("2026-12-14", "G20 领导人峰会（美国迈阿密）", "mh"),
            ("2026-12-14", "金融数据（11 月社融 / 新增贷款）", "mid"),
            ("2026-12-15", "月度经济数据（11 月：工业增加值 / 社零 / 固定资产投资）", "mh"),
            ("2026-12-15", "美国 PPI（11 月）", "mid"),
        ]

    def test_trade_dates_and_overseas_funds_passed_through(self):
        cal = wc.build_calendar(date(2026, 12, 12), trade_dates=["2026-12-14", "2026-12-18"],
                                overseas_funds=["纳指ETF"])
        assert cal["overseas_funds"] == ["纳指ETF"]
        closed = [e for e in cal["events"] if e["title"] == "A 股休市"]
        assert [(e["date"], e["date_end"]) for e in closed] == [("2026-12-15", "2026-12-17")]
        # 只有美股相关事件带 related_us（渲染据此标注关联持仓）
        us = {e["title"] for e in cal["events"] if e["related_us"]}
        assert "美国 PPI（11 月）" in us and "G20 领导人峰会（美国迈阿密）" not in us

    def test_every_event_carries_source_and_impact(self):
        cal = wc.build_calendar(date(2026, 12, 13))
        for e in cal["events"]:
            assert e["confidence"] in ("table", "rule", "cal", "source")
            assert e["impact"] in ("high", "mh", "mid", "low")

    def test_render_marks_source(self):
        from backend.services.weekly_report_render import render_calendar, render_html
        cal = wc.build_calendar(date(2026, 11, 29), release=self.REL)
        html = render_calendar(cal)
        assert "官方日程" in html and "规律推算" in html      # 来源标注
        assert "★★★★★" in html and "★★★☆☆" in html        # 非农 5 星、PMI 3 星
        assert "11-30 周一" in html and "12-04 周五" in html
        assert "103.65" in html and "19" in html
        assert "日历推算" not in html                            # 无交易日历 → 不出 A 股休市行
        # 未启用时整块不出现
        assert render_calendar(None) == ""
        assert "下周关注" not in render_html({"week_range": ["a", "b"]})

    def test_render_marks_related_holdings(self):
        from backend.services.weekly_report_render import render_calendar_body
        cal = wc.build_calendar(date(2026, 12, 13), overseas_funds=["纳指ETF", "标普ETF", "恒生科技", "第4只"])
        html = render_calendar_body(cal)
        assert "关联：纳指ETF、标普ETF、恒生科技 等 4 只" in html
        ppi = html[html.index("美国 PPI"):]
        assert "关联：" in ppi[:200]
        # G20 不标关联
        g20 = html[html.index("G20 领导人峰会"):html.index("金融数据（11 月")]
        assert "关联：" not in g20
        # 没有海外持仓时不出现关联行
        html = render_calendar_body(wc.build_calendar(date(2026, 12, 13)))
        assert "关联：" not in html
