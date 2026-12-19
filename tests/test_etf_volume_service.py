"""宽基 ETF 量能监控回归 — 折算口径 / 采集链 / 聚合 / 卡片 / 历史 / 运行（零网络）

夹具的量级取自参考周报那周的真实数据：510300 日成交几十亿、159915 一百多亿。
"""

import asyncio
import sys
import os
from datetime import date, datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.services import etf_volume_service as v
from backend.services import fund_realtime_service as _frs

YI = 1e8
AT14 = datetime(2026, 12, 11, 14, 0, 0)          # 周五 14:00
WATCH = [
    {"code": "510300", "name": "沪深300ETF华泰柏瑞", "group": "沪深300"},
    {"code": "510310", "name": "沪深300ETF易方达", "group": "沪深300"},
    {"code": "512100", "name": "中证1000ETF南方", "group": "中证1000"},
    {"code": "159915", "name": "创业板ETF易方达", "group": "创业板"},
]


def _row(amount_yi, when=AT14, pct=-0.64, name="行情名"):
    return {"name": name, "price": 4.056, "pct": pct, "amount": amount_yi * YI,
            "when": when, "date": when.date().isoformat()}


def _days(n, amount_yi, end=date(2026, 12, 10)):
    """n 个交易日（按工作日倒数，不含 end 之后）的日线：[(日期, 元)] 升序"""
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append((d.isoformat(), amount_yi * YI))
        d -= timedelta(days=1)
    return sorted(out)


def _rows():
    # 成交额 = 该标的 14 点占比 × 折算全天成交额
    return {
        "510300": _row(0.701 * 40),     # 折算 40 亿，基准 50 亿 → 0.80x
        "510310": _row(0.790 * 10),     # 折算 10 亿，基准 40 亿 → 0.25x 缩量
        "512100": _row(0.736 * 60),     # 折算 60 亿，基准 30 亿 → 2.00x 放量
        "159915": _row(0.814 * 100),    # 折算 100 亿，基准 80 亿 → 1.25x
    }


def _daily():
    return {"510300": _days(20, 50), "510310": _days(20, 40),
            "512100": _days(20, 30), "159915": _days(20, 80)}


def _snap(rows=None, daily="default", at=AT14, watch=None, high_x=1.5, low_x=0.6, **kw):
    return v.build_snapshot(watch or WATCH, _rows() if rows is None else rows,
                            _daily() if daily == "default" else daily,
                            at, high_x, low_x, "腾讯", "雪球日线", **kw)


def _item(snap, code):
    return next(i for i in snap["items"] if i["code"] == code)


@pytest.fixture(autouse=True)
def _clean_state():
    saved = dict(_frs.FundRealtimeService._source_fail_until)
    _frs.FundRealtimeService._source_fail_until.clear()
    v._last_preview_at = 0.0
    v._em_kline_fail_until = 0.0
    assert not v._run_lock.locked()
    yield
    _frs.FundRealtimeService._source_fail_until.clear()
    _frs.FundRealtimeService._source_fail_until.update(saved)


class TestExpectedShare:
    def test_key_points_of_group_curve(self):
        f = v.expected_share
        assert f("999999", datetime(2026, 12, 11, 9, 29)) is None          # 开盘前
        assert f("999999", datetime(2026, 12, 11, 9, 30)) == 0.0
        assert f("999999", datetime(2026, 12, 11, 11, 30)) == pytest.approx(0.540)
        assert f("999999", datetime(2026, 12, 11, 12, 0)) == pytest.approx(0.540)    # 午休
        assert f("999999", datetime(2026, 12, 11, 13, 0)) == pytest.approx(0.540)
        assert f("999999", datetime(2026, 12, 11, 14, 0)) == pytest.approx(0.775)
        assert f("999999", datetime(2026, 12, 11, 15, 0)) == 1.0
        assert f("999999", datetime(2026, 12, 11, 16, 14)) == 1.0       # 收盘后：全天数据不折算

    def test_interpolates_inside_a_bar(self):
        assert v.expected_share("999999", datetime(2026, 12, 11, 9, 37, 30)) == pytest.approx(0.0665)

    def test_per_etf_value_is_exact_at_14h(self):
        f = v.expected_share
        assert f("510300", AT14) == pytest.approx(0.701)       # 尾盘集合竞价占比高，14 点时走得慢
        assert f("510310", AT14) == pytest.approx(0.790)
        assert f("159915", AT14) == pytest.approx(0.814)
        # 没有实测值的标的用组曲线
        assert f("512480", AT14) == pytest.approx(0.775)

    def test_curve_stays_monotonic_and_ends_at_one(self):
        """14 点之外是过渡出来的：全天单调不减、收盘回到 1.0"""
        for code in ("510300", "588000", "999999"):
            prev, t = 0.0, datetime(2026, 12, 11, 9, 30)
            while t.date() == date(2026, 12, 11):
                s = v.expected_share(code, t)
                assert s is not None and prev - 1e-9 <= s <= 1.0, (code, t, s, prev)
                prev, t = s, t + timedelta(minutes=1)
            assert prev == 1.0

    def test_close_ramp_is_rescaled(self):
        """14 点之后：占比低的标的爬得快、占比高的爬得慢，收盘都回到 1.0"""
        t = datetime(2026, 12, 11, 14, 30)
        own = v.SHARE_14H_BY_CODE
        slow = v.expected_share("510300", t) - own["510300"]
        fast = v.expected_share("588000", t) - own["588000"]
        group = v.expected_share("999999", t) - v.SHARE_14H_MID
        assert slow > group > fast > 0
        assert v.expected_share("510300", t) < group + v.SHARE_14H_MID < v.expected_share("588000", t)


