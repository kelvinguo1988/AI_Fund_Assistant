"""龙虎榜机构与游资观察（M1）回归 — 解析 / 每日汇总 / 滚动 / 回填 / 文本

零网络：同花顺取数一律打桩（`hithink_source.get_dragon_tiger`），KV 走
db_session 的临时库。夹具形状取自 2026-12-19 的同花顺接口文档示例。
"""

import os
import sys
from datetime import date, datetime

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.data_sources import hithink_source as hs
from backend.services import dragon_tiger_service as svc


@pytest.fixture(autouse=True)
def _reset():
    svc._last_refresh_at = 0.0
    yield
    svc._last_refresh_at = 0.0


def _stock(ticker, name="股票", net=1e8, org=5e7, hot=2e7, range_days=1, **kw):
    raw = {"thscode": f"{ticker}.SZ", "ticker": ticker, "name": name,
           "change": 0.0999, "net_value": net, "net_rate": 0.05,
           "hot_rank": 12, "buy_value": 3e8, "sell_value": 2e8,
           "limit_reason": "日涨幅偏离值达7%", "range_days": range_days,
           "org_net_value": org, "org_net_rate": 0.02, "org_buy_num": 4,
           "org_sell_num": 1, "amount": 1e9, "hot_money_net_value": hot,
           "concept_list": [{"name": "锂电池"}]}
    raw.update(kw)
    return raw


def _all_board(*items, trade_date="2026-12-18", count=None, stock_count=None):
    return {"trade_date": trade_date,
            "count": len(items) if count is None else count,
            "stock_count": len(items) if stock_count is None else stock_count,
            "stock_items": list(items)}


def _hot_board(*groups, trade_date="2026-12-18"):
    return {"trade_date": trade_date,
            "hot_money_items": [
                {"name": name, "buying": buying,
                 "rows": [{"thscode": f"{t}.SZ", "ticker": t, "name": name,
                           "net_value": 1e8, "change": 0.1} for t in tickers]}
                for name, buying, tickers in groups]}


class TestParse:
    def test_null_stays_null(self):
        rec = svc.parse_stock_item({"thscode": "1.SZ", "ticker": "1", "name": "x",
                                    "net_value": None, "org_net_value": None})
        assert rec["net_value"] is None and rec["org_net_value"] is None
        assert rec["concepts"] == []

    def test_ratio_is_decimal(self):
        rec = svc.parse_stock_item(_stock("000001"))
        assert rec["change"] == pytest.approx(0.0999)

    def test_concept_list_accepts_strings(self):
        rec = svc.parse_stock_item(_stock("000001", concept_list=["芯片", {"name": "算力"}]))
        assert rec["concepts"] == ["芯片", "算力"]

    def test_count_mismatch_warns(self):
        out = svc.parse_dragon_tiger(_all_board(_stock("000001"), count=5), "all")
        assert len(out["records"]) == 1
        assert any("上游记录数 5" in w for w in out["warnings"])

    def test_stock_count_checks_dedup(self):
        out = svc.parse_dragon_tiger(
            _all_board(_stock("000001"), _stock("000001", range_days=3), stock_count=2), "all")
        assert any("上游股票数 2" in w for w in out["warnings"])

    def test_hot_money_sorted_by_buying(self):
        out = svc.parse_dragon_tiger(_hot_board(("小游资", 1e7, ["000001"]),
                                                ("大游资", 9e7, ["000002", "000003"])),
                                     "hot_money")
        assert [h["name"] for h in out["hot_money"]] == ["大游资", "小游资"]
        assert out["hot_money"][0]["stock_count"] == 2

    def test_empty_payload(self):
        out = svc.parse_dragon_tiger(None, "all")
        assert out["records"] == [] and out["warnings"] == []


