"""全市场面板（DuckDB）回归 — 建表、连接设置、导入记录、单写保护（零网络）

库文件固定落在 `settings.DATABASE_DIR/market_panel.duckdb`；夹具把目录指到
tmp_path 并在用例前后关闭进程内连接，避免测试之间共享状态、也避免碰开发库。
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.config import settings
from backend.services import market_panel as mp

pytest.importorskip("duckdb")


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_DIR", str(tmp_path))
    mp.close()
    yield mp
    mp.close()


class TestConnect:
    def test_creates_tables_and_view(self, panel):
        con = panel.connect()
        tables = {r[0] for r in con.execute(
            "SELECT table_name FROM information_schema.tables").fetchall()}
        assert {"raw_kline_daily", "raw_adjustment_events", "dim_symbol",
                "index_daily", "calc_adjust_factor_daily", "breadth_daily",
                "_meta", "_import_batches", "v_daily_qfq"} <= tables

    def test_single_connection_and_limits(self, panel):
        con = panel.connect()
        assert panel.connect() is con
        # 单线程、内存上限：NAS 上还有 7 个容器在跑，这两项是硬约束
        assert con.execute("SELECT current_setting('threads')").fetchone()[0] == 1
        # DuckDB 回读的是字节数换算后的 "488.2 MiB"，不是原串
        assert con.execute("SELECT current_setting('memory_limit')").fetchone()[0] == "488.2 MiB"

    def test_file_is_inside_database_dir(self, panel, tmp_path):
        panel.connect()
        assert (tmp_path / "market_panel.duckdb").exists()
        assert panel.tmp_dir().parent == tmp_path

    def test_reconnect_after_close(self, panel):
        first = panel.connect()
        panel.close()
        assert panel.connect() is not first


class TestSingleWriter:
    def test_second_writer_is_busy(self, panel):
        with panel._mark_running():
            assert panel.is_running() is True
            with pytest.raises(panel.PanelBusy):
                with panel._mark_running():
                    pass
        assert panel.is_running() is False

    def test_flag_resets_on_exception(self, panel):
        with pytest.raises(RuntimeError):
            with panel._mark_running():
                raise RuntimeError("boom")
        assert panel.is_running() is False


class TestBatchesAndMeta:
    def test_record_and_read_last_batch(self, panel):
        panel.record_batch("full", "hithink-dump", "2026-12-19 08:00:00",
                           "2026-12-19 08:10:00", 9450000, "symbols=5900")
        panel.record_batch("incremental", "hithink-dump", "2026-12-19 18:00:00",
                           "2026-12-19 18:00:30", 54000, "breadth=120")
        last = panel.last_batch()
        assert last["kind"] == "incremental" and last["rows"] == 54000
        assert last["started_at"].startswith("2026-12-19 18:00")

    def test_last_batch_empty(self, panel):
        assert panel.last_batch() is None

    def test_meta_upsert(self, panel):
        panel.set_meta("last_full_import", "2026-12-19 08:10:00")
        panel.set_meta("last_full_import", "2026-12-20 08:10:00")
        assert panel.get_meta("last_full_import") == "2026-12-20 08:10:00"
        assert panel.get_meta("missing") is None


class TestQueries:
    def test_latest_trade_date_empty_and_filled(self, panel):
        assert panel.latest_trade_date() is None
        panel.execute("INSERT INTO raw_kline_daily VALUES (?,?,?,?,?,?,?,?)",
                      ["600000.SH", "2026-12-18", 1, 1, 1, 1, 1, 1])
        assert panel.latest_trade_date() == "2026-12-18"

    def test_scalar_and_query(self, panel):
        assert panel.scalar("SELECT 1") == 1
        assert panel.query("SELECT ? AS x", [7]) == [(7,)]

    def test_qfq_view(self, panel):
        panel.execute("INSERT INTO raw_kline_daily VALUES (?,?,?,?,?,?,?,?)",
                      ["600000.SH", "2026-12-18", 10, 10, 10, 10, 1, 1])
        panel.execute("INSERT INTO calc_adjust_factor_daily VALUES (?,?,?)",
                      ["600000.SH", "2026-12-18", 0.5])
        assert panel.scalar("SELECT close_qfq FROM v_daily_qfq") == 5.0


class TestUnavailable:
    def test_missing_duckdb_gives_readable_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "DATABASE_DIR", str(tmp_path))
        monkeypatch.setitem(sys.modules, "duckdb", None)
        mp.close()
        with pytest.raises(mp.PanelUnavailable):
            mp.connect()
        mp.close()
