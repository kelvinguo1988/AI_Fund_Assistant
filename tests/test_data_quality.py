"""声明式数据质量检查（M6）回归 — 值级检查与面板 SQL 检查（零网络）

面板检查需要 DuckDB 库文件，夹具把目录指到 tmp_path；其余检查是纯函数。
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.config import settings
from backend.services import data_quality as dq


class TestEtfVolume:
    def _history(self, days):
        return {"names": {}, "days": days}

    def test_clean_history_passes(self):
        days = {f"2026-12-{i:02d}": {"510300": {"full": 4e9 + i * 1e7, "a14": 3.2e9}}
                for i in range(10, 20)}
        out = {r["check"]: r for r in dq.check_etf_volume(self._history(days))}
        assert all(r["ok"] for r in out.values())

    def test_negative_full_is_error(self):
        out = {r["check"]: r for r in dq.check_etf_volume(
            self._history({"2026-12-18": {"510300": {"full": -1, "a14": None}}}))}
        assert out["etf_volume.full_positive"]["ok"] is False
        assert out["etf_volume.full_positive"]["severity"] == "error"

    def test_a14_greater_than_full_is_error(self):
        out = {r["check"]: r for r in dq.check_etf_volume(
            self._history({"2026-12-18": {"510300": {"full": 1e9, "a14": 1.2e9}}}))}
        assert out["etf_volume.a14_le_full"]["ok"] is False

    def test_outlier_uses_own_median(self):
        days = {f"2026-12-{i:02d}": {"510300": {"full": 1e9}} for i in range(10, 20)}
        days["2026-12-20"] = {"510300": {"full": 1e9 * 100}}
        out = {r["check"]: r for r in dq.check_etf_volume(self._history(days))}
        assert out["etf_volume.outlier"]["ok"] is False
        assert out["etf_volume.outlier"]["severity"] == "warn"

    def test_outlier_needs_five_peers(self):
        out = {r["check"]: r for r in dq.check_etf_volume(
            self._history({"2026-12-18": {"510300": {"full": 1e9}},
                           "2026-12-19": {"510300": {"full": 1e12}}}))}
        assert out["etf_volume.outlier"]["ok"] is True

    def test_day_shape_is_info_only(self):
        out = {r["check"]: r for r in dq.check_etf_volume(
            self._history({"2026-12-18": {"510300": {"full": 1e9, "a14": 1e8}}}))}
        assert out["etf_volume.day_shape"]["ok"] is False
        assert out["etf_volume.day_shape"]["severity"] == "info"

    def test_empty_history(self):
        out = dq.check_etf_volume({"days": {}})
        assert len(out) == 4 and all(r["ok"] for r in out)


class TestLhb:
    def test_clean_day(self):
        days = {"2026-12-18": {"status": "ok", "warnings": [],
                               "top": [{"ticker": "000001", "net_value": 1e8,
                                        "sell_value": 2e8, "org_net_value": 5e7}]}}
        assert all(r["ok"] for r in dq.check_lhb(days))

    def test_parse_warnings_surface(self):
        days = {"2026-12-18": {"status": "ok", "warnings": ["上游记录数 9 ≠ 解析 3"]}}
        out = {r["check"]: r for r in dq.check_lhb(days)}
        assert out["lhb.count_matches"]["ok"] is False

    def test_missing_day_ignored(self):
        out = dq.check_lhb({"2026-12-18": {"status": "missing", "warnings": ["x"]}})
        assert all(r["ok"] for r in out)


class TestBreadth:
    def test_in_range(self):
        rows = [{"trade_date": "2026-12-18", "up_1d_pct": 55.0, "above_ma20_pct": 60.0,
                 "stock_n": 5000, "n_turnover_ge_1y": 1400}]
        assert dq.check_breadth(rows)[0]["ok"] is True

    def test_out_of_range(self):
        rows = [{"trade_date": "2026-12-18", "up_1d_pct": 155.0}]
        out = dq.check_breadth(rows)[0]
        assert out["ok"] is False and "up_1d_pct=155.0" in out["detail"]

    def test_count_exceeds_universe(self):
        rows = [{"trade_date": "2026-12-18", "stock_n": 10, "n_turnover_ge_1y": 20}]
        assert dq.check_breadth(rows)[0]["ok"] is False


class TestNav:
    def test_increasing_series(self):
        rows = [{"x": "2026-12-01", "y": 1.0}, {"x": "2026-12-02", "y": 1.1}]
        assert dq.check_nav(rows)[0]["ok"] is True

    def test_duplicate_date_and_zero_nav(self):
        rows = [{"x": "2026-12-01", "y": 1.0}, {"x": "2026-12-01", "y": 0}]
        out = dq.check_nav(rows)[0]
        assert out["ok"] is False and "净值=0" in out["detail"]

    def test_tuples_accepted(self):
        assert dq.check_nav([("2026-12-01", 1.0), ("2026-12-02", 1.2)])[0]["ok"] is True


class TestRunChecks:
    def test_only_given_sections(self):
        out = dq.run_checks(history={"days": {}}, lhb_daily={}, breadth=[])
        assert {r["check"].split(".")[0] for r in out} == {"etf_volume", "lhb", "breadth"}

    def test_summarize(self):
        results = [{"check": "a", "severity": "error", "ok": False, "detail": "x"},
                   {"check": "b", "severity": "warn", "ok": False, "detail": ""},
                   {"check": "c", "severity": "error", "ok": True, "detail": ""}]
        s = dq.summarize(results)
        assert (s["error"], s["warn"], s["info"]) == (1, 1, 0)
        assert s["failed"] == ["a: x", "b: "]

    def test_declarations_have_unique_names(self):
        names = [c.name for c in dq.CHECKS]
        assert len(names) == len(set(names))
        assert {c.severity for c in dq.CHECKS} <= {"error", "warn", "info"}


class TestPanelChecks:
    @pytest.fixture(autouse=True)
    def _panel(self, tmp_path, monkeypatch):
        from backend.services import market_panel

        monkeypatch.setattr(settings, "DATABASE_DIR", str(tmp_path))
        market_panel.close()
        yield
        market_panel.close()

    def test_fresh_panel_is_not_an_error(self):
        """首次部署还没导入：一条 info，不进 error 计数（部署后实测过这个误报）"""
        results = {r["check"]: r for r in dq.run_panel_checks()}
        assert results["panel.empty"]["severity"] == "info"
        assert results["panel.empty"]["ok"] is True
        assert dq.summarize(list(results.values()))["error"] == 0

    def test_imported_but_empty_is_an_error(self):
        """有导入记录却查不到日 K —— 这才是真问题"""
        from backend.services import market_panel as mp

        mp.set_meta("last_full_import", "2026-12-19 20:00:00")
        results = {r["check"]: r for r in dq.run_panel_checks()}
        assert results["panel.not_empty"]["ok"] is False
        assert results["panel.not_empty"]["severity"] == "error"

    def test_other_checks_pass_on_empty_tables(self):
        from backend.services import market_panel as mp

        mp.connect().execute("INSERT INTO raw_kline_daily VALUES (?,?,?,?,?,?,?,?)",
                             ["600000.SH", "2026-12-18", 10, 11, 9, 10.5, 1e6, 1e8])
        results = {r["check"]: r for r in dq.run_panel_checks()}
        # 除「有数据」以外的检查在空表上应通过（不被「没数据」带成失败）
        assert results["panel.pk_unique"]["ok"] is True
        assert results["panel.breadth_sane"]["ok"] is True

    def test_clean_data_all_pass(self):
        from backend.services import market_panel as mp

        mp.connect().execute("INSERT INTO raw_kline_daily VALUES (?,?,?,?,?,?,?,?)",
                             ["600000.SH", "2026-12-18", 10, 11, 9, 10.5, 1e6, 1e8])
        mp.execute("INSERT INTO breadth_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   ["2026-12-18", 0.55, 0.6, 0.6, 0.45, 40, 10, 300, 0.38, 1400, 200, 1e11, 5000])
        assert [r for r in dq.run_panel_checks() if not r["ok"]] == []

    def test_bad_ohlc_detected(self):
        from backend.services import market_panel as mp

        mp.connect().execute("INSERT INTO raw_kline_daily VALUES (?,?,?,?,?,?,?,?)",
                             ["600000.SH", "2026-12-18", 10, 8, 9, 10.5, 1e6, 1e8])
        results = {r["check"]: r for r in dq.run_panel_checks()}
        assert results["panel.ohlc_sane"]["ok"] is False

    def test_duplicate_pk_detected(self):
        """DuckDB 标量子查询不加别名会被当关联子查询（回归：检查永远失败）"""
        from backend.services import market_panel as mp

        con = mp.connect()
        # 日 K 非空才会跑完整检查（空面板只返回一条 info）
        con.execute("INSERT INTO raw_kline_daily VALUES (?,?,?,?,?,?,?,?)",
                    ["600000.SH", "2026-12-18", 10, 11, 9, 10.5, 1e6, 1e8])
        con.execute("INSERT INTO raw_adjustment_events VALUES (?,?,?,?,?,?)",
                    ["600000.SH", "2026-12-18", 0.1, 0, 0, 0])
        con.execute("INSERT INTO raw_adjustment_events VALUES (?,?,?,?,?,?)",
                    ["600000.SH", "2026-12-18", 0.1, 0, 0, 0])
        results = {r["check"]: r for r in dq.run_panel_checks()}
        assert results["panel.adjust_events_unique"]["ok"] is False
        assert results["panel.pk_unique"]["ok"] is True
