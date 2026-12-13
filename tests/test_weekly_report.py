"""基金池周度复盘回归 — 纯函数 / 采集编排 / 渲染 / endpoint（零网络）

conftest 的网络屏蔽只覆盖指数估值 / 温度计 / 美股择时这几类；周报的采集器
一律在本文件里 monkeypatch 掉——跑测试不能去请求行情数据源（防封约束）。
"""

import sys, os
from datetime import date, timedelta

import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.services import weekly_report_service as wrs
from backend.services.weekly_calendar import build_calendar
from backend.services.weekly_report_render import (
    esc, fmt_pct, fmt_pp, fmt_yi, render_html, render_kpi,
)


# ── 周窗口 ───────────────────────────────────────────────────────────

class TestWeekWindow:
    def test_monday_to_sunday(self):
        # 2026-11-29 是周日
        assert wrs.week_window(date(2026, 11, 29)) == (date(2026, 11, 23), date(2026, 11, 29))
        # 周中任意一天都归同一周
        assert wrs.week_window(date(2026, 11, 25)) == (date(2026, 11, 23), date(2026, 11, 29))

    def test_week_close_dates(self):
        dates = ["2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24",
                 "2026-11-25", "2026-11-26", "2026-11-27"]
        # 周日看：上周最后交易日 11-20 → 本周最后 11-27
        assert wrs.week_close_dates(dates, date(2026, 11, 29)) == ("2026-11-20", "2026-11-27")
        # 周中（周三）看：本周至今最后一天 11-25
        assert wrs.week_close_dates(dates, date(2026, 11, 25)) == ("2026-11-20", "2026-11-25")

    def test_midweek_truncates_future_dates(self):
        """周三生成周报：不得把周五收盘算进"本周涨跌"（单测抓出的真 bug）"""
        dates = ["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25",
                 "2026-11-26", "2026-11-27"]
        # 截至 11-25：本周最后一天是 11-25，不是 11-27
        assert wrs.week_close_dates(dates, date(2026, 11, 25)) == ("2026-11-20", "2026-11-25")
        s = wrs.weekly_series(dates, [3954.68, 3958.14, 3963.67, 3898.24, 3900.55, 4063.06],
                              date(2026, 11, 25))
        assert s["last_date"] == "2026-11-25"
        assert [d["date"] for d in s["daily"]] == ["2026-11-23", "2026-11-24", "2026-11-25"]

    def test_week_without_trading_days(self):
        """整周假期（周一到 end 无交易日）：this=None，不给假周涨跌"""
        # 2026-10-05~10-11 整周在国庆假期内（09-30 休市前最后交易日，10-12 复市）
        dates = ["2026-09-30", "2026-10-12"]
        assert wrs.week_close_dates(dates, date(2026, 10, 7)) == ("2026-09-30", None)


# ── 周涨跌（用沪深300 真实收盘锁定：与外部周报逐位一致）────────────

class TestWeeklySeries:
    DATES = ["2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24",
             "2026-11-25", "2026-11-26", "2026-11-27"]
    CLOSES = [3932.35, 3954.68, 3958.14, 3963.67, 3898.24, 3900.55, 4063.06]

    def test_hs300_matches_external_report(self):
        s = wrs.weekly_series(self.DATES, self.CLOSES, date(2026, 11, 29))
        assert s["weekly_pct"] == 2.74          # 外部周报：沪深300 +2.74%
        assert s["prev_date"] == "2026-11-20" and s["last_date"] == "2026-11-27"
        daily = [(d["date"][5:], d["pct"]) for d in s["daily"]]
        # 外部周报逐日：+0.09 +0.14 -1.65 +0.06 +4.17
        assert daily == [("11-23", 0.09), ("11-24", 0.14), ("11-25", -1.65),
                         ("11-26", 0.06), ("11-27", 4.17)]

    def test_insufficient_data_gives_none(self):
        s = wrs.weekly_series(["2026-11-27"], [4063.06], date(2026, 11, 29))
        assert s["weekly_pct"] is None

    def test_pct_change_guards(self):
        assert wrs.pct_change(100.0, 102.0) == 2.0
        assert wrs.pct_change(0, 1.0) is None       # 除零
        assert wrs.pct_change(None, 1.0) is None
        assert wrs.pct_change(100.0, None) is None


# ── 赛道暴露解析（真实落库格式是字符串不是 JSON）─────────────────────

class TestParseExposure:
    def test_real_format(self):
        txt = "光模块/CPO×3 27.0%, 新能源×2 16.7%, AI服务器×1 14.5% (覆盖87%)"
        items = wrs.parse_exposure(txt)
        assert items[0] == ("光模块/CPO", 3, 27.0)
        assert len(items) == 3
        assert wrs.exposure_coverage(txt) == 87.0

    def test_empty_and_garbage(self):
        assert wrs.parse_exposure(None) == []
        assert wrs.parse_exposure("") == []
        assert wrs.parse_exposure("not a valid exposure") == []

    def test_label_with_slash_not_split(self):
        """赛道名含 '/' 不能被当分隔符"""
        assert wrs.parse_exposure("PCB/覆铜板×1 2.8% (覆盖10%)") == [("PCB/覆铜板", 1, 2.8)]


# ── 赛道-基金映射（纯函数）───────────────────────────────────────────

