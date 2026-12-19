"""全市场趋势研究（M2）回归 — 复权因子 / 宽度计算 / 新鲜度闸门 / 周报三行 / 导入编排

零网络：下载与同花顺调用一律打桩；DuckDB 库落在 tmp_path，合成行情直接写表。
"""

import os
import sys
from datetime import date, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.config import settings
from backend.services import data_quality
from backend.services import market_breadth_service as svc
from backend.services import market_panel as mp

pytest.importorskip("duckdb")


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_DIR", str(tmp_path))
    mp.close()
    svc._last_refresh_at = 0.0
    yield tmp_path
    mp.close()
    svc._last_refresh_at = 0.0


def _trading_days(n: int, start: date = date(2026, 1, 5)) -> list[date]:
    """n 个工作日（本地测试不需要真交易日历，只要求日期连续）"""
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _fill(days, symbols=10, price=10.0, step=0.01):
    mp.connect()
    rows = []
    for i in range(symbols):
        p = price
        for d in days:
            p *= 1 + step * ((i % 3) - 1)          # 三个方向的稳定趋势
            rows.append((f"{600000 + i}.SH", d, p, p, p, p, 1e6, 1e8 + i * 1e6))
    mp.connect().executemany(
        "INSERT INTO raw_kline_daily VALUES (?,?,?,?,?,?,?,?)", rows)
    mp.connect().executemany(
        "INSERT INTO dim_symbol VALUES (?,?,?,?,?)",
        [(f"{600000 + i}.SH", f"{600000 + i}", f"S{i}", "SH", days[0])
         for i in range(symbols)])


class TestAdjustFactors:
    def test_split_halves_historical_prices(self, panel):
        days = _trading_days(30)
        _fill(days, symbols=1)
        # 第 20 天 10 送 10：比例 = 2
        mp.execute("INSERT INTO raw_adjustment_events VALUES (?,?,?,?,?,?)",
                   ["600000.SH", days[20], 0.0, 1.0, 0.0, 0.0])
        assert svc.recompute_factors() == 30
        last = mp.scalar(
            "SELECT forward_factor FROM calc_adjust_factor_daily "
            "WHERE thscode='600000.SH' ORDER BY trade_date DESC LIMIT 1")
        before = mp.scalar(
            "SELECT forward_factor FROM calc_adjust_factor_daily "
            "WHERE thscode='600000.SH' ORDER BY trade_date ASC LIMIT 1")
        assert last == pytest.approx(1.0)
        assert before == pytest.approx(0.5)        # 除权前价格减半 → 前复权因子 0.5

    def test_no_events_means_factor_one_everywhere(self, panel):
        days = _trading_days(10)
        _fill(days, symbols=2)
        svc.recompute_factors()
        vals = {r[0] for r in mp.query(
            "SELECT forward_factor FROM calc_adjust_factor_daily")}
        assert vals == {1.0}

    def test_zero_denominator_event_is_skipped(self, panel):
        days = _trading_days(10)
        _fill(days, symbols=1)
        # 配股价与分红让分母 <= 0：不该产生 NaN/负数因子
        mp.execute("INSERT INTO raw_adjustment_events VALUES (?,?,?,?,?,?)",
                   ["600000.SH", days[5], 999.0, 0.0, 0.0, 0.0])
        svc.recompute_factors()
        assert mp.scalar(
            "SELECT COUNT(*) FROM calc_adjust_factor_daily "
            "WHERE forward_factor IS NULL OR forward_factor <= 0") == 0


