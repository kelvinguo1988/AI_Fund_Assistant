"""全市场面板的 DuckDB 连接与建表（2026-12-19，M2）

文件 `data/market_panel.duckdb`，**不碰 `fund_quant.db`**。分层照对方工具包：
原始层照搬导出文件，计算层放可重算的衍生数据，视图层给接口用。

```
raw_kline_daily          (thscode, trade_date, open, high, low, close, volume, turnover)  主键 (thscode, trade_date)
raw_adjustment_events    (thscode, ex_date, dividend_per_share, per_share_bonus, allotment_ratio, allotment_price)
dim_symbol               (thscode, ticker, name, exchange, list_date)
index_daily              (thscode, trade_date, close)
calc_adjust_factor_daily (thscode, trade_date, forward_factor)                             主键 (thscode, trade_date)
breadth_daily            每个交易日一行
_meta / _import_batches  版本信息和每次导入的记录
v_daily_qfq              前复权收盘价 = 原始收盘价 × forward_factor
```

**内存纪律**（NAS 可用约 2.5 GB、另有 7 个容器）：进程内单连接、单写，
`memory_limit='512MB'`、`threads=1`，临时目录放 `data/market_panel_tmp/`。
DuckDB 的 Python 接口是阻塞的，调用方一律走线程池；同一时刻只有一个线程持有连接。

日期换算不依赖 tzdata：`date_ms` 是北京时间零点的毫秒戳，用
`epoch_ms(date_ms + 8 小时)` 转日期（纯算术）。
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

MEMORY_LIMIT = "512MB"
THREADS = 1
BJ_OFFSET_MS = 8 * 3600 * 1000

_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS raw_kline_daily (
    thscode    VARCHAR NOT NULL,
    trade_date DATE    NOT NULL,
    open       DOUBLE,
    high       DOUBLE,
    low        DOUBLE,
    close      DOUBLE,
    volume     DOUBLE,
    turnover   DOUBLE,
    PRIMARY KEY (thscode, trade_date)
);
CREATE TABLE IF NOT EXISTS raw_adjustment_events (
    thscode            VARCHAR NOT NULL,
    ex_date            DATE    NOT NULL,
    dividend_per_share DOUBLE,
    per_share_bonus    DOUBLE,
    allotment_ratio    DOUBLE,
    allotment_price    DOUBLE
);
CREATE TABLE IF NOT EXISTS dim_symbol (
    thscode   VARCHAR PRIMARY KEY,
    ticker    VARCHAR,
    name      VARCHAR,
    exchange  VARCHAR,
    list_date DATE
);
CREATE TABLE IF NOT EXISTS index_daily (
    thscode    VARCHAR NOT NULL,
    trade_date DATE    NOT NULL,
    close      DOUBLE,
    PRIMARY KEY (thscode, trade_date)
);
CREATE TABLE IF NOT EXISTS calc_adjust_factor_daily (
    thscode        VARCHAR NOT NULL,
    trade_date     DATE    NOT NULL,
    forward_factor DOUBLE,
    PRIMARY KEY (thscode, trade_date)
);
CREATE TABLE IF NOT EXISTS breadth_daily (
    trade_date        DATE PRIMARY KEY,
    up_1d_pct         DOUBLE,
    up_20d_pct        DOUBLE,
    above_ma20_pct    DOUBLE,
    above_ma60_pct    DOUBLE,
    new_high_20       INTEGER,
    new_low_20        INTEGER,
    strong_trend_n    INTEGER,
    liq_top10_share   DOUBLE,
    n_turnover_ge_1y  INTEGER,
    n_turnover_ge_10y INTEGER,
    total_turnover    DOUBLE,
    stock_n           INTEGER
);
CREATE TABLE IF NOT EXISTS _meta (
    key   VARCHAR PRIMARY KEY,
    value VARCHAR
);
CREATE TABLE IF NOT EXISTS _import_batches (
    id           BIGINT,
    kind         VARCHAR,
    source       VARCHAR,
    started_at   TIMESTAMP,
    finished_at  TIMESTAMP,
    rows         BIGINT,
    note         VARCHAR
);
CREATE VIEW IF NOT EXISTS v_daily_qfq AS
SELECT k.thscode, k.trade_date, k.close * COALESCE(f.forward_factor, 1.0) AS close_qfq
FROM raw_kline_daily k
LEFT JOIN calc_adjust_factor_daily f
  ON k.thscode = f.thscode AND k.trade_date = f.trade_date;
"""