class TestSectorMap:
    SECTORS = [{"name": "半导体", "pct": 12.0}, {"name": "通信设备", "pct": 10.0},
               {"name": "消费电子", "pct": 8.0}, {"name": "银行", "pct": 0.5},
               {"name": "煤炭", "pct": -2.0}, {"name": "电力", "pct": -1.5},
               {"name": "医药", "pct": 3.0}, {"name": "汽车", "pct": 2.0},
               {"name": "钢铁", "pct": 1.0}, {"name": "传媒", "pct": 1.5}]

    def test_strong_sector_hit(self):
        funds = [{"code": "007491", "name": "信息创新", "weekly_pct": 9.0,
                  "exposure": [("半导体设备材料", 6, 55.3)]}]
        out = wrs.map_sectors_to_pool(funds, self.SECTORS)
        assert len(out) == 1
        assert out[0]["sectors"][0]["name"] == "半导体"
        assert out[0]["sectors"][0]["side"] == "强"

    def test_no_match_returns_empty(self):
        """概念赛道（光模块/CPO）在行业榜无对应 → 不映射，不硬凑"""
        funds = [{"code": "510300", "name": "沪深300ETF", "weekly_pct": 2.0,
                  "exposure": [("光模块/CPO", 2, 7.6)]}]
        assert wrs.map_sectors_to_pool(funds, self.SECTORS) == []

    def test_one_track_label_counted_once(self):
        """"家电"这一条暴露会同时命中小家电 / 黑色家电 / 白色家电（线上 2026-12-12
        实测：各显示一次"暴露 4.5%"，看着像 13.5%）。暴露占比只有一份——每一侧只留
        波动最大的那个行业"""
        sectors = [{"name": "小家电", "pct": 4.15}, {"name": "黑色家电", "pct": 2.74},
                   {"name": "白色家电", "pct": 1.71}]
        sectors += [{"name": f"行业{i}", "pct": 1.0 - i * 0.5} for i in range(12)]
        funds = [{"code": "008715", "name": "价值驱动", "weekly_pct": 2.59,
                  "exposure": [("家电", 1, 4.5)]}]
        out = wrs.map_sectors_to_pool(funds, sectors)
        assert out[0]["sectors"] == [
            {"name": "小家电", "side": "强", "exposure_pct": 4.5, "sector_pct": 4.15}]

    def test_empty_sectors(self):
        assert wrs.map_sectors_to_pool([{"code": "x", "name": "y", "exposure": []}], []) == []
        assert wrs.map_sectors_to_pool([], self.SECTORS) == []


# ── 利率 / 汇率：本周最后值 vs 上周最后值（纯函数）────────────────────

class TestSeriesChange:
    DF = pd.DataFrame({
        "日期": ["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"],
        "收益率": [1.90, 1.88, 1.86, "", 1.85, 1.85],
    })

    def test_yield_change_in_bp(self):
        out = wrs._series_change(self.DF, "日期", "收益率", date(2026, 12, 7), date(2026, 12, 13))
        assert out == {"date": "2026-12-11", "value": 1.85, "prev_value": 1.90, "chg": -5.0}

    def test_truncates_at_end_and_skips_unparseable(self):
        # 周三生成：end 之后的行不算"本周"；空值行跳过
        out = wrs._series_change(self.DF, "日期", "收益率", date(2026, 12, 7), date(2026, 12, 9))
        assert out == {"date": "2026-12-08", "value": 1.86, "prev_value": 1.9, "chg": -4.0}

    def test_fx_transform_and_pct(self):
        """央行中间价是「每 100 美元」→ 换算成 1 美元；变动按百分比"""
        df = pd.DataFrame({"日期": ["2026-12-04", "2026-12-11"], "央行中间价": [720.0, 710.0]})
        out = wrs._series_change(df, "日期", "央行中间价", date(2026, 12, 7), date(2026, 12, 13),
                                 transform=lambda v: v / 100.0, chg="pct")
        assert out == {"date": "2026-12-11", "value": 7.1, "prev_value": 7.2, "chg": -1.39}

    def test_no_previous_week_reports_level_only(self):
        df = pd.DataFrame({"日期": ["2026-12-11"], "收益率": [1.85]})
        assert wrs._series_change(df, "日期", "收益率", date(2026, 12, 7), date(2026, 12, 13)) == {
            "date": "2026-12-11", "value": 1.85}

    def test_nothing_in_range(self):
        empty = pd.DataFrame({"日期": [], "收益率": []})
        assert wrs._series_change(empty, "日期", "收益率", date(2026, 12, 7), date(2026, 12, 13)) is None
        after = pd.DataFrame({"日期": ["2026-12-14"], "收益率": [1.8]})
        assert wrs._series_change(after, "日期", "收益率", date(2026, 12, 7), date(2026, 12, 13)) is None


# ── 成交额：上交所 + 深交所（交易所口径，桩掉适配器）─────────────────