class TestBuildDay:
    def test_only_range_one_counted(self):
        allb = svc.parse_dragon_tiger(_all_board(
            _stock("000001", net=1e8),
            _stock("000002", net=9e9, range_days=3)), "all")
        day = svc.build_day(allb, None, "2026-12-18")
        assert day["stock_n"] == 1 and day["net_total"] == pytest.approx(1e8)

    def test_stock_dedup_by_code(self):
        allb = svc.parse_dragon_tiger(_all_board(
            _stock("000001"), _stock("000001")), "all")
        assert svc.build_day(allb, None, "2026-12-18")["stock_n"] == 1

    def test_org_buy_sell_counts(self):
        allb = svc.parse_dragon_tiger(_all_board(
            _stock("000001", org=5e7), _stock("000002", org=-3e7),
            _stock("000003", org=None)), "all")
        day = svc.build_day(allb, None, "2026-12-18")
        assert (day["org_buy_n"], day["org_sell_n"]) == (1, 1)
        assert day["org_net_total"] == pytest.approx(2e7)
        assert day["org_three_plus_n"] == 1          # 机构买入 4 家席位

    def test_top_sorted_by_net(self):
        allb = svc.parse_dragon_tiger(_all_board(
            _stock("000001", net=1e7), _stock("000002", net=5e8),
            _stock("000003", net=3e8)), "all")
        day = svc.build_day(allb, None, "2026-12-18")
        assert [t["ticker"] for t in day["top"]] == ["000002", "000003", "000001"]

    def test_org_and_hot_money_perspectives_sorted_by_own_field(self):
        """三个视角各按自己的净额排序，且都带 thscode（前端下钻要用完整代码）"""
        allb = svc.parse_dragon_tiger(_all_board(
            _stock("000001", net=9e8, org=-1e8, hot=1e7),
            _stock("000002", net=1e7, org=5e8, hot=-2e7),
            _stock("000003", net=5e8, org=None, hot=8e7)), "all")
        day = svc.build_day(allb, None, "2026-12-18")
        assert [t["ticker"] for t in day["top"]] == ["000001", "000003", "000002"]
        assert [t["ticker"] for t in day["top_org"]] == ["000002", "000001"]
        assert [t["ticker"] for t in day["top_hot_money"]] == ["000003", "000001", "000002"]
        assert all(t["thscode"] == f"{t['ticker']}.SZ" for t in day["top"])

    def test_hot_money_board_optional(self):
        allb = svc.parse_dragon_tiger(_all_board(_stock("000001")), "all")
        day = svc.build_day(allb, None, "2026-12-18")
        assert day["hot_money_active_n"] == 0 and day["hot_money_top"] == []

    def test_hot_money_summary(self):
        allb = svc.parse_dragon_tiger(_all_board(_stock("000001")), "all")
        hot = svc.parse_dragon_tiger(_hot_board(("大游资", 9e7, ["000001", "000002"]),
                                                ("小游资", 1e7, ["000003"])),
                                     "hot_money")
        day = svc.build_day(allb, hot, "2026-12-18")
        assert day["hot_money_active_n"] == 2
        assert day["hot_money_net_total"] == pytest.approx(1e8)
        assert day["hot_money_top"][0]["name"] == "大游资"

    def test_warnings_carried(self):
        allb = svc.parse_dragon_tiger(_all_board(_stock("000001"), count=9), "all")
        day = svc.build_day(allb, None, "2026-12-18")
        assert day["warnings"]


class TestRolling:
    def _days(self, n, value=1e8):
        return {f"2026-12-{i + 1:02d}": {"status": "ok", "net_total": value,
                                         "org_net_total": value / 2}
                for i in range(n)}

    def test_needs_full_window(self):
        days = self._days(4)
        assert svc.rolling(days, "2026-12-04", 5, "net_total") is None

    def test_sum_over_window(self):
        days = self._days(25)
        assert svc.rolling(days, "2026-12-25", 5, "net_total") == pytest.approx(5e8)
        assert svc.rolling(days, "2026-12-25", 20, "net_total") == pytest.approx(2e9)

    def test_missing_value_breaks_window(self):
        days = self._days(5)
        days["2026-12-03"]["net_total"] = None
        assert svc.rolling(days, "2026-12-05", 5, "net_total") is None

    def test_non_ok_day_not_counted(self):
        days = self._days(5)
        days["2026-12-02"] = {"status": "missing"}
        assert svc.rolling(days, "2026-12-05", 5, "net_total") is None

    def test_with_rolling_adds_fields(self):
        days = self._days(25)
        row = svc.with_rolling(days, "2026-12-25")
        assert row["net_5d"] == pytest.approx(5e8)
        assert row["org_net_5d"] == pytest.approx(2.5e8)
        assert "net_5d" not in days["2026-12-25"]      # 原字典不被改

    def test_with_rolling_unknown_day(self):
        assert svc.with_rolling({}, "2026-12-25") == {}