class PanelBusy(RuntimeError):
    """已有导入 / 增量任务在跑（单连接、单写）"""


class PanelUnavailable(RuntimeError):
    """DuckDB 未安装或库文件不可用"""


_conn_lock = threading.Lock()
_conn = None
_conn_path: Optional[str] = None
_write_lock = threading.Lock()
_running = False


def _db_path() -> Path:
    from backend.config import settings

    return Path(settings.DATABASE_DIR) / "market_panel.duckdb"


def tmp_dir() -> Path:
    from backend.config import settings

    d = Path(settings.DATABASE_DIR) / "market_panel_tmp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def is_running() -> bool:
    return _running


@contextmanager
def _mark_running():
    """导入/增量期间置位，接口据此返回「导入中」并拒绝第二个写任务"""
    global _running
    with _write_lock:
        if _running:
            raise PanelBusy("已有全市场导入 / 增量任务在运行")
        _running = True
    try:
        yield
    finally:
        _running = False


def connect():
    """取进程内唯一连接（首次调用时建库、建表、设置内存上限）"""
    global _conn, _conn_path
    try:
        import duckdb
    except ImportError as e:  # 镜像里没装时给明确原因，不是崩溃
        raise PanelUnavailable("未安装 duckdb（backend/requirements.txt 里的 duckdb==1.4.5）") from e

    path = str(_db_path())
    with _conn_lock:
        if _conn is not None and _conn_path == path:
            return _conn
        if _conn is not None:
            try:
                _conn.close()
            except Exception:  # noqa: BLE001
                pass
            _conn = None
        _db_path().parent.mkdir(parents=True, exist_ok=True)
        con = duckdb.connect(path)
        con.execute(f"SET memory_limit='{MEMORY_LIMIT}'")
        con.execute(f"SET threads={THREADS}")
        con.execute(f"SET temp_directory='{tmp_dir()}'")
        con.execute(_TABLES_SQL)
        _conn, _conn_path = con, path
        return con


def close() -> None:
    """关闭连接（测试 / 关停用）"""
    global _conn, _conn_path, _running
    with _conn_lock:
        if _conn is not None:
            try:
                _conn.close()
            except Exception:  # noqa: BLE001
                pass
        _conn = None
        _conn_path = None
    _running = False


def execute(sql: str, params=None):
    """执行一条 SQL（写操作请套 `_mark_running` 的上下文）"""
    con = connect()
    return con.execute(sql, params) if params else con.execute(sql)


def query(sql: str, params=None) -> list[tuple]:
    con = connect()
    cur = con.execute(sql, params) if params else con.execute(sql)
    return cur.fetchall()


def scalar(sql: str, params=None):
    rows = query(sql, params)
    return rows[0][0] if rows else None


# ── 导入记录 ──────────────────────────────────────────────────────────

def record_batch(kind: str, source: str, started_at, finished_at, rows: int,
                 note: str = "") -> None:
    con = connect()
    nxt = scalar("SELECT COALESCE(MAX(id), 0) + 1 FROM _import_batches") or 1
    con.execute(
        "INSERT INTO _import_batches VALUES (?,?,?,?,?,?,?)",
        [nxt, kind, source, started_at, finished_at, rows, note[:200]],
    )


def last_batch() -> Optional[dict]:
    rows = query(
        "SELECT kind, source, started_at, finished_at, rows, note "
        "FROM _import_batches ORDER BY id DESC LIMIT 1")
    if not rows:
        return None
    kind, source, started, finished, rows_n, note = rows[0]
    return {
        "kind": kind, "source": source,
        "started_at": str(started)[:19] if started else None,
        "finished_at": str(finished)[:19] if finished else None,
        "rows": int(rows_n or 0), "note": note or "",
    }


def set_meta(key: str, value: str) -> None:
    connect().execute(
        "INSERT INTO _meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [key, str(value)],
    )


def get_meta(key: str) -> Optional[str]:
    rows = query("SELECT value FROM _meta WHERE key=?", [key])
    return rows[0][0] if rows else None


def latest_trade_date() -> Optional[str]:
    """本地面板里最新的交易日（没有数据返回 None）"""
    try:
        v = scalar("SELECT MAX(trade_date) FROM raw_kline_daily")
    except Exception:  # noqa: BLE001 - 库文件损坏/未建表时按无数据处理
        return None
    return str(v)[:10] if v else None