class TestConfig:
    async def test_default_is_the_twelve(self, db_session):
        cfg = await v.get_config(db_session)
        assert cfg["watchlist"] == v.DEFAULT_WATCHLIST and len(cfg["watchlist"]) == 12
        assert cfg["watchlist"][0] == {"code": "510300", "name": "沪深300ETF华泰柏瑞", "group": "沪深300"}
        assert (cfg["high_x"], cfg["low_x"]) == (1.5, 0.6)

    async def test_save_and_reload(self, db_session):
        cfg = await v.save_config(db_session, {
            "watchlist": ["510300", {"code": "159915", "name": "创业板ETF易方达"},
                          {"code": "159919", "name": "沪深300ETF嘉实", "group": "自定义"},
                          {"code": "510300", "name": "重复的"},
                          {"code": "512480", "name": "半导体ETF"}],
            "high_x": 1.6, "low_x": 0.5})
        assert cfg["watchlist"] == [
            {"code": "510300", "name": "", "group": "沪深300"},          # 裸代码：从默认清单推断分组
            {"code": "159915", "name": "创业板ETF易方达", "group": "创业板"},
            {"code": "159919", "name": "沪深300ETF嘉实", "group": "自定义"},
            {"code": "512480", "name": "半导体ETF", "group": "其他"},
        ]
        assert (cfg["high_x"], cfg["low_x"]) == (1.6, 0.5)
        again = await v.get_config(db_session)
        assert again["watchlist"] == cfg["watchlist"] and again["low_x"] == 0.5

    async def test_partial_update_keeps_other_fields(self, db_session):
        cfg = await v.save_config(db_session, {"high_x": 2})
        assert cfg["high_x"] == 2.0 and cfg["low_x"] == 0.6 and len(cfg["watchlist"]) == 12
        assert (await v.save_config(db_session, {}))["high_x"] == 2.0

    async def test_rejects_bad_input_without_writing(self, db_session):
        before = await v.get_config(db_session)
        for bad in ({"watchlist": "510300"}, {"watchlist": ["51030"]}, {"watchlist": []},
                    {"watchlist": ["123456"] * 41}, {"watchlist": [{"code": "abcdef"}]},
                    {"high_x": 0}, {"high_x": 0.5}, {"high_x": "1.6"}, {"low_x": 2},
                    {"high_x": 11}):
            with pytest.raises(ValueError):
                await v.save_config(db_session, bad)
        assert await v.get_config(db_session) == before

    async def test_corrupt_stored_value_falls_back(self, db_session):
        from backend.models.system_config import SystemConfig
        from backend.utils.timezone import now_beijing

        now = now_beijing()
        db_session.add(SystemConfig(config_key=v.CFG_WATCHLIST, config_value="{not json",
                                    description="t", updated_at=now))
        db_session.add(SystemConfig(config_key=v.CFG_HIGH_X, config_value="abc",
                                    description="t", updated_at=now))
        await db_session.commit()
        cfg = await v.get_config(db_session)
        assert len(cfg["watchlist"]) == 12 and cfg["high_x"] == 1.5

    def test_infer_group(self):
        assert v.infer_group("科创50ETF易方达") == "科创50"      # 不能被上证50 的「50」先命中
        assert v.infer_group("上证50ETF华夏") == "上证50"
        assert v.infer_group("中证1000ETF南方") == "中证1000"
        assert v.infer_group("沪深300ETF华泰柏瑞") == "沪深300"
        assert v.infer_group("中证500ETF南方") == "中证500"
        assert v.infer_group("半导体ETF") == "其他"


class TestNormRow:
    def test_tencent_14_digit_time(self):
        row = v._norm_row("tencent", {"name": "沪深300ETF", "price": "4.056", "pct": -0.64,
                                      "amount": 444485600.0, "time": "20261211150003"}, AT14)
        assert row == {"name": "沪深300ETF", "price": 4.056, "pct": -0.64, "amount": 444485600.0,
                       "when": datetime(2026, 12, 11, 15, 0, 3), "date": "2026-12-11"}

    def test_xueqiu_text_time(self):
        row = v._norm_row("xueqiu", {"name": "创业板ETF", "amount": 14453000000.0,
                                     "time": "2026-12-11 14:00:00", "date": "2026-12-11"}, AT14)
        assert row["date"] == "2026-12-11" and row["when"] == AT14

    def test_eastmoney_time_only_uses_data_date(self):
        """东财的更新时间只有时分秒，日期在「数据日期」里"""
        row = v._norm_row("eastmoney", {"name": "沪深300ETF", "price": 4.056, "pct": -0.64,
                                        "amount": 1.0, "time": "15:00:03", "date": "2026-12-10"},
                          datetime(2026, 12, 13, 10, 0))
        assert row["when"] == datetime(2026, 12, 10, 15, 0, 3) and row["date"] == "2026-12-10"

    def test_unparseable_time_falls_back_to_sample_time(self):
        row = v._norm_row("tencent", {"name": "x", "amount": 1.0, "time": ""}, AT14)
        assert row["when"] is None and row["date"] == ""


class TestFetchQuotes:
    @staticmethod
    def _tx_text(*specs):
        lines = []
        for code, name, pct, amount_wan in specs:
            f = [""] * 50
            f[0], f[1], f[2], f[3], f[4] = "1", name, code, "4.056", "4.082"
            f[6], f[7], f[30], f[32], f[37], f[38], f[49] = "100", "90", "20261211150003", pct, amount_wan, "0.5", "1.2"
            pre = "sh" if code[0] == "5" else "sz"
            lines.append('v_%s="%s";' % (pre + code, "~".join(f)))
        return "\n".join(lines)

    def _patch_tencent(self, monkeypatch, text):
        calls, seen = [], []

        class _Resp:
            def __init__(self, body):
                self.text, self.encoding = body, None

        def _get(url, headers=None, timeout=None, **kw):
            calls.append(url)
            return _Resp(text)
        monkeypatch.setattr(v.requests, "get", _get)
        return calls

    async def test_tencent_first_other_levels_untouched(self, monkeypatch):
        calls = self._patch_tencent(monkeypatch, self._tx_text(
            ("510300", "沪深300ETF", "-0.64", "44448.56"), ("159915", "创业板ETF", "1.20", "117627.00")))

        async def _never(*a, **k):
            raise AssertionError("腾讯给全了就不该再打东财 / 雪球")
        monkeypatch.setattr(v, "_em_spot_rows", _never)
        monkeypatch.setattr(v, "_xq_quotes", _never)

        rows, source = await v.fetch_quotes(["510300", "159915"], AT14)
        assert source == "腾讯" and len(calls) == 1
        assert "sh510300,sz159915" in calls[0]
        assert rows["510300"]["amount"] == pytest.approx(444485600.0)      # 万 → 元
        assert rows["510300"]["when"] == datetime(2026, 12, 11, 15, 0, 3)
        assert rows["159915"]["pct"] == 1.2

    async def test_missing_codes_are_filled_from_next_levels(self, monkeypatch):
        self._patch_tencent(monkeypatch, self._tx_text(("510300", "沪深300ETF", "-0.64", "44448.56")))

        async def _em(codes):
            assert codes == ["159915", "588000"]            # 只补腾讯没给的两个
            return {"159915": {"name": "创业板ETF", "price": 2.2, "pct": 1.2, "amount": 1.0,
                               "time": "15:00:03", "date": "2026-12-11"}}

        async def _xq(codes):
            assert codes == ["588000"]                      # 再补东财没给的
            return {"588000": {"name": "科创50ETF华夏", "price": 1.0, "pct": -1.04,
                               "amount": 5.0, "time": "2026-12-11 15:00:00", "date": "2026-12-11"}}
        monkeypatch.setattr(v, "_em_spot_rows", _em)
        monkeypatch.setattr(v, "_xq_quotes", _xq)

        rows, source = await v.fetch_quotes(["510300", "159915", "588000"], AT14)
        assert source == "腾讯+东财+雪球" and set(rows) == {"510300", "159915", "588000"}
        assert rows["159915"]["when"] == datetime(2026, 12, 11, 15, 0, 3)

    async def test_level_failure_moves_on(self, monkeypatch):
        async def _tx(codes):
            raise ConnectionError("tencent down")

        async def _xq(codes):
            return {"510300": {"name": "沪深300ETF华泰柏瑞", "price": 4.056, "pct": -0.64,
                               "amount": 4444856259.0, "time": "2026-12-11 15:00:00"}}
        monkeypatch.setattr(v, "_tencent_rows", _tx)
        monkeypatch.setattr(v, "_xq_quotes", _xq)

        async def _em(codes):
            return {}
        monkeypatch.setattr(v, "_em_spot_rows", _em)
        rows, source = await v.fetch_quotes(["510300"], AT14)
        assert source == "雪球" and rows["510300"]["amount"] == pytest.approx(4444856259.0)

    async def test_all_levels_down_is_empty(self, monkeypatch):
        async def _down(codes):
            raise ConnectionError("down")
        monkeypatch.setattr(v, "_tencent_rows", _down)
        monkeypatch.setattr(v, "_em_spot_rows", _down)
        monkeypatch.setattr(v, "_xq_quotes", _down)
        assert await v.fetch_quotes(["510300"], AT14) == ({}, "")

    async def test_shared_breaker_skips_tencent(self, monkeypatch):
        import time
        _frs.FundRealtimeService._source_fail_until[_frs.TENCENT_SOURCE] = time.time() + 300
        calls = self._patch_tencent(monkeypatch, "")

        async def _xq(codes):
            return {"510300": {"name": "x", "amount": 1.0, "time": "2026-12-11 14:00:00"}}
        monkeypatch.setattr(v, "_xq_quotes", _xq)

        async def _em(codes):
            return {}
        monkeypatch.setattr(v, "_em_spot_rows", _em)
        _rows, source = await v.fetch_quotes(["510300"], AT14)
        assert calls == [] and source == "雪球"            # 腾讯已熔断：不去撞，直接下一级