class TestDays:
    def test_missing_days_skips_before_cutoff(self):
        now = datetime(2026, 12, 18, 10, 0)
        out = svc.missing_days({}, date(2026, 12, 18), now)
        assert date(2026, 12, 18) not in out
        assert len(out) >= 1

    def test_missing_days_includes_after_cutoff(self):
        now = datetime(2026, 12, 18, 19, 0)
        out = svc.missing_days({}, date(2026, 12, 18), now)
        assert date(2026, 12, 18) in out

    def test_missing_days_skips_ok(self):
        now = datetime(2026, 12, 18, 19, 0)
        out = svc.missing_days({"2026-12-18": {"status": "ok"}}, date(2026, 12, 18), now)
        assert date(2026, 12, 18) not in out

    def test_backfill_takes_older_days(self):
        existing = {"2026-12-18": {"status": "ok"}}
        out = svc.backfill_days(existing, date(2026, 12, 18))
        assert out and all(d < date(2026, 12, 18) for d in out)
        assert len(out) <= svc.DAILY_BACKFILL

    def test_backfill_empty_without_history(self):
        assert svc.backfill_days({}, date(2026, 12, 18)) == []

    def test_prune_keeps_latest(self):
        days = {f"2026-{m:02d}-01": {"status": "ok"} for m in range(1, 13)}
        kept = svc._prune(days)
        assert len(kept) == 12 and "2026-12-01" in kept


class _StubSource:
    """把同花顺取数换成脚本：按日期返回给定榜单，记录调用"""

    def __init__(self, monkeypatch, all_boards=None, hot_boards=None):
        self.calls = []
        self.all_boards = all_boards or {}
        self.hot_boards = hot_boards or {}

        async def _get(key, board_type="all", day=None):
            self.calls.append((board_type, day))
            src = self.all_boards if board_type == "all" else self.hot_boards
            val = src.get(day)
            if isinstance(val, Exception):
                raise val
            return val

        monkeypatch.setattr(hs, "get_dragon_tiger", _get)

        async def _key(db):
            return "k"
        monkeypatch.setattr(hs, "get_key", _key)
        monkeypatch.setattr(hs, "status", lambda key: (True, ""))