class TestBreadth:
    def test_basic_percentages(self, panel):
        days = _trading_days(30)
        _fill(days, symbols=9, step=0.01)
        svc.recompute_factors()
        assert svc.compute_breadth(window_days=5) == 5
        rows = svc.read_breadth(5)
        assert len(rows) == 5
        last = rows[-1]
        for key in ("up_1d_pct", "above_ma20_pct", "above_ma60_pct", "liq_top10_share"):
            assert last[key] is None or 0 <= last[key] <= 100
        assert last["stock_n"] == 9
        # 30 天数据不足 60 日线：60 日占比为空（不拿 0 顶替）
        assert last["above_ma60_pct"] is None

    def test_short_history_does_not_dilute_ratio(self, panel):
        """窗口开头历史不足 20 天的股票不进分母（否则占比被 0 拉低）"""
        days = _trading_days(25)
        _fill(days, symbols=6, step=0.0)           # 价格恒定
        mp.connect().execute("DELETE FROM raw_kline_daily")
        rows = []
        for i in range(6):
            for j, d in enumerate(days):
                p = 10.0 + j * 0.1                 # 全部逐日上涨
                rows.append((f"{600000 + i}.SH", d, p, p, p, p, 1e6, 1e8))
        mp.connect().executemany(
            "INSERT INTO raw_kline_daily VALUES (?,?,?,?,?,?,?,?)", rows)
        svc.recompute_factors()
        svc.compute_breadth(window_days=25)
        rows = svc.read_breadth(25)
        # 第 1 天没有前收，占比为 None；第 2 天起全部上涨 → 100%
        assert rows[0]["up_1d_pct"] is None
        assert rows[1]["up_1d_pct"] == 100.0

    def test_bj_excluded_by_default(self, panel):
        days = _trading_days(10)
        _fill(days, symbols=4)
        mp.execute("INSERT INTO dim_symbol VALUES (?,?,?,?,?)",
                   ["830001.BJ", "830001", "BJ股", "BJ", days[0]])
        for d in days:
            mp.execute("INSERT INTO raw_kline_daily VALUES (?,?,?,?,?,?,?,?)",
                       ["830001.BJ", d, 1, 1, 1, 1, 1, 1])
        svc.recompute_factors()
        svc.compute_breadth(window_days=3)
        assert svc.read_breadth(1)[0]["stock_n"] == 4
        svc.compute_breadth(window_days=3, include_bj=True)
        assert svc.read_breadth(1)[0]["stock_n"] == 5

    def test_empty_panel(self, panel):
        assert svc.compute_breadth() == 0
        assert svc.read_breadth(5) == []
        assert svc.read_indexes(5) == []


class TestGate:
    CAL = [date(2026, 12, d) for d in range(1, 19)]

    def test_ok(self):
        assert svc.gate_incremental("2026-12-18", self.CAL) == (True, "")

    def test_too_old_requires_full_import(self):
        ok, reason = svc.gate_incremental("2026-12-01", self.CAL)
        assert ok is False and "全量" in reason and "落后 17 个交易日" in reason

    def test_missing_calendar_is_not_guessed(self):
        ok, reason = svc.gate_incremental("2026-12-18", [])
        assert ok is False and "不猜" in reason

    def test_no_local_data(self):
        ok, reason = svc.gate_incremental(None, self.CAL)
        assert ok is False

    def test_local_date_not_in_calendar(self):
        assert svc.trading_day_lag("2026-12-13", self.CAL) == 5


class TestWeeklyLines:
    def _rows(self, n, up=50.0, ma20=60.0):
        return [{"trade_date": f"2026-12-{i + 1:02d}", "up_1d_pct": up,
                 "above_ma20_pct": ma20, "above_ma60_pct": 45.0,
                 "strong_trend_n": 300, "new_high_20": 40, "new_low_20": 10,
                 "liq_top10_share": 38.0, "n_turnover_ge_10y": 200,
                 "n_turnover_ge_1y": 1400} for i in range(n)]

    def test_three_lines(self):
        lines = svc.weekly_lines([], self._rows(21))
        assert len(lines) == 3
        assert lines[0].startswith("市场宽度（12-21）：上涨占比 50.0%")
        assert "20 日变化 +0.00pp" in lines[0]
        assert lines[1].startswith("趋势结构：强势股 300 只")
        assert lines[2].startswith("流动性分层：")

    def test_no_history_no_change(self):
        lines = svc.weekly_lines([], self._rows(1))
        assert "20 日变化" not in lines[0]

    def test_empty_gives_nothing(self):
        assert svc.weekly_lines([], []) == []


class TestDivergence:
    def test_index_up_breadth_down(self):
        breadth = [{"trade_date": "d", "up_1d_pct": 70.0}] + \
                  [{"trade_date": "d", "up_1d_pct": 70.0} for _ in range(4)] + \
                  [{"trade_date": "d", "up_1d_pct": 50.0}]
        idx = [{"name": "沪深300", "pct_1d": 0.8}]
        out = svc.divergence(idx, breadth)
        assert out and "指数在涨" in out["note"]

    def test_aligned_gives_empty_note(self):
        breadth = [{"trade_date": "d", "up_1d_pct": 40.0}] + \
                  [{"trade_date": "d", "up_1d_pct": 40.0} for _ in range(4)] + \
                  [{"trade_date": "d", "up_1d_pct": 50.0}]
        out = svc.divergence([{"name": "沪深300", "pct_1d": 0.8}], breadth)
        assert out and out["note"] == ""

    def test_too_short_is_none(self):
        assert svc.divergence([{"name": "沪深300", "pct_1d": 1.0}], []) is None