class TestFetchDaily:
    async def test_eastmoney_first_then_xueqiu_after_first_failure(self, monkeypatch):
        em, xq = [], []

        async def _em(code, start, end):
            em.append(code)
            raise ConnectionError("RemoteDisconnected")
        monkeypatch.setattr(v, "_em_kline", _em)

        async def _xq(code):
            xq.append(code)
            return [("2026-12-10", 1.0), ("2026-12-11", 2.0)]
        monkeypatch.setattr(v, "_xq_kline", _xq)

        series, source = await v.fetch_daily(["510300", "510310", "159915"], date(2026, 12, 11))
        assert em == ["510300"]                           # 东财挂了一次，本轮不再打它
        assert xq == ["510300", "510310", "159915"]
        assert source == "雪球日线" and series["510300"][1] == ("2026-12-11", 2.0)
        assert v._em_kline_fail_until > 0                 # 并静默一段时间

    async def test_eastmoney_cooldown_is_respected(self, monkeypatch):
        import time
        v._em_kline_fail_until = time.time() + 100

        async def _em(*a):
            raise AssertionError("东财日线在静默期内，不该再请求")

        async def _xq(code):
            return [("2026-12-10", 1.0)]
        monkeypatch.setattr(v, "_em_kline", _em)
        monkeypatch.setattr(v, "_xq_kline", _xq)
        _series, source = await v.fetch_daily(["510300"], date(2026, 12, 11))
        assert source == "雪球日线"

    async def test_mixed_and_parsing_of_eastmoney_frame(self, monkeypatch):
        import pandas as pd

        async def _em(code, start, end):
            if code == "159845":
                return []                                # 东财没有这只 → 落到雪球
            return [("2026-12-10", 3.0), ("2026-12-11", 4.0)]
        monkeypatch.setattr(v, "_em_kline", _em)

        async def _xq(code):
            return [("2026-12-11", 7.0)]
        monkeypatch.setattr(v, "_xq_kline", _xq)

        series, source = await v.fetch_daily(["510300", "159845"], date(2026, 12, 11))
        assert source == "东财日线+雪球日线"
        assert series == {"510300": [("2026-12-10", 3.0), ("2026-12-11", 4.0)],
                          "159845": [("2026-12-11", 7.0)]}

    async def test_eastmoney_frame_parser(self, monkeypatch):
        """东财日线：只取 日期 / 成交额 两列，按日期升序"""
        import akshare as ak
        import pandas as pd
        from backend.data_sources import akshare_adapter as aa

        df = pd.DataFrame({"日期": ["2026-12-11", "2026-12-10"], "开盘": [1, 1], "收盘": [1, 1],
                           "最高": [1, 1], "最低": [1, 1], "成交量": [10, 10],
                           "成交额": [4444856259.0, float("nan")], "振幅": [1, 1],
                           "涨跌幅": [-0.64, 1.0], "涨跌额": [0, 0], "换手率": [1, 1]})
        seen = {}

        async def _call(self, func, *a, **k):
            seen["func"], seen["kw"] = func, k
            return df
        monkeypatch.setattr(aa.AKShareAdapter, "_call", _call)
        bars = await v._em_kline("510300", "20261027", "20261211")
        assert seen["func"] is ak.fund_etf_hist_em
        assert seen["kw"]["symbol"] == "510300" and seen["kw"]["adjust"] == ""
        assert seen["kw"]["start_date"] == "20261027" and seen["kw"]["end_date"] == "20261211"
        assert bars == [("2026-12-11", 4444856259.0)]     # NaN 行丢弃

    async def test_xueqiu_failure_leaves_code_out(self, monkeypatch):
        async def _xq(code):
            raise RuntimeError("cooldown")
        monkeypatch.setattr(v, "_xq_kline", _xq)
        monkeypatch.setattr(v, "_em_kline", _xq)
        assert await v.fetch_daily(["510300"], date(2026, 12, 11)) == ({}, "")