class TestRefresh:
    async def test_no_key_returns_skipped(self, db_session, monkeypatch):
        async def _no_key(db):
            return ""
        monkeypatch.setattr(hs, "get_key", _no_key)
        out = await svc.refresh(db_session, now=datetime(2026, 12, 18, 19, 0))
        assert out["hithink_available"] is False and out["skipped"]
        assert out["updated"] == []

    async def test_first_run_backfills_and_stores(self, db_session, monkeypatch):
        stub = _StubSource(monkeypatch)
        # 所有日期都返回同一天的数据（内容不重要，只要非 None）
        for d in svc.recent_trade_days(date(2026, 12, 18), svc.FIRST_BACKFILL):
            stub.all_boards[d] = _all_board(_stock("000001"), trade_date=d.isoformat())
            stub.hot_boards[d] = _hot_board(("大游资", 9e7, ["000001"]),
                                            trade_date=d.isoformat())
        out = await svc.refresh(db_session, now=datetime(2026, 12, 18, 19, 0))
        assert len(out["updated"]) == svc.FIRST_BACKFILL
        assert all(c[0] in ("all", "hot_money") for c in stub.calls)
        # 每个交易日 2 个请求
        assert len(stub.calls) == svc.FIRST_BACKFILL * 2
        series = await svc.get_series(db_session, 5)
        assert len(series["series"]) == 5
        assert series["latest"]["trade_date"] == out["updated"][-1]

    async def test_first_run_before_cutoff_skips_today(self, db_session, monkeypatch):
        """首轮回填同样不能在 18:00 前请求当天：那时榜单还没生成，白跑一趟"""
        stub = _StubSource(monkeypatch)
        today = date(2026, 12, 18)
        for d in svc.recent_trade_days(today, svc.FIRST_BACKFILL):
            stub.all_boards[d] = _all_board(_stock("000001"), trade_date=d.isoformat())
            stub.hot_boards[d] = None
        out = await svc.refresh(db_session, now=datetime(2026, 12, 18, 14, 30))
        assert today.isoformat() not in out["updated"]
        assert all(c[1] != today for c in stub.calls)
        assert len(out["updated"]) == svc.FIRST_BACKFILL - 1

    async def test_second_run_is_idempotent(self, db_session, monkeypatch):
        stub = _StubSource(monkeypatch)
        for d in svc.recent_trade_days(date(2026, 12, 18), svc.FIRST_BACKFILL):
            stub.all_boards[d] = _all_board(_stock("000001"), trade_date=d.isoformat())
            stub.hot_boards[d] = None
        await svc.refresh(db_session, now=datetime(2026, 12, 18, 19, 0))
        before = len(stub.calls)
        out = await svc.refresh(db_session, now=datetime(2026, 12, 18, 19, 30))
        # 已取到的日期不再请求；只可能补更早的日子
        assert out["updated"] == []
        new_calls = stub.calls[before:]
        assert all(c[1].isoformat() not in {
            d.isoformat() for d in svc.recent_trade_days(date(2026, 12, 18),
                                                         svc.SCAN_WINDOW)} for c in new_calls)

    async def test_failed_day_marked_missing_not_zero(self, db_session, monkeypatch):
        stub = _StubSource(monkeypatch)
        today = date(2026, 12, 18)
        stub.all_boards[today] = None
        for d in svc.recent_trade_days(today, svc.FIRST_BACKFILL)[:-1]:
            stub.all_boards[d] = _all_board(_stock("000001"), trade_date=d.isoformat())
            stub.hot_boards[d] = None
        out = await svc.refresh(db_session, now=datetime(2026, 12, 18, 19, 0))
        assert {"date": today.isoformat(), "reason": "全部榜未取到"} in out["failed"]
        series = await svc.get_series(db_session, 30)
        assert today.isoformat() in series["missing_dates"]
        assert series["latest"]["trade_date"] == out["updated"][-1]

    async def test_auth_error_stops_remaining_days(self, db_session, monkeypatch):
        stub = _StubSource(monkeypatch)
        days = svc.recent_trade_days(date(2026, 12, 18), svc.FIRST_BACKFILL)
        stub.all_boards[days[-1]] = hs.HithinkAuthError("key 无效")
        for d in days[:-1]:
            stub.all_boards[d] = _all_board(_stock("000001"), trade_date=d.isoformat())
            stub.hot_boards[d] = None
        out = await svc.refresh(db_session, now=datetime(2026, 12, 18, 19, 0))
        # 最后一天鉴权失败后不再请求更早的日子
        assert len(out["failed"]) == 1
        assert out["failed"][0]["date"] == days[-1].isoformat()

    async def test_hot_money_failure_keeps_day(self, db_session, monkeypatch):
        stub = _StubSource(monkeypatch)
        today = date(2026, 12, 18)
        stub.all_boards[today] = _all_board(_stock("000001"), trade_date=today.isoformat())
        stub.hot_boards[today] = None
        out = await svc.refresh(db_session, now=datetime(2026, 12, 18, 19, 0))
        assert today.isoformat() in out["updated"]
        row = (await svc.get_series(db_session, 1))["latest"]
        assert row["hot_money_active_n"] == 0 and row["stock_n"] == 1

    async def test_force_cooldown(self, db_session, monkeypatch):
        _StubSource(monkeypatch)
        await svc.refresh(db_session, now=datetime(2026, 12, 18, 19, 0), force=True)
        with pytest.raises(svc.CooldownError):
            await svc.refresh(db_session, now=datetime(2026, 12, 18, 19, 0), force=True)
        assert svc.refresh_cooldown_left() > 0