class TestImportOrchestration:
    async def test_full_import_without_key_is_refused(self, panel, db_session, monkeypatch):
        from backend.data_sources import hithink_source as hs

        async def _no_key(db):
            return ""
        monkeypatch.setattr(hs, "get_key", _no_key)
        out = await svc.full_import(db_session)
        assert out["ok"] is False and "Key" in out["reason"]

    async def test_full_import_pipeline(self, panel, db_session, monkeypatch):
        """下载 / 代码表 / 指数全部打桩，验证调用顺序与落库"""
        from backend.data_sources import hithink_source as hs

        days = _trading_days(10)
        calls = []

        async def _key(db):
            return "k"
        monkeypatch.setattr(hs, "get_key", _key)
        monkeypatch.setattr(hs, "status", lambda key: (True, ""))

        async def _tickers(key, asset_type):
            calls.append(("tickers", asset_type))
            return [{"thscode": "600000.SH", "ticker": "600000", "name": "浦发银行",
                     "exchange": "SH", "list_date": "1999-11-10"}]
        monkeypatch.setattr(hs, "get_ticker_list", _tickers)

        async def _index_daily(key, codes, start, end):
            calls.append(("indexes", len(codes)))
            return {"000300.SH": [{"date": "2026-01-05", "close": 4000.0}]}
        monkeypatch.setattr(hs, "get_index_daily", _index_daily)

        async def _download(kind, key):
            calls.append(("download", kind))
            return panel / f"{kind}.parquet"
        monkeypatch.setattr(svc, "download_dump", _download)
        monkeypatch.setattr(svc, "import_daily_k", lambda p, mode="upsert": 10)
        monkeypatch.setattr(svc, "import_adjustment_factors", lambda p: 1)

        out = await svc.full_import(db_session)
        assert out["ok"] is True and out["rows"] == 10
        assert [c[0] for c in calls] == ["tickers", "download", "download", "indexes"]
        assert mp.get_meta("last_full_import")
        assert mp.last_batch()["kind"] == "full"
        assert mp.scalar("SELECT COUNT(*) FROM dim_symbol") == 1

    async def test_incremental_refused_when_calendar_missing(self, panel, db_session, monkeypatch):
        from backend.data_sources import hithink_source as hs

        async def _key(db):
            return "k"
        monkeypatch.setattr(hs, "get_key", _key)
        monkeypatch.setattr(hs, "status", lambda key: (True, ""))

        async def _no_cal(key):
            return []
        monkeypatch.setattr(hs, "get_trading_days", _no_cal)
        out = await svc.incremental_import(db_session)
        assert out["ok"] is False and "交易日历" in out["reason"]

    async def test_refresh_without_local_data_needs_full(self, panel, db_session):
        out = await svc.refresh(db_session)
        assert out["ok"] is False and out["needs_full"] is True

    async def test_refresh_cooldown(self, panel, db_session, monkeypatch):
        svc._last_refresh_at = __import__("time").time()
        with pytest.raises(svc.CooldownError):
            await svc.refresh(db_session, force=True)
        assert svc.refresh_cooldown_left() > 0

    async def test_download_requires_url(self, panel, monkeypatch):
        from backend.data_sources import hithink_source as hs

        async def _no_url(key, kind):
            return None
        monkeypatch.setattr(hs, "sign_dump", _no_url)
        with pytest.raises(svc.ImportError_) as e:
            await svc.download_dump("daily-k", "k")
        assert "下载权限" in str(e.value)


class TestStatus:
    def test_status_on_empty_panel(self, panel):
        st = svc.status()
        assert st["data_date"] is None and st["importing"] is False
        assert st["duckdb_available"] is True

    def test_status_reports_lag(self, panel, monkeypatch):
        days = _trading_days(3, start=date(2026, 12, 15))
        _fill(days, symbols=1)
        st = svc.status()
        assert st["data_date"] == days[-1].isoformat()
        assert st["lag_days"] is None or st["lag_days"] >= 0


class TestPanelChecks:
    def test_checks_pass_on_clean_data(self, panel):
        days = _trading_days(10)
        _fill(days, symbols=3)
        svc.recompute_factors()
        svc.compute_breadth(window_days=10)
        assert [c for c in data_quality.run_panel_checks() if not c["ok"]] == []

    def test_checks_catch_duplicate_pk(self, panel):
        """DuckDB 的标量子查询要加别名，否则检查会永远失败（回归）"""
        days = _trading_days(3)
        _fill(days, symbols=2)
        results = {c["check"]: c for c in data_quality.run_panel_checks()}
        assert results["panel.pk_unique"]["ok"] is True
        assert results["panel.not_empty"]["ok"] is True

    def test_fresh_panel_reports_info_not_error(self, panel):
        """首次部署还没导入：info 而不是 error（否则仪表盘常驻红字）"""
        results = {c["check"]: c for c in data_quality.run_panel_checks()}
        assert results["panel.empty"]["severity"] == "info"
        assert [c for c in results.values() if c["severity"] == "error" and not c["ok"]] == []