class TestSnapshot:
    def test_live_multiples_use_time_adjustment(self):
        snap = _snap()
        by = {i["code"]: i for i in snap["items"]}
        assert by["510300"]["share"] == pytest.approx(0.701)
        assert by["510300"]["proj"] == pytest.approx(40 * YI)
        assert [by[c]["mult"] for c in ("510300", "510310", "512100", "159915")] == \
            pytest.approx([0.8, 0.25, 2.0, 1.25])
        assert [by[c]["flag"] for c in ("510300", "510310", "512100", "159915")] == ["", "low", "high", ""]
        assert snap["is_live"] is True and snap["label"] == "14:00" and snap["quote_date"] == "2026-12-11"
        assert snap["share_range"] == pytest.approx([0.701, 0.814])

    def test_total_and_groups(self):
        snap = _snap()
        t = snap["total"]
        assert t["count"] == 4
        assert t["amount"] == pytest.approx(161.5 * YI)      # 截至时点的成交额直接相加
        assert t["proj"] == pytest.approx(210 * YI) and t["base"] == pytest.approx(200 * YI)
        assert t["mult"] == pytest.approx(1.05)
        assert t["raw"] == pytest.approx(0.8075)             # 不折算会低估成 0.81x
        assert t["flag"] == ""
        assert [(g["group"], g["count"]) for g in snap["groups"]] == [
            ("沪深300", 2), ("中证1000", 1), ("创业板", 1)]     # 分组顺序：默认六大指数族在前
        hs = snap["groups"][0]
        assert hs["proj"] == pytest.approx(50 * YI) and hs["base"] == pytest.approx(90 * YI)
        assert hs["mult"] == pytest.approx(50 / 90)
        assert snap["groups"][1]["flag"] == "high" and snap["groups"][0]["flag"] == "low"
        assert snap["missing"] == {"no_quote": [], "no_base": [], "no_share": [],
                                   "stale_base": []}

    def test_stale_baseline_is_annotated_not_rejected(self):
        """基准整体偏旧时保留倍数并标注缺口（M6）：带标注的数字比没有数字有用"""
        at = datetime(2026, 12, 18, 14, 0)
        rows = {"510300": _row(0.701 * 40, when=at)}
        daily = {"510300": _days(20, 50, end=date(2026, 12, 9))}   # 基准停在 12-09
        snap = _snap(rows, daily, at, watch=WATCH[:1])
        it = _item(snap, "510300")
        assert it["mult"] == pytest.approx(0.8)                   # 数字照常给
        assert it["base_end"] == "2026-12-09"
        assert it["base_gap_days"] == 6                           # 12-10 ~ 12-17 六个交易日
        assert snap["missing"]["stale_base"] == [
            {"code": "510300", "name": it["name"],
             "base_end": "2026-12-09", "gap_days": 6}]
        assert "基准截至 12-09，缺 6 个交易日（1 只受影响）" in v.build_card(snap)

    def test_fresh_baseline_has_no_annotation(self):
        snap = _snap()
        assert all((i.get("base_gap_days") or 0) == 0 for i in snap["items"])
        assert snap["missing"]["stale_base"] == []
        assert "基准截至" not in v.build_card(snap)

    def test_not_live_is_full_day_and_excludes_quote_date(self):
        """周末预览：行情是周五全天数据 → 不折算；基准只算严格早于行情日的日子"""
        at = datetime(2026, 12, 13, 10, 0)                  # 周日
        rows = {"510300": _row(40, when=datetime(2026, 12, 11, 15, 0, 3))}
        daily = {"510300": _days(20, 50) + [("2026-12-11", 9999 * YI)]}   # 行情当日的日线不能进基准
        snap = _snap(rows, daily, at, watch=WATCH[:1])
        it = _item(snap, "510300")
        assert snap["is_live"] is False and snap["label"] == "12-11 全天"
        assert it["share"] == 1.0 and it["proj"] == pytest.approx(40 * YI)
        assert it["base"] == pytest.approx(50 * YI) and it["base_days"] == 20
        assert it["mult"] == pytest.approx(0.8)

    def test_baseline_uses_last_twenty_days_only(self):
        daily = {"510300": _days(25, 10) + [("2026-11-10", 1000 * YI)]}    # 第 26 个交易日前的异常值不参与
        daily["510300"] = sorted(daily["510300"])
        it = _item(_snap({"510300": _row(40)}, daily, watch=WATCH[:1]), "510300")
        assert it["base_days"] == 20 and it["base"] == pytest.approx(10 * YI)

    def test_insufficient_baseline_means_no_multiple(self):
        it = _item(_snap({"510300": _row(40)}, {"510300": _days(9, 50)}, watch=WATCH[:1]), "510300")
        assert it["mult"] is None and it["flag"] == "" and it["amount"] == pytest.approx(40 * YI)
        assert _snap({"510300": _row(40)}, {"510300": _days(9, 50)},
                     watch=WATCH[:1])["missing"]["no_base"] == ["沪深300ETF华泰柏瑞"]

    def test_baseline_falls_back_to_own_history(self):
        """两路日线都没有时，用自存历史里的全天成交额补足基准；日线优先于历史"""
        hist = {"days": {d: {"510300": {"full": 80 * YI}} for d, _ in _days(25, 1)}}
        daily = {"510300": _days(5, 20)}
        it = _item(_snap({"510300": _row(40)}, daily, watch=WATCH[:1], history=hist), "510300")
        assert it["base_days"] == 20
        assert it["base"] == pytest.approx((5 * 20 + 15 * 80) / 20 * YI)

    def test_preopen_quote_has_no_multiple(self):
        at = datetime(2026, 12, 11, 9, 20)
        snap = _snap({"510300": _row(0.01, when=at)}, watch=WATCH[:1], at=at)
        it = _item(snap, "510300")
        assert it["share"] is None and it["proj"] is None and it["mult"] is None
        assert snap["missing"]["no_share"] == ["沪深300ETF华泰柏瑞"]

    def test_after_close_is_not_adjusted(self):
        at = datetime(2026, 12, 11, 15, 30)
        it = _item(_snap({"510300": _row(50, when=datetime(2026, 12, 11, 15, 0, 3))},
                         watch=WATCH[:1], at=at), "510300")
        assert it["share"] == 1.0 and it["mult"] == pytest.approx(1.0)
        assert it["live"] is True                          # 当天的全天数据

    def test_stale_quote_is_handled_per_etf(self):
        """某只停牌 / 无成交：行情日早于其他标的 → 它自己按全天口径、基准截止到它的行情日之前"""
        rows = _rows()
        rows["510310"] = _row(10, when=datetime(2026, 12, 10, 15, 0, 0))
        rows["510310"]["date"] = "2026-12-10"
        daily = _daily()
        daily["510310"] = _days(21, 40) + [("2026-12-10", 9999 * YI)]
        daily["510310"] = sorted(daily["510310"])
        snap = _snap(rows, daily)
        it = _item(snap, "510310")
        assert snap["quote_date"] == "2026-12-11"          # 整体按多数标的的行情日
        assert it["live"] is False and it["share"] == 1.0
        assert it["base"] == pytest.approx(40 * YI) and it["mult"] == pytest.approx(0.25)

    def test_missing_quote_is_listed_not_dropped(self):
        rows = _rows()
        rows.pop("512100")
        snap = _snap(rows)
        it = _item(snap, "512100")
        assert it["status"] == "no_quote" and "mult" not in it
        assert snap["missing"]["no_quote"] == ["中证1000ETF南方"]
        assert snap["total"]["count"] == 3
        assert [g["group"] for g in snap["groups"]] == ["沪深300", "创业板"]

    def test_thresholds_are_configurable(self):
        snap = _snap(high_x=1.2, low_x=0.9)
        flags = {i["code"]: i["flag"] for i in snap["items"]}
        assert flags == {"510300": "low", "510310": "low", "512100": "high", "159915": "high"}
        assert snap["total"]["flag"] == "" and snap["high_x"] == 1.2      # 合计 1.05x 落在两个阈值之间

    def test_name_falls_back_to_quote_then_code(self):
        rows = _rows()
        rows["510300"]["name"] = "沪深300ETF华泰柏瑞"
        watch = [{"code": "510300", "name": "", "group": "沪深300"},
                 {"code": "512100", "name": "", "group": "中证1000"}]
        snap = _snap(rows, watch=watch)
        assert _item(snap, "510300")["name"] == "沪深300ETF华泰柏瑞"
        rows.pop("512100")
        assert _item(_snap(rows, watch=watch), "512100")["name"] == "512100"

    def test_no_quote_at_all(self):
        snap = _snap({})
        assert snap["total"] is None and snap["groups"] == [] and snap["is_live"] is False
        assert len(snap["missing"]["no_quote"]) == 4 and snap["share_range"] is None