class TestReads:
    async def test_get_series_empty(self, db_session):
        out = await svc.get_series(db_session)
        assert out["latest"] is None and out["series"] == []
        assert out["disclaimer"] == svc.DISCLAIMER

    async def test_stock_detail_requires_code(self, db_session):
        with pytest.raises(ValueError):
            await svc.get_stock_detail(db_session, "  ", None)

    async def test_stock_detail_without_key(self, db_session, monkeypatch):
        async def _no_key(db):
            return ""
        monkeypatch.setattr(hs, "get_key", _no_key)
        out = await svc.get_stock_detail(db_session, "002407.SZ", date(2026, 12, 18))
        assert out["item"] == [] and out["unavailable"]

    async def test_stock_detail_cached_after_first_fetch(self, db_session, monkeypatch):
        calls = []

        async def _inst(key, thscode, day=None):
            calls.append((thscode, day))
            return {"thscode": thscode, "trade_date": "2026-12-18",
                    "item": [{"range_days": 1, "org_buy_value": 1e8,
                              "org_sell_value": 2e7, "org_net_value": 8e7,
                              "org_buy_num": 3, "org_sell_num": 1,
                              "buy_departments": [{"department_id": "d1",
                                                   "name": "机构专用"}]}]}

        async def _key(db):
            return "k"
        monkeypatch.setattr(hs, "get_key", _key)
        monkeypatch.setattr(hs, "status", lambda key: (True, ""))
        monkeypatch.setattr(hs, "get_stock_institution", _inst)

        first = await svc.get_stock_detail(db_session, "002407.SZ", date(2026, 12, 18))
        second = await svc.get_stock_detail(db_session, "002407.SZ", date(2026, 12, 18))
        assert len(calls) == 1
        assert first["item"][0]["org_net_value"] == pytest.approx(8e7)
        assert second == first


class TestText:
    def _row(self, **kw):
        base = {"trade_date": "2026-12-18", "status": "ok", "stock_n": 83,
                "org_net_total": -6.4e8, "org_buy_n": 21, "org_sell_n": 27,
                "hot_money_active_n": 12,
                "hot_money_top": [{"name": "大游资A", "buying": 3.2e8, "stock_count": 4},
                                  {"name": "大游资B", "buying": 1.1e8, "stock_count": 2}]}
        base.update(kw)
        return base

    def test_line_format(self):
        line = svc.sentiment_line(self._row())
        assert line.startswith("龙虎榜（12-18）：上榜 83 只")
        assert "机构净卖出 6.4 亿（21 只净买、27 只净卖）" in line
        assert "活跃游资 12 个" in line
        assert "游资净买前五 大游资A 3.2 亿、大游资B 1.1 亿" in line
        assert line.endswith("。")

    def test_line_net_buy(self):
        assert "机构净买入 1.0 亿" in svc.sentiment_line(
            self._row(org_net_total=1e8, hot_money_top=[]))

    def test_line_empty_without_data(self):
        assert svc.sentiment_line(None) == ""
        assert svc.sentiment_line({"status": "missing"}) == ""

    def test_fmt_yi(self):
        assert svc.fmt_yi(None) == "—"
        assert svc.fmt_yi(6.4e8) == "6.4 亿"
        assert svc.fmt_yi(1.2e12) == "1.20 万亿"

    def test_card(self):
        card = svc.build_card({"latest": self._row()})
        assert card.startswith("龙虎榜（12-18）") and svc.DISCLAIMER in card
        empty = svc.build_card({"latest": None, "missing_dates": ["2026-12-17"]})
        assert "暂无数据" in empty and "最近缺 1 个交易日" in empty