class TestTurnover:
    TD = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04",
          "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
    SSE = {"20261207": 8000.0, "20261208": 8200.0, "20261209": 8100.0,    # 上交所日报：亿元
           "20261210": 8300.0, "20261211": 8400.0, "20261204": 9500.0}
    SZSE = {"20261207": 7.0e11, "20261208": 7.2e11, "20261209": 7.1e11,    # 深交所日报：元
            "20261210": 7.3e11, "20261211": 7.4e11, "20261204": 8.5e11}

    def _patch(self, monkeypatch, drop=frozenset()):
        import akshare as ak
        from backend.data_sources import akshare_adapter as aa

        async def _dates(end, days=30):
            return self.TD
        monkeypatch.setattr(wrs, "_recent_trade_dates", _dates)
        calls, me = [], self      # _call 的 self 是适配器实例，不是本测试类

        async def _call(_self, func, *a, **k):
            name, d = func.__name__, k.get("date")
            calls.append((name, d))
            if name in drop or (name, d) in drop:
                raise RuntimeError("timeout")
            if name == "stock_sse_deal_daily":
                return pd.DataFrame({"单日情况": ["成交金额", "成交量"],
                                     "股票": [me.SSE[d], 1.0], "主板": [1.0, 1.0]})
            assert name == "stock_szse_summary"
            return pd.DataFrame({"证券类别": ["股票", "基金", "债券"],
                                 "成交金额": [me.SZSE[d], 1.0, 2.0],
                                 "成交数量": [1.0, 1.0, 1.0]})
        monkeypatch.setattr(aa.AKShareAdapter, "_call", _call)
        return calls

    @pytest.mark.asyncio
    async def test_week_totals_and_wow(self, monkeypatch):
        calls = self._patch(monkeypatch)
        out = await wrs.fetch_turnover(date(2026, 12, 13))
        assert [d["date"] for d in out["days"]] == [
            "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
        assert out["days"][0]["total_yi"] == 15000.0      # 上交所（亿元）+ 深交所（元 → 亿）
        assert out["week_total_yi"] == 77000.0 and out["avg_yi"] == 15400.0
        # 上周只有 12-04 取到（其余 KeyError 当失败跳过）→ 上周日均按取到的天数算
        assert out["prev_avg_yi"] == 18000.0 and out["wow_pct"] == -14.44
        # 请求上限：本周 5 日 × 2 + 上周 5 日 × 2 = 20。上周前 4 天上交所一请求就失败，
        # 当天不再去请求深交所 → 实际 10 + 4 + 2
        assert len(calls) == 16

    @pytest.mark.asyncio
    async def test_prev_avg_from_history_saves_requests(self, monkeypatch):
        calls = self._patch(monkeypatch)
        out = await wrs.fetch_turnover(date(2026, 12, 13), prev_avg=18000.0)
        assert out["prev_avg_yi"] == 18000.0 and out["wow_pct"] == -14.44
        assert len(calls) == 10                          # 不再回补上周

    @pytest.mark.asyncio
    async def test_midweek_only_counts_days_so_far(self, monkeypatch):
        calls = self._patch(monkeypatch)
        out = await wrs.fetch_turnover(date(2026, 12, 9), prev_avg=15000.0)
        assert [d["date"] for d in out["days"]] == ["2026-12-07", "2026-12-08", "2026-12-09"]
        assert out["avg_yi"] == 15200.0 and len(calls) == 6

    @pytest.mark.asyncio
    async def test_one_exchange_failing_skips_that_day(self, monkeypatch):
        calls = self._patch(monkeypatch, drop={("stock_szse_summary", "20261208")})
        out = await wrs.fetch_turnover(date(2026, 12, 13), prev_avg=100.0)
        # 深交所那天挂了 → 不拿半个市场冒充两市；合计 / 日均只按拿到的天数算
        assert [d["date"] for d in out["days"]] == [
            "2026-12-07", "2026-12-09", "2026-12-10", "2026-12-11"]
        assert out["week_total_yi"] == 61600.0 and out["avg_yi"] == 15400.0

    @pytest.mark.asyncio
    async def test_nothing_available(self, monkeypatch):
        self._patch(monkeypatch, drop={"stock_sse_deal_daily", "stock_szse_summary"})
        assert await wrs.fetch_turnover(date(2026, 12, 13), prev_avg=18000.0) == {
            "days": [], "week_total_yi": None, "avg_yi": None,
            "prev_avg_yi": 18000.0, "wow_pct": None}

    @pytest.mark.asyncio
    async def test_empty_trade_calendar(self, monkeypatch):
        calls = self._patch(monkeypatch)

        async def _none(end, days=30):
            return []
        monkeypatch.setattr(wrs, "_recent_trade_dates", _none)
        out = await wrs.fetch_turnover(date(2026, 12, 13))
        assert out["days"] == [] and out["avg_yi"] is None and calls == []


class TestMacro:
    BOND = pd.DataFrame({"日期": ["2026-12-04", "2026-12-11"],
                         "中国国债收益率10年": [1.90, 1.85],
                         "美国国债收益率10年": [4.10, 4.20]})
    FX = pd.DataFrame({"日期": ["2026-12-04", "2026-12-11"], "央行中间价": [720.0, 710.0]})

    def _patch(self, monkeypatch, fail=()):
        import akshare as ak
        from backend.data_sources import akshare_adapter as aa

        calls, me = [], self

        async def _call(_self, func, *a, **k):
            name = func.__name__
            calls.append(name)
            if name in fail:
                raise RuntimeError("upstream down")
            if name == "bond_zh_us_rate":
                return me.BOND
            assert name == "currency_boc_sina"
            return me.FX
        monkeypatch.setattr(aa.AKShareAdapter, "_call", _call)
        return calls

    @pytest.mark.asyncio
    async def test_two_requests(self, monkeypatch):
        calls = self._patch(monkeypatch)
        out = await wrs.fetch_macro(date(2026, 12, 13))
        assert out["cn10y"] == {"date": "2026-12-11", "value": 1.85, "prev_value": 1.9, "chg": -5.0}
        assert out["us10y"] == {"date": "2026-12-11", "value": 4.2, "prev_value": 4.1, "chg": 10.0}
        assert out["usdcny"] == {"date": "2026-12-11", "value": 7.1, "prev_value": 7.2, "chg": -1.39}
        assert sorted(calls) == ["bond_zh_us_rate", "currency_boc_sina"]

    @pytest.mark.asyncio
    async def test_sources_fail_independently(self, monkeypatch):
        self._patch(monkeypatch, fail={"bond_zh_us_rate"})
        out = await wrs.fetch_macro(date(2026, 12, 13))
        assert out["cn10y"] is None and out["us10y"] is None
        assert out["usdcny"]["value"] == 7.1           # 汇率照常


class TestUsIndices:
    @pytest.mark.asyncio
    async def test_one_request_per_index(self, monkeypatch):
        import akshare as ak
        from backend.data_sources import akshare_adapter as aa

        df = pd.DataFrame({"date": ["2026-12-04", "2026-12-11"], "close": [20000.0, 19900.0]})
        symbols = []

        async def _call(self, func, *a, **k):
            symbols.append(k.get("symbol"))
            if k.get("symbol") == ".DJI":
                raise RuntimeError("upstream down")
            return df
        monkeypatch.setattr(aa.AKShareAdapter, "_call", _call)
        out = await wrs.fetch_us_indices(date(2026, 12, 13))
        assert symbols == [".IXIC", ".INX", ".DJI"]
        assert [i["name"] for i in out] == ["纳斯达克", "标普500", "道琼斯"]
        assert out[0]["weekly_pct"] == -0.5 and out[0]["last_date"] == "2026-12-11"
        assert out[2]["weekly_pct"] is None            # 单只失败不拖垮其余


# ── 行业资金 / 池内整体表现 / 信号（纯函数 + 库内数据）────────────────

class TestSectorSummary:
    ROWS = [
        {"name": "元件", "pct": 13.82, "net_flow": 30.5},
        {"name": "消费电子", "pct": 9.1, "net_flow": 12.0},
        {"name": "银行", "pct": -1.0, "net_flow": -5.0},
        {"name": "煤炭", "pct": 0.0, "net_flow": None},
        {"name": "电力", "pct": -2.0, "net_flow": -20.0},
        {"name": "医药", "pct": 3.0, "net_flow": 2.0},
    ]

    def test_counts_and_ranking(self):
        s = wrs.sector_summary(self.ROWS, n=2)
        assert s["up_count"] == 3 and s["down_count"] == 2          # 平盘不计入涨跌
        assert s["flow_top"] == [{"name": "元件", "net_flow": 30.5},
                                 {"name": "消费电子", "net_flow": 12.0}]
        assert s["flow_bottom"] == [{"name": "电力", "net_flow": -20.0},
                                    {"name": "银行", "net_flow": -5.0}]
        assert s["flow_in_count"] == 3 and s["flow_out_count"] == 2 and s["flow_count"] == 5
        assert s["net_total"] == 19.5

    def test_empty(self):
        s = wrs.sector_summary([])
        assert s["up_count"] == 0 and s["flow_in_count"] == 0 and s["flow_count"] == 0
        assert s["net_total"] is None and s["flow_top"] == [] and s["flow_bottom"] == []

    def test_fewer_than_n_has_no_bottom_dup(self):
        s = wrs.sector_summary(self.ROWS[:2])
        assert len(s["flow_top"]) == 2 and s["flow_bottom"] == []


class TestPoolStats:
    def test_equal_weight_and_excess(self):
        rows = [{"weekly_pct": 2.0}, {"weekly_pct": -1.0}, {"weekly_pct": 6.0}, {"weekly_pct": None}]
        assert wrs.pool_stats(rows, bench_pct=0.5) == {
            "total": 4, "n": 3, "unavailable": 1, "up": 2, "down": 1, "flat": 0,
            "avg": 2.33, "median": 2.0, "bench": 0.5, "excess": 1.83}

    def test_no_bench_no_excess(self):
        st = wrs.pool_stats([{"weekly_pct": 1.0}])
        assert st["avg"] == 1.0 and st["median"] == 1.0 and st["excess"] is None

    def test_empty(self):
        st = wrs.pool_stats([])
        assert st["n"] == 0 and st["avg"] is None and st["median"] is None and st["excess"] is None


class TestPoolSignals:
    @pytest.mark.asyncio
    async def test_latest_per_fund_active_only(self, db_session):
        from backend.models.analysis_result import AnalysisResult
        from backend.models.fund import Fund

        a = Fund(code="000001", name="基金A", fund_type="otc", status="active")
        b = Fund(code="000002", name="基金B", fund_type="otc", status="active")
        off = Fund(code="000003", name="基金C", fund_type="otc", status="disabled")
        db_session.add_all([a, b, off])
        await db_session.flush()
        db_session.add_all([
            AnalysisResult(fund_id=a.id, analysis_date=date(2026, 11, 20), weighted_score=-1.0,
                           signal_direction="sell", equity_ratio=0.3, factor_scores="{}"),
            AnalysisResult(fund_id=a.id, analysis_date=date(2026, 12, 10), weighted_score=2.0,
                           signal_direction="buy", equity_ratio=0.8, factor_scores="{}"),
            AnalysisResult(fund_id=off.id, analysis_date=date(2026, 12, 10), weighted_score=2.0,
                           signal_direction="buy", equity_ratio=0.9, factor_scores="{}"),
        ])
        await db_session.commit()

        # A 只取最新一条；B 从未分析 → 不出现；已停用的基金不出现
        assert await wrs.fetch_pool_signals(db_session) == {
            "000001": {"direction": "buy", "equity_ratio": 0.8, "date": "2026-12-10"}}


# ── 采集编排（采集器全部桩掉）────────────────────────────────────────

# collect_facts 会调用的全部采集器及其"空结果"形态
_EMPTY = {
    "fetch_indices": [],
    "fetch_sector_rank": {"rows": [], "source_note": ""},
    "fetch_us_indices": [],
    "fetch_macro": {"cn10y": None, "us10y": None, "usdcny": None},
    "fetch_turnover": {"days": [], "week_total_yi": None, "avg_yi": None,
                       "prev_avg_yi": None, "wow_pct": None},
    "fetch_sentiment": {"limit_up_count": None, "note": ""},
    "fetch_market_valuation": {"pb_pct_all": None},
    "fetch_pool_weekly": [],
    "fetch_pool_signals": {},
    "fetch_policy_signals": {"items": [], "note": ""},
}


def _stub_collectors(monkeypatch, **overrides):
    """采集器全部换成不出网的桩（overrides 传 async 函数按名覆盖）。
    返回 {采集器名: [(位置参数, 关键字参数), ...]} 供断言调用情况。"""
    seen = {name: [] for name in _EMPTY}

    def _make(name, value):
        if name in overrides:
            impl = overrides[name]
        else:
            async def _fixed(*a, _v=value, **k):
                return _v
            impl = _fixed

        async def _spy(*a, **k):
            seen[name].append((a, k))
            return await impl(*a, **k)
        return _spy

    for name, value in _EMPTY.items():
        monkeypatch.setattr(wrs, name, _make(name, value))
    return seen


@pytest.mark.asyncio
async def test_collect_facts_assembles_and_degrades(db_session, monkeypatch):
    """市场层任一采集器失败 → 对应块降级为空，其余照常；缓存生效"""
    wrs.reset_cache()
    calls = {"indices": 0}

    async def _fake_indices(end):
        calls["indices"] += 1
        return [
            {"name": "上证综指", "symbol": "sh000001", "weekly_pct": 0.29, "last_close": 3606.49,
             "prev_date": "2026-12-04", "last_date": "2026-12-11", "daily": []},
            {"name": "沪深300", "symbol": "sh000300", "weekly_pct": -0.4, "last_close": 4634.41,
             "prev_date": "2026-12-04", "last_date": "2026-12-11", "daily": []},
        ]

    async def _boom(*a, **k):
        raise RuntimeError("上游挂了")

    async def _fake_pool(db, end):
        return [{"code": "017103", "name": "大摩数字经济混合C", "weekly_pct": 18.56,
                 "last_date": "2026-12-11", "error": None}]

    async def _fake_sectors():
        return {"rows": [{"name": "消费电子", "pct": 13.82, "net_flow": 50.0},
                         {"name": "银行", "pct": -1.0, "net_flow": -5.0}],
                "source_note": "同花顺"}

    async def _fake_signals(db):
        return {"017103": {"direction": "buy", "equity_ratio": 0.8, "date": "2026-12-11"}}

    _stub_collectors(
        monkeypatch,
        fetch_indices=_fake_indices, fetch_sector_rank=_fake_sectors,
        fetch_pool_weekly=_fake_pool, fetch_pool_signals=_fake_signals,
        fetch_us_indices=_boom, fetch_turnover=_boom, fetch_sentiment=_boom,
        fetch_market_valuation=_boom, fetch_macro=_boom,
    )

    facts = await wrs.collect_facts(db_session, end=date(2026, 12, 13))
    assert calls["indices"] == 1
    assert facts["indices"][0]["weekly_pct"] == 0.29
    assert facts["sectors"]["top"][0]["name"] == "消费电子"
    assert facts["sectors"]["up_count"] == 1 and facts["sectors"]["down_count"] == 1
    assert facts["sectors"]["net_total"] == 45.0
    assert facts["pool"]["count"] == 1 and facts["pool"]["unavailable"] == 0
    # 较沪深300 的超额、最近一次信号挂到行上；整体统计用同一批数字
    assert facts["pool"]["rows"][0]["excess"] == 18.96
    assert facts["pool"]["rows"][0]["signal"]["direction"] == "buy"
    assert facts["pool"]["stats"]["avg"] == 18.56 and facts["pool"]["stats"]["excess"] == 18.96
    # 失败块降级为空结构（不抛、不留 None 顶层键）
    assert facts["us_indices"] == []
    assert facts["turnover"]["days"] == []
    assert facts["macro"] == {"cn10y": None, "us10y": None, "usdcny": None}
    assert facts["sentiment"]["limit_up_count"] is None
    assert facts["valuation"]["pb_pct_all"] is None
    assert facts["week_range"] == ["2026-12-07", "2026-12-13"]
    # 已下线的两块（东财板块快照、大盘资金流——来源在 NAS 上 100% 被丢包）不再出现
    assert "em_sectors" not in facts and "fund_flow" not in facts

    # 缓存：第二次不再触发采集
    facts2 = await wrs.collect_facts(db_session, end=date(2026, 12, 13))
    assert calls["indices"] == 1 and facts2 is facts
    # force 突破
    await wrs.collect_facts(db_session, end=date(2026, 12, 13), force=True)
    assert calls["indices"] == 2
    wrs.reset_cache()


@pytest.mark.asyncio
async def test_turnover_wow_uses_last_week_from_history(db_session, monkeypatch):
    """上周的日均成交额从周度历史里取（零请求）→ 不必回补上周那 10 个请求"""
    wrs.reset_cache()
    seen = _stub_collectors(monkeypatch)

    await wrs.collect_facts(db_session, end=date(2026, 12, 13))
    assert seen["fetch_turnover"][0][0][1] is None          # 没有历史：传 None

    await wrs.save_weekly_facts(db_session, {
        "week_end": "2026-12-06", "indices": [],
        "turnover": {"week_total_yi": 90000.0, "avg_yi": 18000.0, "wow_pct": None},
    })
    wrs.reset_cache()
    await wrs.collect_facts(db_session, end=date(2026, 12, 13))
    assert seen["fetch_turnover"][-1][0][1] == 18000.0      # 上周（12-06 归档）的日均
    wrs.reset_cache()


@pytest.mark.asyncio
async def test_collect_facts_maps_pool_from_db_tags(db_session, monkeypatch):
    """赛道映射用库里的 exposure_tags；海外持仓按名称 / 标签识别，已停用的基金不算"""
    from backend.models.fund import Fund

    db_session.add_all([
        Fund(code="017103", name="大摩数字经济混合C", fund_type="otc", status="active",
             exposure_tags="消费电子×2 20.0% (覆盖20%)"),
        Fund(code="513100", name="纳斯达克ETF", fund_type="etf", status="active", tags="QDII"),
        # A 股基金常见的"含港股"标签（只是可以通过港股通买一点港股）不算海外持仓
        Fund(code="008715", name="景顺长城价值驱动一年持有混合", fund_type="otc",
             status="active", tags="混合型-灵活,含港股,价值"),
        Fund(code="000003", name="已停用", fund_type="otc", status="disabled",
             exposure_tags="消费电子×2 20.0%", tags="QDII,港股"),
    ])
    await db_session.commit()
    wrs.reset_cache()

    async def _pool(db, end):
        return [{"code": "017103", "name": "大摩数字经济混合C", "weekly_pct": 18.56,
                 "last_date": "2026-12-11", "error": None}]

    async def _sectors():
        rows = [{"name": f"行业{i}", "pct": 10.0 - i, "net_flow": None} for i in range(10)]
        rows[0]["name"] = "消费电子"
        return {"rows": rows, "source_note": "同花顺"}

    _stub_collectors(monkeypatch, fetch_pool_weekly=_pool, fetch_sector_rank=_sectors)
    facts = await wrs.collect_facts(db_session, end=date(2026, 12, 13))
    assert facts["pool"]["overseas"] == ["纳斯达克ETF"]
    assert facts["sector_map"][0]["sectors"] == [
        {"name": "消费电子", "side": "强", "exposure_pct": 20.0, "sector_pct": 10.0}]
    wrs.reset_cache()


@pytest.mark.asyncio
async def test_run_weekly_job_end_to_end(db_session, monkeypatch):
    """跑真正的 run_weekly_job（采集器全部桩掉）：日历拿到交易日历与海外持仓，
    叙事失败只记错误不丢报告，落库后归档键是本周周日"""
    from backend.models.fund import Fund
    from backend.services import weekly_calendar as wcal
    from backend.services import weekly_narrative as wn

    db_session.add_all([
        Fund(code="513100", name="纳斯达克ETF", fund_type="etf", status="active"),
        Fund(code="510300", name="沪深300ETF", fund_type="etf", status="active"),
    ])
    await db_session.commit()
    wrs.reset_cache()
    seen = {}

    async def _pool(db, end):
        return [
            {"code": "513100", "name": "纳斯达克ETF", "weekly_pct": -0.5,
             "last_date": "2026-12-11", "error": None},
            {"code": "510300", "name": "沪深300ETF", "weekly_pct": -0.4,
             "last_date": "2026-12-11", "error": None},
        ]

    async def _indices(end):
        return [{"name": "沪深300", "weekly_pct": -0.4, "last_close": 4634.41, "daily": []}]

    async def _dates(end, days=30):
        seen["trade_dates_end"] = end
        return ["2026-12-14", "2026-12-16", "2026-12-18", "2026-12-21", "2026-12-22"]

    async def _release(start, end):
        seen["release_window"] = (start.isoformat(), end.isoformat())
        return {"days": [{"date": "2026-12-14", "count": 19, "value_yi": 103.65}],
                "total_count": 19, "total_value": 103.65, "note": "n"}

    async def _no_provider(_db):
        return None

    _stub_collectors(monkeypatch, fetch_pool_weekly=_pool, fetch_indices=_indices)
    monkeypatch.setattr(wrs, "_recent_trade_dates", _dates)
    monkeypatch.setattr(wcal, "release_events", _release)
    monkeypatch.setattr(wn, "_default_provider", _no_provider)

    out = await wrs.run_weekly_job(
        db_session, with_policy=False, with_narrate=True, with_calendar=True,
        do_save=True, end=date(2026, 12, 13),
    )
    assert out["errors"] == ["narrate: AI 未启用或模型未配置（叙事层需要 LLM）"]
    assert out["week_end"] == "2026-12-13" and out["saved"]["saved_week"] == "2026-12-13"
    assert out["pool_count"] == 2 and out["pool_unavailable"] == 0
    # 解禁窗口 = 下周一~周日；交易日历多取一个月（推算下周的 A 股休市）
    assert seen["release_window"] == ("2026-12-14", "2026-12-20")
    assert seen["trade_dates_end"] == date(2027, 1, 12)
    cal = out["calendar"]
    assert cal["range"] == ["2026-12-14", "2026-12-20"]
    assert cal["overseas_funds"] == ["纳斯达克ETF"]
    assert "A 股休市" in {e["title"] for e in cal["events"]}
    assert "关联：纳斯达克ETF" in out["html"] and "基金池周度复盘" in out["html"]
    wrs.reset_cache()


# ── 渲染（数据缺失必须如实降级，不得出现假 0 或 None 字样）────────────

def _full_facts():
    """一份各块都有数据的 facts（结构与 collect_facts 一致）"""
    return {
        "week_range": ["2026-12-07", "2026-12-13"],
        "generated_at": "2026-12-12 09:00:00",
        "indices": [
            {"name": "上证综指", "weekly_pct": 0.29, "last_close": 3606.49,
             "prev_date": "2026-12-04", "last_date": "2026-12-11",
             "daily": [{"date": "2026-12-07", "pct": 0.14}, {"date": "2026-12-08", "pct": -0.09}]},
            {"name": "沪深300", "weekly_pct": -0.40, "last_close": 4634.41,
             "prev_date": "2026-12-04", "last_date": "2026-12-11",
             "daily": [{"date": "2026-12-07", "pct": 0.11}, {"date": "2026-12-08", "pct": -0.21}]},
        ],
        "us_indices": [{"name": "纳斯达克", "weekly_pct": -0.50, "daily": []},
                       {"name": "标普500", "weekly_pct": None, "daily": []}],
        "macro": {
            "cn10y": {"date": "2026-12-11", "value": 1.85, "prev_value": 1.90, "chg": -5.0},
            "us10y": None,
            "usdcny": {"date": "2026-12-11", "value": 7.1, "prev_value": 7.2, "chg": -1.39},
        },
        "turnover": {
            "days": [{"date": "2026-12-07", "total_yi": 15000.0},
                     {"date": "2026-12-08", "total_yi": 16000.0}],
            "week_total_yi": 31000.0, "avg_yi": 15500.0,
            "prev_avg_yi": 18000.0, "wow_pct": -13.89,
        },
        "sentiment": {"date": "2026-12-11", "limit_up_count": 76,
                      "prev_limit_up_avg_pct": 1.2, "note": ""},
        "valuation": {"date": "2026-12-11", "pb": 2.23, "pb_pct_all": 16.5, "pb_pct_10y": 13.8},
        "policy": None,
        "sectors": {
            "top": [{"name": "元件", "pct": 13.82, "net_flow": 30.0},
                    {"name": "消费电子", "pct": 9.1, "net_flow": 12.0}],
            "bottom": [{"name": "银行", "pct": -1.2, "net_flow": -5.0}],
            "all_up": False, "count": 90, "source_note": "同花顺",
            "up_count": 60, "down_count": 30,
            "flow_top": [{"name": "元件", "net_flow": 30.0}],
            "flow_bottom": [{"name": "电力", "net_flow": -20.0}],
            "flow_in_count": 20, "flow_out_count": 70,
            "net_total": -651.19, "flow_count": 90,
        },
        "pool": {
            "rows": [
                {"code": "017103", "name": "大摩数字经济混合C", "weekly_pct": 18.56,
                 "last_date": "2026-12-11", "error": None, "excess": 18.96,
                 "signal": {"direction": "buy", "equity_ratio": 0.8, "date": "2026-12-11"}},
                {"code": "510300", "name": "沪深300ETF", "weekly_pct": -0.40,
                 "last_date": "2026-12-11", "error": None, "excess": 0.0},
            ],
            "top": [{"code": "017103", "name": "大摩数字经济混合C", "weekly_pct": 18.56}],
            "bottom": [{"code": "510300", "name": "沪深300ETF", "weekly_pct": -0.40}],
            "count": 2, "unavailable": 0,
            "stats": {"total": 2, "n": 2, "unavailable": 0, "up": 1, "down": 1, "flat": 0,
                      "avg": 9.08, "median": 9.08, "bench": -0.40, "excess": 9.48},
            "overseas": ["纳斯达克ETF"],
        },
        "sector_map": [
            {"code": "017103", "name": "大摩数字经济混合C", "fund_weekly_pct": 18.56,
             "sectors": [{"name": "消费电子", "side": "强",
                          "exposure_pct": 6.8, "sector_pct": 9.1}]},
        ],
    }


class TestRenderDegrade:
    def test_empty_facts_render_without_crash(self):
        html = render_html({"week_range": ["2026-11-23", "2026-11-29"]})
        assert "基金池周度复盘" in html
        body = html.split("</style>")[1]
        assert "None" not in body and "nan" not in body
        # 没有数据的块整块不出现，连标题都不留
        assert "<h2" not in body and "class=\"kpi\"" not in body

    def test_fmt_none_is_dash(self):
        assert "—" in fmt_pct(None) and "0.00" not in fmt_pct(None)
        assert 'class="up"' in fmt_pct(1.5) and "+1.50%" in fmt_pct(1.5)
        assert 'class="down"' in fmt_pct(-2.0)
        assert "+1.50</span>" in fmt_pp(1.5) and "%" not in fmt_pp(1.5)
        assert "—" in fmt_yi(None) and "—" in fmt_pp(None)

    def test_fmt_yi_switches_to_wanyi(self):
        assert "15,500.00 亿" not in fmt_yi(15500.0)           # 过万溢出成「万亿」
        assert "1.55 万亿" in fmt_yi(15500.0)
        assert "+9,876.50 亿" in fmt_yi(9876.5, signed=True)

    def test_escapes_fund_name(self):
        assert esc("<script>x</script>") == "&lt;script&gt;x&lt;/script&gt;"

    def test_full_facts_render_has_all_sections(self):
        html = render_html(_full_facts(), None, build_calendar(date(2026, 12, 13)))
        body = html.split("</style>")[1]
        for title in ("一、基金池本周表现", "二、指数、成交与海外", "三、行业与资金",
                      "四、赛道映射：谁受益、谁承压", "五、情绪与估值", "六、下周关注"):
            assert title in body, title
        # 这份 facts 没有政策块：章节连续编号，空章节不占号
        assert "政策与产业要闻" not in body
        assert "+0.29%" in body and "76 家" in body and "+18.56%" in body and "+13.82%" in body
        assert "None" not in body and "nan" not in body

    def test_kpi_only_shows_available_numbers(self):
        assert render_kpi({}) == ""                          # 全缺 → 整行不出现
        one = render_kpi({"indices": [{"name": "沪深300", "weekly_pct": -0.4}]})
        assert one.count('class="card"') == 1 and "—" not in one
        full = render_kpi(_full_facts())
        assert full.count('class="card"') == 5
        # KPI 不再报"全部行业合计净额 -651.19 亿"（同花顺双边口径会误导），改报流入/流出行业数
        assert "-0.40%" in full and "1.55 万亿" in full and "20 进 / 70 出" in full
        assert "16.5%" in full and "缩量 13.9%" in full

    def test_pool_table_lists_every_fund(self):
        rows = [
            {"code": "017103", "name": "大摩数字经济混合C", "weekly_pct": 18.56,
             "excess": 15.82,
             "signal": {"direction": "buy", "equity_ratio": 0.8, "date": "2026-11-26"}},
            {"code": "968049", "name": "摩根亚洲股息美元派息", "weekly_pct": None},
            {"code": "510300", "name": "沪深300ETF", "weekly_pct": 2.74, "excess": 0.0,
             "signal": {"direction": "hold", "equity_ratio": 0.9, "date": "2026-11-10"}},
        ]
        facts = {"week_range": ["2026-11-23", "2026-11-29"],
                 "pool": {"rows": rows,
                          "stats": {"n": 2, "up": 2, "down": 0, "avg": 10.65,
                                    "median": 10.65, "bench": 2.74, "excess": 7.91}}}
        body = render_html(facts).split("</style>")[1]
        for code in ("017103", "968049", "510300"):
            assert code in body
        assert "加仓" in body and "持有" in body and "仓位80%" in body
        assert "数据不足" in body                    # 算不出周涨跌的如实标注，不消失
        assert "2 只可比基金：2 涨 0 跌" in body
        assert "等权平均跑赢 <span class=\"up\">7.91</span> 个百分点" in body
        assert "1 只基金净值序列不足" in body

    def test_pool_signal_older_than_week_is_marked(self):
        rows = [{"code": "x", "name": "基金X", "weekly_pct": 1.0,
                 "signal": {"direction": "sell", "equity_ratio": 0.3, "date": "2026-11-10"}}]
        body = render_html({"week_range": ["2026-11-23", "2026-11-29"],
                            "pool": {"rows": rows}}).split("</style>")[1]
        assert "减仓" in body and "11-10†" in body
        assert "信号未在本周更新" in body

    def test_turnover_and_global_blocks(self):
        body = render_html(_full_facts()).split("</style>")[1]
        assert "两市成交额（万亿元）" in body and "1.50" in body and "1.60" in body
        assert "海外与利率" in body and "美元兑人民币" in body and "7.1000" in body
        assert "中国 10 年期国债" in body and "1.85%" in body and "-5.0bp" in body
        # 美国国债这周没取到、标普 500 周涨跌缺失 → 对应行不出现
        assert "美国 10 年期国债" not in body and "标普500" not in body

    def test_policy_section_with_kinds(self):
        facts = {**_full_facts(), "policy": {
            "items": [
                {"date": "2026-12-09", "title": "李强主持召开国务院常务会议", "kind": "宏观/市场"},
                {"date": "2026-12-10", "title": "国产半导体设备获新突破", "kind": "产业:半导体"},
            ],
            "failed_days": ["2026-12-11"], "note": "",
        }}
        body = render_html(facts).split("</style>")[1]
        assert "六、政策与产业要闻" in body                 # 没开日历 → 接着编号
        assert "宏观/市场" in body and "产业 · 半导体" in body
        assert "另有 1 天取数失败" in body
        # 没匹配到标题 → 整块不出现
        facts["policy"]["items"] = []
        assert "政策与产业要闻" not in render_html(facts)

    def test_calendar_related_holdings_in_full_page(self):
        facts = _full_facts()
        html = render_html(facts, None, build_calendar(
            date(2026, 12, 13), overseas_funds=facts["pool"]["overseas"]))
        assert "G20 领导人峰会（美国迈阿密）" in html and "美国 PPI（11 月）" in html
        assert "关联：纳斯达克ETF" in html


@pytest.mark.asyncio
async def test_weekly_report_endpoint(db_session, monkeypatch):
    from fastapi.responses import HTMLResponse

    from backend.routers.analysis import weekly_report

    seen = {}

    async def _fake(db, end=None, force=False, with_policy=False):
        seen["with_policy"] = with_policy
        return {"week_range": ["2026-11-23", "2026-11-29"], "indices": []}

    monkeypatch.setattr("backend.services.weekly_report_service.collect_facts", _fake)
    wrs.reset_cache()

    resp = await weekly_report(fmt="html", week_end="2026-11-29", force=False,
                               policy=False, narrate=False, calendar=False, save=False, db=db_session)
    assert isinstance(resp, HTMLResponse)
    assert "基金池周度复盘" in resp.body.decode()
    assert seen["with_policy"] is False, "默认不采政策信号（防封）"

    # JSON 结构：{facts, narrative}；未开叙事时 narrative 为 None
    resp = await weekly_report(fmt="json", week_end=None, force=False,
                               policy=True, narrate=False, calendar=False, save=False, db=db_session)
    assert resp.data["facts"]["week_range"] == ["2026-11-23", "2026-11-29"]
    assert resp.data["facts"]["generated_at"]   # 入口填北京时间
    assert resp.data["narrative"] is None
    assert resp.data["calendar"] is None   # 未开启日历
    assert seen["with_policy"] is True, "policy=true 应透传到采集层"

    import fastapi
    with pytest.raises(fastapi.HTTPException) as ei:
        await weekly_report(fmt="html", week_end="2026/11/29", force=False,
                            policy=False, narrate=False, calendar=False, save=False, db=db_session)
    assert ei.value.status_code == 400


@pytest.mark.asyncio
async def test_weekly_report_save_and_similar(db_session, monkeypatch):
    """save=true → 精简 facts 落库 + 历史足够时出相似周对照"""
    from backend.routers.analysis import weekly_report

    def _f(week_end, pb):
        return {"week_end": week_end, "week_range": ["2026-11-23", "2026-11-29"],
                "indices": [{"name": "沪深300", "weekly_pct": 2.74, "last_close": 4063.06,
                             "daily": []}],
                "valuation": {"pb_pct_all": pb},
                "sentiment": {}, "pool": {}, "sectors": {}}

    # 先存 4 周历史（不经 endpoint）
    for wk, pb in (("2026-11-01", 30.0), ("2026-11-08", 28.0),
                   ("2026-11-15", 17.2), ("2026-11-22", 25.0)):
        await wrs.save_weekly_facts(db_session, _f(wk, pb))

    async def _fake(db, end=None, force=False, with_policy=False):
        return _f("2026-11-29", 16.5)

    monkeypatch.setattr("backend.services.weekly_report_service.collect_facts", _fake)

    resp = await weekly_report(fmt="json", week_end="2026-11-29", force=False,
                               policy=False, narrate=False, calendar=False,
                               save=True, db=db_session)
    assert resp.data["saved"]["weeks"] == 5
    assert resp.data["saved"]["saved_week"] == "2026-11-29"
    assert resp.data["saved"]["history_weeks"] == 5
    sw = resp.data["facts"]["similar_week"]
    assert sw["week_end"] == "2026-11-15"          # 17.2 最接近 16.5
    assert sw["hs300_weekly_pct"] == 2.74             # 历史周的沪深300 周涨跌

    # 未开启 save 时不落库、不出对照
    resp = await weekly_report(fmt="json", week_end=None, force=False,
                               policy=False, narrate=False, calendar=False,
                               save=False, db=db_session)
    assert resp.data["saved"] is None
    assert "similar_week" not in resp.data["facts"]


@pytest.mark.asyncio
async def test_default_week_is_sunday_and_calendar_works_without_week_end(db_session, monkeypatch):
    """回归：不传 week_end 时 end 是本周周日（与定时任务、「立即生成」同键），
    且 calendar=true 不能因为 end 为 None 在 `end + timedelta` 上 TypeError"""
    from backend.routers.analysis import weekly_report

    seen = {}

    def _f(week_end):
        return {"week_end": week_end, "week_range": [], "indices": [], "valuation": {},
                "sentiment": {}, "pool": {}, "sectors": {}}

    async def _fake(db, end=None, force=False, with_policy=False):
        seen["end"] = end
        # 与真实 collect_facts 一致：end 为 None 也能跑，保证用例走到日历那步
        return _f((end or date.today()).isoformat())

    async def _no_release(*a, **k):
        return []

    async def _dates(end, days=30):
        seen["dates_end"] = end
        return []

    monkeypatch.setattr("backend.services.weekly_report_service.collect_facts", _fake)
    monkeypatch.setattr("backend.services.weekly_calendar.release_events", _no_release)
    # 交易日历是真实数据源请求：测试里必须桩掉（跑测试不打行情源）
    monkeypatch.setattr("backend.services.weekly_report_service._recent_trade_dates", _dates)
    resp = await weekly_report(fmt="json", week_end=None, force=False, policy=False,
                               narrate=False, calendar=True, save=True, db=db_session)
    assert seen["end"].weekday() == 6
    # 与定时任务一致：交易日历往后多取一个月，够推算下周的 A 股休市
    assert seen["dates_end"] == seen["end"] + timedelta(days=30)
    assert resp.data["calendar"] is not None
    assert resp.data["saved"]["saved_week"] == seen["end"].isoformat()


@pytest.mark.asyncio
async def test_week_end_is_pure_date_with_policy(db_session, monkeypatch):
    """回归：开启政策采集时缓存键带 "|p" 后缀，
    week_end 不能被污染成 "2026-11-29|p"（否则历史落库同一周存两条）"""
    wrs.reset_cache()
    _stub_collectors(monkeypatch)

    facts = await wrs.collect_facts(db_session, end=date(2026, 11, 29), with_policy=True)
    assert facts["week_end"] == "2026-11-29"
    assert "|" not in facts["week_end"]
    # 落库键也是纯日期
    r = await wrs.save_weekly_facts(db_session, facts)
    assert r["saved_week"] == "2026-11-29"
    # 带不带政策是两份缓存，互不覆盖
    await wrs.collect_facts(db_session, end=date(2026, 11, 29), with_policy=False)
    assert facts["policy"] is not None       # 第二次调用没把第一份的政策块冲掉
    wrs.reset_cache()