class TestHistory:
    def test_backfills_full_and_records_a14_only_in_window(self):
        hist = {"names": {}, "days": {}}
        snap = _snap()
        hist = v.update_history(hist, _daily(), snap)
        assert hist["days"]["2026-12-10"]["510300"]["full"] == pytest.approx(50 * YI)
        assert hist["days"]["2026-12-10"]["510300"].get("a14") is None     # 历史日没有 14 点采样
        assert hist["names"]["510300"] == "沪深300ETF华泰柏瑞"
        # 14:00 的盘中采样记 a14（留给日后按标的校准系数）；窗口外不记
        at = datetime(2026, 12, 11, 14, 2)
        snap2 = _snap({c: _row(r["amount"] / YI, when=at) for c, r in _rows().items()}, at=at)
        hist = v.update_history(hist, {}, snap2)
        assert hist["days"]["2026-12-11"]["510300"]["a14"] == pytest.approx(0.701 * 40 * YI)
        at = datetime(2026, 12, 11, 14, 40)
        snap3 = _snap({c: _row(r["amount"] / YI, when=at) for c, r in _rows().items()}, at=at)
        hist = v.update_history(hist, {}, snap3)
        assert hist["days"]["2026-12-11"]["510300"]["a14"] == pytest.approx(0.701 * 40 * YI)   # 没被覆盖

    def test_offline_sample_records_no_a14(self):
        at = datetime(2026, 12, 13, 10, 0)
        snap = _snap({"510300": _row(40, when=datetime(2026, 12, 11, 15, 0, 3))},
                     {"510300": [("2026-12-11", 40 * YI)]}, at, watch=WATCH[:1])
        hist = v.update_history(None, {"510300": [("2026-12-11", 40 * YI)]}, snap)
        assert hist == {"names": {"510300": "沪深300ETF华泰柏瑞"},
                        "days": {"2026-12-11": {"510300": {"full": 40 * YI}}}}

    def test_capped_and_does_not_mutate_input(self):
        hist = {"names": {}, "days": {d: {"510300": {"full": 1.0}}
                                      for d, _ in _days(130, 1, end=date(2026, 12, 10))}}
        before = len(hist["days"])
        out = v.update_history(hist, {}, _snap({}))
        assert before == 130 and len(hist["days"]) == 130
        assert len(out["days"]) == v.HISTORY_DAYS and "2026-06-15" not in out["days"]

    def test_unfinished_day_bar_not_stored_before_close(self):
        """盘中日线带的当日 K 线只走了约四分之三，不能当全天成交额入库（M6）"""
        at = datetime(2026, 12, 11, 14, 0)
        snap = _snap({}, at=at, watch=WATCH[:1])
        hist = v.update_history(None, {"510300": [("2026-12-10", 50 * YI),
                                                  ("2026-12-11", 31 * YI)]}, snap)
        assert "2026-12-10" in hist["days"]
        assert "2026-12-11" not in hist["days"]

    def test_finished_day_bar_stored_after_close(self):
        at = datetime(2026, 12, 11, 15, 5)
        snap = _snap({}, at=at, watch=WATCH[:1])
        hist = v.update_history(None, {"510300": [("2026-12-11", 50 * YI)]}, snap)
        assert hist["days"]["2026-12-11"]["510300"]["full"] == pytest.approx(50 * YI)

    def test_previous_day_bar_still_stored_before_close(self):
        """15:00 前只拦「采样日当天」那一根，更早的完整日线照常回填"""
        at = datetime(2026, 12, 14, 10, 0)
        snap = _snap({}, at=at, watch=WATCH[:1])
        hist = v.update_history(None, {"510300": [("2026-12-11", 50 * YI)]}, snap)
        assert hist["days"]["2026-12-11"]["510300"]["full"] == pytest.approx(50 * YI)


class TestCard:
    def test_live_card(self):
        snap = _snap()
        snap["card"] = v.build_card(snap)
        snap["title"] = v.build_title(snap)
        assert snap["title"] == "📊 宽基ETF量能 · 14:00"
        assert snap["card"] == "\n".join([
            "**4 只宽基 ETF 截至 14:00 成交 161.5 亿，折算全天 210.0 亿，为近 20 个交易日均值的 1.05x**",
            "🔺 放量：中证1000ETF南方 2.00x",
            "🔻 缩量：沪深300ETF易方达 0.25x",
            "**分组**：沪深300 35.9 亿 0.56x｜中证1000 44.2 亿 2.00x｜创业板 81.4 亿 1.25x",
            "**逐只**（成交额 · 量能倍数 · 涨跌）",
            "- 创业板ETF易方达 159915：81.4 亿 · 1.25x · -0.64%",
            "- 中证1000ETF南方 512100：44.2 亿 · 2.00x · -0.64%",
            "- 沪深300ETF华泰柏瑞 510300：28.0 亿 · 0.80x · -0.64%",
            "- 沪深300ETF易方达 510310：7.9 亿 · 0.25x · -0.64%",
            "数据来源：行情 腾讯 · 日线基准 雪球日线；14:00 累计成交约占全天 70%~81%，已折算（折算前 0.81x）",
            v.DISCLAIMER,
        ])
        for banned in ("|-", "#", "<", "~~"):
            assert banned not in snap["card"]                 # lark_md 不支持的写法

    def test_offline_card_says_not_adjusted(self):
        at = datetime(2026, 12, 13, 10, 0)
        snap = _snap({"510300": _row(40, when=datetime(2026, 12, 11, 15, 0, 3))},
                     {"510300": _days(20, 50)}, at, watch=WATCH[:1])
        card = v.build_card(snap)
        assert v.build_title(snap) == "📊 宽基ETF量能 · 12-11 全天"
        assert card.splitlines()[0] == "**1 只宽基 ETF（12-11）全天成交 40.0 亿，为近 20 个交易日均值的 0.80x**"
        assert card.splitlines()[-2] == "数据来源：行情 腾讯 · 日线基准 雪球日线；非交易时段，为上一交易日全天数据，未折算"
        assert card.splitlines()[-1] == v.DISCLAIMER

    def test_quiet_day_line(self):
        snap = _snap({"512100": _row(0.736 * 30)}, {"512100": _days(20, 30)}, watch=WATCH[2:3])
        card = v.build_card(snap)
        assert "没有标的触及放量（≥1.5x）" in card or "量能异动档" in card
        assert "🔺" not in card and "🔻" not in card
        assert "**分组**：中证1000 22.1 亿 1.00x" in card

    def test_missing_data_is_called_out(self):
        rows = _rows()
        rows.pop("512100")
        card = v.build_card(_snap(rows, {"510300": _days(20, 50), "510310": _days(20, 40), "159915": _days(3, 80)}))
        assert "未取到行情：中证1000ETF南方" in card
        assert "基准不足（日线不到 10 个交易日）或尚未开盘，不出倍数：创业板ETF易方达" in card
        assert "- 创业板ETF易方达 159915：81.4 亿 · — · -0.64%" in card

    def test_no_data_card(self):
        assert v.build_card(_snap({})) == "本次没有取到任何监控标的的行情（腾讯 / 东财 / 雪球均未返回数据）。"

    def test_long_list_is_trimmed_but_keeps_headline_and_disclaimer(self):
        watch = [{"code": "%06d" % (500000 + i), "name": "名字很长的宽基指数交易型开放式指数证券投资基金%02d" % i,
                  "group": "组%d" % (i % 6)} for i in range(v.MAX_WATCHLIST)]
        at = AT14
        rows = {w["code"]: _row(0.775 * (i + 1), name=w["name"]) for i, w in enumerate(watch)}
        snap = v.build_snapshot(watch, rows, {}, at, 1.5, 0.6, "腾讯", "")
        card = v.build_card(snap)
        assert len(card) <= v.MAX_CARD_CHARS and card.endswith(v.DISCLAIMER)
        assert "40 只宽基 ETF" in card.splitlines()[0] and "**分组**：" in card
        assert "…其余" in card and "只见页面" in card
        assert card.count("\n- ") < v.MAX_WATCHLIST

    def test_format_helpers(self):
        assert (v.fmt_yi(161.5 * YI), v.fmt_yi(1.5e12), v.fmt_yi(None)) == ("161.5 亿", "1.50 万亿", "—")
        assert (v.fmt_x(1.05), v.fmt_x(None)) == ("1.05x", "—")
        assert (v.fmt_pct(-0.64), v.fmt_pct(2), v.fmt_pct(None)) == ("-0.64%", "+2.00%", "—")


class TestRunSnapshot:
    @pytest.fixture(autouse=True)
    async def _four_etf_watchlist(self, db_session):
        """这一类的用例都盯 4 只（要盯默认 12 只的用例自己改回去）"""
        await v.save_config(db_session, {"watchlist": WATCH})

    @staticmethod
    def _stub_collections(monkeypatch, rows=None, calls=None):
        async def _q(codes, at):
            calls.append("quotes") if calls is not None else None
            return (_rows() if rows is None else rows), "腾讯"

        async def _d(codes, day):
            calls.append("daily") if calls is not None else None
            return _daily(), "雪球日线"
        monkeypatch.setattr(v, "fetch_quotes", _q)
        monkeypatch.setattr(v, "fetch_daily", _d)

    @staticmethod
    async def _channel(db, name="测试飞书", enabled=True, webhook="https://open.feishu.cn/hook/x"):
        from backend.models.push_channel import PushChannel

        db.add(PushChannel(name=name, channel_type="feishu", webhook_url=webhook,
                           token="", enabled=enabled))
        await db.commit()

    @staticmethod
    def _stub_push(monkeypatch):
        from backend.push.feishu import FeishuPush

        sent = []

        async def _send(self, content, title=None):
            sent.append((self.webhook_url, title, content))
            return True
        monkeypatch.setattr(FeishuPush, "send", _send)
        return sent

    async def test_preview_stores_result_and_history_without_pushing(self, db_session, monkeypatch):
        calls = []
        self._stub_collections(monkeypatch, calls=calls)
        sent = self._stub_push(monkeypatch)
        out = await v.run_snapshot(db_session, preview=True, now=AT14)
        assert calls == ["quotes", "daily"] and sent == []
        assert out["pushed"] is None and out["reused"] is False and out["total"]["mult"] == pytest.approx(1.05)
        assert "pushed" not in (await v.get_latest(db_session))[0]      # 落库的是纯快照
        latest, _at = await v.get_latest(db_session)
        assert latest["card"] == out["card"] and latest["watch_key"] == "510300|510310|512100|159915"
        from backend.services.fund_cache_service import get_cached_json
        hist, _at = await get_cached_json(db_session, v.HISTORY_KEY)
        assert hist["days"]["2026-12-11"]["510300"]["a14"] == pytest.approx(0.701 * 40 * YI)

    async def test_preview_has_a_cooldown(self, db_session, monkeypatch):
        calls = []
        self._stub_collections(monkeypatch, calls=calls)
        await v.run_snapshot(db_session, preview=True, now=AT14)
        with pytest.raises(v.CooldownError):
            await v.run_snapshot(db_session, preview=True, now=AT14)
        assert calls == ["quotes", "daily"] and v.preview_cooldown_left() > 0

    async def test_push_right_after_preview_sends_that_same_card(self, db_session, monkeypatch):
        calls = []
        self._stub_collections(monkeypatch, calls=calls)
        sent = self._stub_push(monkeypatch)
        await self._channel(db_session)
        previewed = await v.run_snapshot(db_session, preview=True, now=AT14)
        out = await v.run_snapshot(db_session, push=True, now=AT14 + timedelta(seconds=60))
        assert calls == ["quotes", "daily"]                        # 不重算、不再打行情源
        assert out["reused"] is True and out["pushed"] is True and out["push_channel"] == "测试飞书"
        assert sent == [("https://open.feishu.cn/hook/x", previewed["title"], previewed["card"])]

    async def test_push_recomputes_when_snapshot_is_stale(self, db_session, monkeypatch):
        calls = []
        self._stub_collections(monkeypatch, calls=calls)
        self._stub_push(monkeypatch)
        await self._channel(db_session)
        await v.run_snapshot(db_session, push=True, now=AT14)
        out = await v.run_snapshot(db_session, push=True, now=AT14 + timedelta(seconds=301))
        assert calls == ["quotes", "daily"] * 2 and out["reused"] is False

    async def test_push_recomputes_when_watchlist_changed(self, db_session, monkeypatch):
        calls = []
        self._stub_collections(monkeypatch, calls=calls)
        self._stub_push(monkeypatch)
        await self._channel(db_session)
        await v.run_snapshot(db_session, preview=True, now=AT14)
        await v.save_config(db_session, {"watchlist": ["510050"]})
        out = await v.run_snapshot(db_session, push=True, now=AT14 + timedelta(seconds=10))
        assert calls == ["quotes", "daily"] * 2 and out["reused"] is False
        assert out["watch_key"] == "510050"

    async def test_push_without_usable_channel(self, db_session, monkeypatch):
        self._stub_collections(monkeypatch)
        with pytest.raises(ValueError, match="飞书渠道"):
            await v.run_snapshot(db_session, push=True, now=AT14)
        await self._channel(db_session, name="停用的", enabled=False, webhook="")
        with pytest.raises(ValueError, match="飞书渠道"):
            await v.run_snapshot(db_session, push=True, now=AT14)

    async def test_channel_id_selects_that_channel(self, db_session, monkeypatch):
        from backend.models.push_channel import PushChannel

        self._stub_collections(monkeypatch)
        sent = self._stub_push(monkeypatch)
        await self._channel(db_session, name="甲", webhook="https://open.feishu.cn/hook/a")
        db_session.add(PushChannel(name="乙", channel_type="feishu",
                                   webhook_url="https://open.feishu.cn/hook/b", enabled=True))
        await db_session.commit()
        target = (await db_session.execute(
            __import__("sqlalchemy").select(PushChannel).where(PushChannel.name == "乙")
        )).scalars().first()
        out = await v.run_snapshot(db_session, push=True, channel_id=target.id, now=AT14)
        assert out["push_channel"] == "乙" and sent[0][0] == "https://open.feishu.cn/hook/b"

    async def test_no_quotes_means_no_push(self, db_session, monkeypatch):
        self._stub_collections(monkeypatch, rows={})
        sent = self._stub_push(monkeypatch)
        await self._channel(db_session)
        out = await v.run_snapshot(db_session, push=True, now=AT14)
        assert out["pushed"] is None and out["push_skipped"] == "没有取到行情，未推送"
        assert sent == [] and out["card"].startswith("本次没有取到")

    async def test_failed_push_is_reported(self, db_session, monkeypatch):
        from backend.push.feishu import FeishuPush

        self._stub_collections(monkeypatch)
        await self._channel(db_session)

        async def _send(self, content, title=None):
            return False
        monkeypatch.setattr(FeishuPush, "send", _send)
        out = await v.run_snapshot(db_session, push=True, now=AT14)
        assert out["pushed"] is False and "飞书推送失败" in out["push_skipped"]

    async def test_only_one_run_at_a_time(self, db_session, monkeypatch):
        assert v._run_lock.acquire(blocking=False)
        try:
            with pytest.raises(v.BusyError):
                await v.run_snapshot(db_session, push=True, now=AT14)
        finally:
            v._run_lock.release()
        # 出异常时锁要放开，否则之后永远 Busy
        async def _boom(codes, at):
            raise RuntimeError("boom")
        monkeypatch.setattr(v, "fetch_quotes", _boom)
        with pytest.raises(RuntimeError, match="boom"):
            await v.run_snapshot(db_session, push=True, now=AT14)
        assert not v._run_lock.locked()

    async def test_uses_default_watchlist(self, db_session, monkeypatch):
        await v.save_config(db_session, {"watchlist": v.DEFAULT_WATCHLIST})
        self._stub_collections(monkeypatch, rows={w["code"]: _row(100) for w in v.DEFAULT_WATCHLIST})
        await self._channel(db_session)
        self._stub_push(monkeypatch)
        out = await v.run_snapshot(db_session, push=True, now=AT14)
        assert out["total"]["count"] == 12 and len(out["groups"]) == 6


class TestResolveCode:
    async def test_rejects_bad_code(self):
        for bad in ("", "51030", "1234567", "abcdef"):
            with pytest.raises(ValueError, match="6 位数字"):
                await v.resolve_code(bad)

    async def test_name_prefers_xueqiu(self, monkeypatch):
        async def _tx(codes):
            return {"510300": {"name": "沪深300ETF", "price": "4.056", "pct": "-0.64",
                               "amount": 3.0, "fund_type": "etf"}}
        monkeypatch.setattr(v, "_tencent_rows", _tx)

        async def _detail(code):
            return {"name": "沪深300ETF华泰柏瑞"}
        monkeypatch.setattr(v, "_xq_detail", _detail)
        assert await v.resolve_code(" 510300 ") == {
            "code": "510300", "name": "沪深300ETF华泰柏瑞", "group": "沪深300",
            "price": 4.056, "pct": -0.64, "amount": 3.0, "is_etf": True, "source": "雪球"}

    async def test_falls_back_to_tencent_name(self, monkeypatch):
        async def _tx(codes):
            return {"600519": {"name": "贵州茅台", "price": "1500", "pct": "0.1",
                               "amount": 3.0, "fund_type": None}}
        monkeypatch.setattr(v, "_tencent_rows", _tx)

        async def _detail(code):
            return {}
        monkeypatch.setattr(v, "_xq_detail", _detail)
        out = await v.resolve_code("600519")
        assert out["name"] == "贵州茅台" and out["is_etf"] is False and out["source"] == "腾讯"

    async def test_unknown_code(self, monkeypatch):
        async def _tx(codes):
            return {}
        monkeypatch.setattr(v, "_tencent_rows", _tx)

        async def _detail(code):
            return {}
        monkeypatch.setattr(v, "_xq_detail", _detail)
        with pytest.raises(ValueError, match="查不到"):
            await v.resolve_code("999999")

    async def test_xueqiu_only(self, monkeypatch):
        async def _tx(codes):
            return {}
        monkeypatch.setattr(v, "_tencent_rows", _tx)

        async def _detail(code):
            return {"name": "创业板ETF易方达", "price": 2.2, "pct": 1.2, "amount": 5.0}
        monkeypatch.setattr(v, "_xq_detail", _detail)
        out = await v.resolve_code("159915")
        assert out == {"code": "159915", "name": "创业板ETF易方达", "group": "创业板",
                       "price": 2.2, "pct": 1.2, "amount": 5.0, "is_etf": None, "source": "雪球"}


class TestSurgeAlert:
    """异常放量醒目标红（2026-12-13）

    需求：每日 14:00 固定推完整卡片，同时达到 surge_x（默认 3x）的标的
    要在标题和卡片顶部醒目标红，用户不点开也能看到。
    """

    def test_surge_detected_at_threshold(self):
        # 512100 是 2.00x，surge_x=2.0 时应命中
        snap = _snap(surge_x=2.0)
        codes = [s["code"] for s in snap["surge"]]
        assert "512100" in codes

    def test_no_surge_when_below(self):
        # 默认 surge_x=3.0，2.00x 不算异常放量
        snap = _snap(surge_x=3.0)
        assert snap["surge"] == []

    def test_item_is_surge_flag(self):
        snap = _snap(surge_x=2.0)
        assert _item(snap, "512100")["is_surge"] is True
        assert _item(snap, "510300")["is_surge"] is False

    def test_title_alarms_on_surge(self):
        snap = _snap(surge_x=2.0)
        title = v.build_title(snap)
        assert "🚨" in title or "🔴" in title or "🟠" in title or "🟡" in title
        assert any(e in title for e in ("🚨","🔴","🟠","🟡"))

    def test_title_normal_without_surge(self):
        snap = _snap(surge_x=3.0)
        assert not any(e in v.build_title(snap) for e in ("🚨","🔴","🟠","🟡"))

    def test_card_highlights_surge(self):
        snap = _snap(surge_x=2.0)
        card = v.build_card(snap)
        assert any(e in card for e in ("🔴","🟠","🟡","极端放量","明显异动","温和放量"))
        assert "color='" in card or "<font color" in card   # 分档配色
        # 分档块在逐只明细之前（置顶）
        assert card.index("逐只") > 0

    def test_card_no_surge_block_when_normal(self):
        snap = _snap(surge_x=3.0)
        assert "🔴" not in v.build_card(snap)
        assert "极端放量" not in v.build_card(snap)

    def test_surge_sorted_by_mult_desc(self):
        # 两只都超阈：512100=2.0x、构造一只更快的
        rows = dict(_rows())
        rows["510300"] = _row(0.701 * 200)   # 折算 200 亿 / 基准 50 = 4.0x
        snap = _snap(rows=rows, surge_x=2.0)
        mults = [s["mult"] for s in snap["surge"]]
        assert mults == sorted(mults, reverse=True)


class TestSurgeConfig:
    @pytest.mark.asyncio
    async def test_default_surge_x(self, db_session):
        cfg = await v.get_config(db_session)
        assert cfg["surge_x"] == v.DEFAULT_SURGE_X

    @pytest.mark.asyncio
    async def test_save_surge_x(self, db_session):
        await v.save_config(db_session, {"surge_x": 2.5})
        cfg = await v.get_config(db_session)
        assert cfg["surge_x"] == 2.5

    @pytest.mark.asyncio
    async def test_surge_must_be_ge_high(self, db_session):
        with pytest.raises(ValueError, match="关注 ≤ 明显异动 ≤ 极端放量"):
            await v.save_config(db_session, {"surge_x": 6.0, "notable_x": 5.0})


class TestThreeTier:
    """三档量能分级（2026-12-13）

    用户目标：抓「国家队明显进场」+「数倍到十倍可能开启牛熊」。
    watch(≥3x) / notable(≥5x) / extreme(≥8x) 三档，各档颜色与文案不同。
    """

    def _snap_mults(self, mults, watch_x=3.0, notable_x=5.0, extreme_x=8.0):
        from datetime import datetime
        now = datetime(2026, 12, 11, 14, 0, 0)
        codes = [f"C{i}" for i in range(len(mults))]
        watch = [{"code": c, "name": c, "group": "沪深300"} for c in codes]
        rows = {c: {"amount": m * 10 * 0.775 * 1e8, "price": 1.0, "pct": 0,
                    "date": "2026-12-11", "when": now}
                for c, m in zip(codes, mults)}
        daily = {c: [(f"2026-11-{d:02d}", 10e8) for d in range(1, 21)] for c in codes}
        return v.build_snapshot(watch, rows, daily, now, 1.5, 0.6, "t", "t",
                                None, watch_x, notable_x, extreme_x), codes

    def test_extreme_tier(self):
        snap, codes = self._snap_mults([9.0])
        assert snap["tiers"][0]["tier"] == "extreme"
        assert snap["items"][0]["tier"] == "extreme"

    def test_notable_tier(self):
        snap, _ = self._snap_mults([6.0])
        assert snap["items"][0]["tier"] == "notable"

    def test_watch_tier(self):
        snap, _ = self._snap_mults([3.5])
        assert snap["items"][0]["tier"] == "watch"

    def test_below_watch_no_tier(self):
        snap, _ = self._snap_mults([2.0])
        assert snap["items"][0]["tier"] == ""
        assert snap["tiers"] == []

    def test_boundaries(self):
        # 8.0 恰好 extreme，5.0 恰好 notable，3.0 恰好 watch
        snap, _ = self._snap_mults([8.0, 5.0, 3.0])
        tiers = {i["name"]: i["tier"] for i in snap["items"]}
        assert tiers["C0"] == "extreme"
        assert tiers["C1"] == "notable"
        assert tiers["C2"] == "watch"

    def test_title_extreme_uses_red(self):
        snap, _ = self._snap_mults([9.0])
        title = v.build_title(snap)
        assert "🔴" in title and "极端放量" in title

    def test_title_notable(self):
        snap, _ = self._snap_mults([6.0])
        assert "🟠" in v.build_title(snap)

    def test_card_extreme_wording(self):
        snap, _ = self._snap_mults([9.0])
        card = v.build_card(snap)
        assert "极端放量" in card and "牛熊" not in card or "新一轮行情" in card
        assert "color='red'" in card

    def test_card_shows_only_hit_tiers(self):
        # 只有 extreme 命中，不该出现 watch/notable 的空档
        snap, _ = self._snap_mults([9.0])
        card = v.build_card(snap)
        assert "极端放量" in card
        assert "温和放量" not in card
        assert "明显异动" not in card

    @pytest.mark.asyncio
    async def test_config_defaults(self, db_session):
        cfg = await v.get_config(db_session)
        assert cfg["surge_x"] == 3.0 and cfg["notable_x"] == 5.0 and cfg["extreme_x"] == 8.0

    @pytest.mark.asyncio
    async def test_config_order_enforced(self, db_session):
        with pytest.raises(ValueError, match="关注 ≤ 明显异动 ≤ 极端放量"):
            await v.save_config(db_session, {"surge_x": 6.0, "notable_x": 5.0})
