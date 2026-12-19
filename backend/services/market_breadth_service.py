"""全市场趋势研究（2026-12-19，M2）

三个横截面维度：**市场宽度**（上涨占比、站上 20/60 日均线的占比、创新高新低家数）、
**趋势结构**（强势股数量、指数与宽度是否背离）、**流动性分层**（成交额集中在多少
股票上）。它们是「市场环境」的描述，进周报的市场环境段和市场状态快照；
**不进因子**，除非回测验证。

数据来自同花顺的全市场数据导出：
- 10 年全市场日 K（未复权，含成交额）首次一次；本地落后超过 7 个交易日后重来；
- 复权因子事件（分红、送股、配股）每天；
- 近 10 个交易日的增量文件，每个交易日收盘后；
- A 股代码表（每周）、交易日历（每天，用于新鲜度闸门）、指数日线（每天）。

**没有下载权限时的退路**：用全市场快照按页取当日横截面，写进同一张表。
没有历史，均线类指标要等 20–60 个交易日的累积；做成同一个导入入口的不同来源。

纪律：全市场明细只留在本地库里，接口和对话里只出现汇总和少量代表股票。
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from backend.utils.timezone import beijing_today, now_beijing

logger = logging.getLogger(__name__)

FRESHNESS_MAX_LAG = 7        # 增量文件只带 10 个交易日、留 3 天重叠
BREADTH_WINDOW = 120         # 每次只重算最近 120 个交易日的宽度
REFRESH_COOLDOWN = 60.0
DOWNLOAD_CHUNK = 1 << 20
MAX_DOWNLOAD_BYTES = 3 * 1024 ** 3   # 3 GB 上限：文件异常大时中止，不把 NAS 盘写满

INDEXES = [
    ("000300.SH", "沪深300"),
    ("000905.SH", "中证500"),
    ("000852.SH", "中证1000"),
    ("000001.SH", "上证指数"),
    ("399001.SZ", "深证成指"),
    ("399006.SZ", "创业板指"),
    ("000688.SH", "科创50"),
]

_last_refresh_at = 0.0


class CooldownError(RuntimeError):
    def __init__(self, left: float) -> None:
        super().__init__(left)
        self.left = left


class ImportError_(RuntimeError):
    """导入失败（下载、校验、写库）—— 保留原始原因供页面显示"""


def refresh_cooldown_left() -> float:
    return max(0.0, _last_refresh_at + REFRESH_COOLDOWN - time.time())


def _bj_date_sql(column: str) -> str:
    """毫秒戳 → 北京时间日期（纯算术，镜像无 tzdata）"""
    return f"epoch_ms({column} + {8 * 3600 * 1000})::DATE"


# ── 下载 ──────────────────────────────────────────────────────────────

async def download_dump(kind: str, key: str) -> Path:
    """签名 → 校验地址 → 流式下载到临时文件 → 核对文件头 → 返回路径。

    预签名地址只放在本地变量里：不打印、不写文件、不进接口返回。
    过期（403）重新签名一次。下载时**不带** API Key（发往另一台主机）。
    """
    import httpx

    from backend.data_sources import hithink_source as hs
    from backend.services import market_panel

    for attempt in (1, 2):
        url = await hs.sign_dump(key, kind)
        if not url:
            raise ImportError_(f"没有拿到 {kind} 的下载地址（可能无下载权限）")
        tmp = Path(tempfile.mkdtemp(prefix="panel_", dir=market_panel.tmp_dir()))
        target = tmp / f"{kind}.parquet"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=300.0),
                                         follow_redirects=True) as client:
                async with client.stream("GET", url) as resp:
                    if resp.status_code == 403 and attempt == 1:
                        logger.info("%s 预签名地址已过期，重新签名", kind)
                        continue
                    if resp.status_code != 200:
                        raise ImportError_(f"下载 {kind} 失败：HTTP {resp.status_code}")
                    size = 0
                    with open(target, "wb") as fh:
                        async for chunk in resp.aiter_bytes(DOWNLOAD_CHUNK):
                            size += len(chunk)
                            if size > MAX_DOWNLOAD_BYTES:
                                raise ImportError_(f"{kind} 文件超过 3 GB，已中止")
                            fh.write(chunk)
            if size < 8:
                raise ImportError_(f"{kind} 文件为空（{size} 字节）")
            with open(target, "rb") as fh:
                if fh.read(4) != b"PAR1":
                    raise ImportError_(f"{kind} 文件头不是 Parquet，拒绝入库")
            return target
        except ImportError_:
            target.unlink(missing_ok=True)
            raise
        except Exception as e:  # noqa: BLE001
            target.unlink(missing_ok=True)
            raise ImportError_(f"下载 {kind} 失败：{type(e).__name__}: {str(e)[:120]}") from e
    raise ImportError_(f"{kind} 重新签名后仍不可下载")


# ── 导入 ──────────────────────────────────────────────────────────────

def import_daily_k(parquet: Path, *, mode: str = "upsert") -> int:
    """日 K 入库。全量按主键 upsert；增量先删掉这份文件覆盖的日期窗口再写入。"""
    from backend.services import market_panel

    con = market_panel.connect()
    before = market_panel.scalar("SELECT COUNT(*) FROM raw_kline_daily") or 0
    d = _bj_date_sql("date_ms")
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE _stage AS
        SELECT thscode, {d} AS trade_date,
               open_price AS open, high_price AS high, low_price AS low,
               close_price AS close, volume, turnover
        FROM read_parquet(?)
        WHERE thscode IS NOT NULL AND date_ms IS NOT NULL
    """, [str(parquet)])
    if mode == "replace_window":
        con.execute("""
            DELETE FROM raw_kline_daily
            WHERE trade_date BETWEEN (SELECT MIN(trade_date) FROM _stage)
                                 AND (SELECT MAX(trade_date) FROM _stage)
        """)
    con.execute("""
        INSERT INTO raw_kline_daily
        SELECT thscode, trade_date, open, high, low, close, volume, turnover FROM _stage
        ON CONFLICT (thscode, trade_date) DO UPDATE SET
            open=excluded.open, high=excluded.high, low=excluded.low,
            close=excluded.close, volume=excluded.volume, turnover=excluded.turnover
    """)
    rows = market_panel.scalar("SELECT COUNT(*) FROM _stage") or 0
    con.execute("DROP TABLE IF EXISTS _stage")
    after = market_panel.scalar("SELECT COUNT(*) FROM raw_kline_daily") or 0
    logger.info("日K入库 %s：文件 %d 行，表 %d → %d 行", mode, rows, before, after)
    return int(rows)


def import_adjustment_factors(parquet: Path) -> int:
    """复权事件全量替换，然后重算因子"""
    from backend.services import market_panel

    con = market_panel.connect()
    d = _bj_date_sql("ex_date_ms")
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE _adj AS
        SELECT thscode, {d} AS ex_date,
               dividend_per_share, per_share_bonus, allotment_ratio, allotment_price
        FROM read_parquet(?)
        WHERE thscode IS NOT NULL AND ex_date_ms IS NOT NULL
    """, [str(parquet)])
    con.execute("DELETE FROM raw_adjustment_events")
    con.execute("""
        INSERT INTO raw_adjustment_events
        SELECT thscode, ex_date, dividend_per_share, per_share_bonus,
               allotment_ratio, allotment_price FROM _adj
    """)
    rows = market_panel.scalar("SELECT COUNT(*) FROM _adj") or 0
    con.execute("DROP TABLE IF EXISTS _adj")
    recompute_factors()
    return int(rows)


def upsert_symbols(items: list) -> int:
    """代码表 → dim_symbol（只取 A 股，带交易所后缀）"""
    from backend.services import market_panel

    if not items:
        return 0
    con = market_panel.connect()
    rows = []
    for it in items:
        code = str(it.get("thscode") or "")
        if not code or "." not in code:
            continue
        rows.append((code, str(it.get("ticker") or ""), str(it.get("name") or ""),
                     str(it.get("exchange") or ""), it.get("list_date")))
    if not rows:
        return 0
    con.executemany(
        "INSERT INTO dim_symbol VALUES (?,?,?,?,?) "
        "ON CONFLICT (thscode) DO UPDATE SET ticker=excluded.ticker, "
        "name=excluded.name, exchange=excluded.exchange, list_date=excluded.list_date",
        rows,
    )
    return len(rows)


def upsert_index_daily(bars_by_code: dict) -> int:
    from backend.services import market_panel

    con = market_panel.connect()
    rows = [(code, b["date"], b["close"]) for code, bars in bars_by_code.items()
            for b in bars if b.get("close") is not None]
    if not rows:
        return 0
    con.executemany(
        "INSERT INTO index_daily VALUES (?,?,?) ON CONFLICT (thscode, trade_date) "
        "DO UPDATE SET close=excluded.close", rows)
    return len(rows)


# ── 复权因子 ──────────────────────────────────────────────────────────

def recompute_factors() -> int:
    """每个除权事件算一个比例，累计成后复权因子，再归一成前复权因子。

    比例 = ((1 + s + r) × 前收盘) ÷ (前收盘 − d + r × p)
      d 每股现金分红、s 送股比例、r 配股比例、p 配股价；
      前收盘取该股除权生效日（不早于除权日的第一个交易日）的前一个交易日收盘。
    后复权因子 = 截至当日的累计乘积；前复权因子 = 后复权 ÷ 最后一个交易日的后复权。
    复权只作用于价格，成交额用原始值。
    """
    from backend.services import market_panel

    con = market_panel.connect()
    # 1) 每个事件 → 生效交易日 + 比例（用窗口函数找前一个交易日收盘）
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _ev AS
        WITH ev AS (
            SELECT thscode, ex_date,
                   COALESCE(dividend_per_share, 0) AS d,
                   COALESCE(per_share_bonus, 0)    AS s,
                   COALESCE(allotment_ratio, 0)    AS r,
                   COALESCE(allotment_price, 0)    AS p
            FROM raw_adjustment_events
        ), eff AS (
            SELECT e.*, k.trade_date AS eff_date,
                   ROW_NUMBER() OVER (PARTITION BY e.thscode, e.ex_date
                                      ORDER BY k.trade_date) AS rn
            FROM ev e
            JOIN raw_kline_daily k
              ON k.thscode = e.thscode AND k.trade_date >= e.ex_date
        ), prev AS (
            SELECT eff.thscode, eff.ex_date, eff.d, eff.s, eff.r, eff.p, eff.eff_date,
                   (SELECT k2.close FROM raw_kline_daily k2
                    WHERE k2.thscode = eff.thscode AND k2.trade_date < eff.eff_date
                    ORDER BY k2.trade_date DESC LIMIT 1) AS prev_close
            FROM eff WHERE eff.rn = 1
        )
        SELECT thscode, ex_date, eff_date,
               CASE WHEN prev_close IS NULL OR prev_close - d + r * p <= 0 THEN NULL
                    ELSE ((1 + s + r) * prev_close) / (prev_close - d + r * p) END AS ratio
        FROM prev
    """)
    # 2) 比例累乘 → 后复权；再按股票归一到最后一天
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _cum AS
        SELECT thscode, eff_date, ratio,
               EXP(SUM(LN(ratio)) OVER (PARTITION BY thscode ORDER BY eff_date
                                        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)) AS cum
        FROM _ev WHERE ratio IS NOT NULL AND ratio > 0
    """)
    con.execute("DELETE FROM calc_adjust_factor_daily")
    con.execute("""
        INSERT INTO calc_adjust_factor_daily
        WITH days AS (
            SELECT k.thscode, k.trade_date,
                   (SELECT c.cum FROM _cum c
                    WHERE c.thscode = k.thscode AND c.eff_date <= k.trade_date
                    ORDER BY c.eff_date DESC LIMIT 1) AS cum
            FROM raw_kline_daily k
        ), last_cum AS (
            -- cum 随日期单调不减，所以「最后一天的 cum」就是 MAX(cum)；
            -- 早先版本写成 last_date = trade_date，只有最后一行能拿到因子（已修）
            SELECT thscode, MAX(cum) AS cum FROM days GROUP BY thscode
        )
        SELECT d.thscode, d.trade_date,
               COALESCE(d.cum, 1.0) / COALESCE(lc.cum, 1.0) AS forward_factor
        FROM days d
        JOIN last_cum lc ON lc.thscode = d.thscode
        ON CONFLICT (thscode, trade_date) DO UPDATE SET forward_factor=excluded.forward_factor
    """)
    rows = market_panel.scalar("SELECT COUNT(*) FROM calc_adjust_factor_daily") or 0
    con.execute("DROP TABLE IF EXISTS _ev")
    con.execute("DROP TABLE IF EXISTS _cum")
    return int(rows)


# ── 宽度计算 ──────────────────────────────────────────────────────────

# 指标必须在**全历史**上算（窗口函数的 20/60 日回看要够），算完再截取最近
# window_days 个交易日做汇总；不能先按日期截断再算均线，否则窗口开头那些天
# 的 n_obs 会被低估、均线类占比整段为空。
_BREADTH_SQL = """
CREATE OR REPLACE TEMP TABLE _ind AS
WITH q AS (
    SELECT thscode, trade_date,
           close * COALESCE(f.forward_factor, 1.0) AS qfq,
           turnover
    FROM raw_kline_daily k
    LEFT JOIN calc_adjust_factor_daily f USING (thscode, trade_date)
),
ind AS (
    SELECT thscode, trade_date, qfq, turnover,
           AVG(qfq) OVER w20 AS ma20,
           AVG(qfq) OVER w60 AS ma60,
           LAG(qfq, 20) OVER (PARTITION BY thscode ORDER BY trade_date) AS qfq_20d,
           LAG(qfq)     OVER (PARTITION BY thscode ORDER BY trade_date) AS qfq_prev,
           MAX(qfq) OVER w20 AS hi20,
           MIN(qfq) OVER w20 AS lo20,
           COUNT(*) OVER (PARTITION BY thscode ORDER BY trade_date
                          ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS n_obs
    FROM q
    WINDOW w20 AS (PARTITION BY thscode ORDER BY trade_date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW),
           w60 AS (PARTITION BY thscode ORDER BY trade_date ROWS BETWEEN 59 PRECEDING AND CURRENT ROW)
),
lagged AS (
    -- 窗口函数不能嵌套：ma20 的 5 日变化要在下一层算
    SELECT *, LAG(ma20, 5) OVER (PARTITION BY thscode ORDER BY trade_date) AS ma20_5d_ago
    FROM ind
)
SELECT l.*, COALESCE(s.exchange, '') AS exchange
FROM lagged l
LEFT JOIN dim_symbol s USING (thscode)
WHERE l.trade_date >= ?
"""


def compute_breadth(*, include_bj: bool = False, window_days: int = BREADTH_WINDOW) -> int:
    """按交易日汇总宽度指标（最近 window_days 个交易日）；返回写入的天数"""
    from backend.services import market_panel

    con = market_panel.connect()
    if not market_panel.latest_trade_date():
        return 0
    start = con.execute(
        "SELECT MIN(trade_date) FROM (SELECT DISTINCT trade_date FROM raw_kline_daily "
        "ORDER BY trade_date DESC LIMIT ?)", [window_days]).fetchone()[0]
    con.execute(_BREADTH_SQL, [start])
    if not include_bj:
        # 北交所流动性口径差太多，默认不计入（做成开关）
        con.execute("DELETE FROM _ind WHERE exchange = 'BJ'")
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _breadth AS
        SELECT trade_date,
               -- 分母只算有可比数据的股票：历史不足 20/60 天的（新股、长期停牌）
               -- 返回 NULL，AVG 不计入；否则窗口开头那些天会被 0 稀释成假信号
               AVG(CASE WHEN qfq_prev IS NOT NULL
                        THEN (CASE WHEN qfq > qfq_prev THEN 1.0 ELSE 0.0 END) END)
                   AS up_1d_pct,
               AVG(CASE WHEN n_obs >= 20 AND qfq_20d IS NOT NULL
                        THEN (CASE WHEN qfq > qfq_20d THEN 1.0 ELSE 0.0 END) END)
                   AS up_20d_pct,
               AVG(CASE WHEN n_obs >= 20 AND ma20 IS NOT NULL
                        THEN (CASE WHEN qfq > ma20 THEN 1.0 ELSE 0.0 END) END)
                   AS above_ma20_pct,
               AVG(CASE WHEN n_obs >= 60 AND ma60 IS NOT NULL
                        THEN (CASE WHEN qfq > ma60 THEN 1.0 ELSE 0.0 END) END)
                   AS above_ma60_pct,
               SUM(CASE WHEN n_obs >= 20 AND qfq >= hi20 THEN 1 ELSE 0 END) AS new_high_20,
               SUM(CASE WHEN n_obs >= 20 AND qfq <= lo20 THEN 1 ELSE 0 END) AS new_low_20,
               SUM(CASE WHEN n_obs >= 60 AND ma20 > ma60 AND ma20 > ma20_5d_ago
                        THEN 1 ELSE 0 END) AS strong_trend_n,
               SUM(turnover) AS total_turnover,
               COUNT(*) AS stock_n,
               SUM(CASE WHEN turnover >= 1e8 THEN 1 ELSE 0 END) AS n_turnover_ge_1y,
               SUM(CASE WHEN turnover >= 1e9 THEN 1 ELSE 0 END) AS n_turnover_ge_10y
        FROM _ind
        GROUP BY trade_date
    """)
    # 前 10% 成交额占比：按日排序后取头部 10% 的成交额之和 ÷ 当日总额
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _liq AS
        WITH r AS (
            SELECT trade_date, turnover,
                   PERCENT_RANK() OVER (PARTITION BY trade_date ORDER BY turnover) AS pr,
                   SUM(turnover) OVER (PARTITION BY trade_date) AS total
            FROM _ind
        )
        SELECT trade_date,
               CASE WHEN MAX(total) > 0
                    THEN SUM(CASE WHEN pr >= 0.9 THEN turnover ELSE 0 END) / MAX(total)
                    ELSE NULL END AS liq_top10_share
        FROM r GROUP BY trade_date
    """)
    con.execute("""
        INSERT INTO breadth_daily
        SELECT b.trade_date, b.up_1d_pct, b.up_20d_pct, b.above_ma20_pct, b.above_ma60_pct,
               b.new_high_20, b.new_low_20, b.strong_trend_n, l.liq_top10_share,
               b.n_turnover_ge_1y, b.n_turnover_ge_10y, b.total_turnover, b.stock_n
        FROM _breadth b LEFT JOIN _liq l USING (trade_date)
        ON CONFLICT (trade_date) DO UPDATE SET
            up_1d_pct=excluded.up_1d_pct, up_20d_pct=excluded.up_20d_pct,
            above_ma20_pct=excluded.above_ma20_pct, above_ma60_pct=excluded.above_ma60_pct,
            new_high_20=excluded.new_high_20, new_low_20=excluded.new_low_20,
            strong_trend_n=excluded.strong_trend_n, liq_top10_share=excluded.liq_top10_share,
            n_turnover_ge_1y=excluded.n_turnover_ge_1y,
            n_turnover_ge_10y=excluded.n_turnover_ge_10y,
            total_turnover=excluded.total_turnover, stock_n=excluded.stock_n
    """)
    days = market_panel.scalar("SELECT COUNT(*) FROM _breadth") or 0
    for t in ("_ind", "_breadth", "_liq"):
        con.execute(f"DROP TABLE IF EXISTS {t}")
    return int(days)


# ── 新鲜度闸门 ────────────────────────────────────────────────────────

def trading_day_lag(local_date: Optional[str], calendar: list) -> Optional[int]:
    """本地最新日期落后多少个交易日（calendar 是升序的 date 列表）。

    日历为空时返回 None（调用方应报错，不猜）。本地日期不在日历里时
    按「日历里晚于它的天数」算。
    """
    if local_date is None:
        return None
    if not calendar:
        return None
    try:
        d = date.fromisoformat(str(local_date)[:10])
    except ValueError:
        return None
    return sum(1 for c in calendar if c > d)


def gate_incremental(local_date: Optional[str], calendar: list) -> tuple[bool, str]:
    """(是否放行, 原因)。落后 > 7 个交易日就拒绝增量，提示重新全量导入。"""
    lag = trading_day_lag(local_date, calendar)
    if lag is None:
        return False, "交易日历不可用，无法判断新鲜度（不猜）"
    if lag > FRESHNESS_MAX_LAG:
        return False, (f"本地数据落后 {lag} 个交易日（阈值 {FRESHNESS_MAX_LAG}），"
                       "请重新做全量导入")
    return True, ""


# ── 导入编排 ──────────────────────────────────────────────────────────

async def full_import(db) -> dict:
    """首次全量导入：代码表 → 日 K → 复权事件 → 宽度计算（一个后台任务跑完）"""
    from backend.data_sources import hithink_source as hs
    from backend.services import market_panel

    key = await hs.get_key(db)
    ok, why = hs.status(key)
    if not ok:
        return {"ok": False, "reason": why}

    started = now_beijing()
    with market_panel._mark_running():
        try:
            await asyncio.to_thread(market_panel.connect)
            tickers = await hs.get_ticker_list(key, "a-share")
            n_sym = await asyncio.to_thread(upsert_symbols, tickers or [])

            path = await download_dump("daily-k", key)
            n_k = await asyncio.to_thread(import_daily_k, path, mode="upsert")
            path.unlink(missing_ok=True)

            adj = await download_dump("adjustment-factors", key)
            n_adj = await asyncio.to_thread(import_adjustment_factors, adj)
            adj.unlink(missing_ok=True)

            await _import_indexes(key)
            n_breadth = await asyncio.to_thread(compute_breadth)
        except (ImportError_, hs.HithinkError) as e:
            market_panel.record_batch("full", "hithink-dump", started, now_beijing(),
                                      0, f"失败：{str(e)[:120]}")
            return {"ok": False, "reason": str(e)[:200]}
        market_panel.record_batch("full", "hithink-dump", started, now_beijing(), n_k,
                                  f"symbols={n_sym} adjust={n_adj} breadth={n_breadth}")
        market_panel.set_meta("last_full_import", now_beijing().strftime("%Y-%m-%d %H:%M:%S"))
    return {"ok": True, "rows": n_k, "symbols": n_sym, "adjust_events": n_adj,
            "breadth_days": n_breadth}


async def incremental_import(db) -> dict:
    """每日增量：交易日历 → 新鲜度闸门 → 近 10 个交易日 → 按窗口删再写 → 指数 → 宽度"""
    from backend.data_sources import hithink_source as hs
    from backend.services import market_panel

    key = await hs.get_key(db)
    ok, why = hs.status(key)
    if not ok:
        return {"ok": False, "reason": why}
    calendar = await hs.get_trading_days(key)
    if not calendar:
        return {"ok": False, "reason": "交易日历不可用，无法判断新鲜度（不猜）"}
    local = await asyncio.to_thread(market_panel.latest_trade_date)
    allowed, reason = gate_incremental(local, calendar)
    if not allowed:
        return {"ok": False, "reason": reason}

    started = now_beijing()
    with market_panel._mark_running():
        try:
            path = await download_dump("daily-k-10d", key)
            n_k = await asyncio.to_thread(import_daily_k, path, mode="replace_window")
            path.unlink(missing_ok=True)
            adj = await download_dump("adjustment-factors", key)
            await asyncio.to_thread(import_adjustment_factors, adj)
            adj.unlink(missing_ok=True)
            await _import_indexes(key)
            n_breadth = await asyncio.to_thread(compute_breadth)
        except (ImportError_, hs.HithinkError) as e:
            market_panel.record_batch("incremental", "hithink-dump", started,
                                      now_beijing(), 0, f"失败：{str(e)[:120]}")
            return {"ok": False, "reason": str(e)[:200]}
        market_panel.record_batch("incremental", "hithink-dump", started, now_beijing(),
                                  n_k, f"breadth={n_breadth}")
    return {"ok": True, "rows": n_k, "breadth_days": n_breadth}


async def _import_indexes(key: str) -> int:
    """指数日线（近 30 天，一次最多 10 个指数）"""
    from backend.data_sources import hithink_source as hs

    end = int(time.time() * 1000)
    start = end - 40 * 86400 * 1000
    bars = await hs.get_index_daily(key, [c for c, _n in INDEXES], start, end)
    if not bars:
        return 0
    return await asyncio.to_thread(upsert_index_daily, bars)


async def refresh(db, *, force: bool = False) -> dict:
    """页面 / 定时任务入口：有数据就增量，没数据返回「需要先全量导入」"""
    global _last_refresh_at
    from backend.services import market_panel

    if force:
        left = refresh_cooldown_left()
        if left > 0:
            raise CooldownError(left)
        _last_refresh_at = time.time()
    local = await asyncio.to_thread(market_panel.latest_trade_date)
    if not local:
        return {"ok": False, "reason": "尚无本地数据，请先执行全量导入", "needs_full": True}
    out = await incremental_import(db)
    out["needs_full"] = not out.get("ok") and "全量" in str(out.get("reason") or "")
    return out


# ── 读取 ──────────────────────────────────────────────────────────────

def read_breadth(days: int = BREADTH_WINDOW) -> list[dict]:
    from backend.services import market_panel

    rows = market_panel.query("""
        SELECT trade_date, up_1d_pct, up_20d_pct, above_ma20_pct, above_ma60_pct,
               new_high_20, new_low_20, strong_trend_n, liq_top10_share,
               n_turnover_ge_1y, n_turnover_ge_10y, total_turnover, stock_n
        FROM breadth_daily ORDER BY trade_date DESC LIMIT ?
    """, [days])
    out = []
    for r in reversed(rows):
        out.append({
            "trade_date": str(r[0])[:10],
            "up_1d_pct": _pct(r[1]), "up_20d_pct": _pct(r[2]),
            "above_ma20_pct": _pct(r[3]), "above_ma60_pct": _pct(r[4]),
            "new_high_20": r[5], "new_low_20": r[6], "strong_trend_n": r[7],
            "liq_top10_share": _pct(r[8]),
            "n_turnover_ge_1y": r[9], "n_turnover_ge_10y": r[10],
            "total_turnover": r[11], "stock_n": r[12],
        })
    return out


def _pct(v) -> Optional[float]:
    """库里的占比是 0~1 小数，接口统一换成百分数"""
    try:
        return round(float(v) * 100, 2)
    except (TypeError, ValueError):
        return None


def read_indexes(days: int = BREADTH_WINDOW) -> list[dict]:
    from backend.services import market_panel

    out = []
    for code, name in INDEXES:
        rows = market_panel.query(
            "SELECT trade_date, close FROM index_daily WHERE thscode=? "
            "ORDER BY trade_date DESC LIMIT ?", [code, days])
        if not rows:
            continue
        rows = list(reversed(rows))
        pct = None
        if len(rows) >= 2 and rows[-2][1]:
            pct = round((rows[-1][1] / rows[-2][1] - 1) * 100, 2)
        out.append({"thscode": code, "name": name,
                    "date": str(rows[-1][0])[:10], "close": rows[-1][1],
                    "pct_1d": pct,
                    "series": [{"date": str(d)[:10], "close": c} for d, c in rows]})
    return out


def status() -> dict:
    from backend.data_sources.trading_calendar import is_trading_day
    from backend.services import market_panel

    local = market_panel.latest_trade_date()
    today = beijing_today()
    lag_days = None
    if local:
        try:
            d = date.fromisoformat(local)
            lag_days = sum(1 for i in range(1, 30)
                           if is_trading_day(today - timedelta(days=i))
                           and (today - timedelta(days=i)) > d)
        except ValueError:
            lag_days = None
    return {
        "data_date": local,
        "lag_days": lag_days,
        "last_batch": market_panel.last_batch(),
        "last_full_import": market_panel.get_meta("last_full_import"),
        "importing": market_panel.is_running(),
        "duckdb_available": _duckdb_available(),
    }


def _duckdb_available() -> bool:
    try:
        import duckdb  # noqa: F401

        return True
    except ImportError:
        return False


def divergence(indexes: list, breadth: list) -> Optional[dict]:
    """指数与宽度是否背离：最近 5 日指数涨而上涨占比降（或反之）"""
    if len(breadth) < 6 or not indexes:
        return None
    b_now, b_5ago = breadth[-1].get("up_1d_pct"), breadth[-6].get("up_1d_pct")
    hs300 = next((i for i in indexes if i["name"] == "沪深300"), None)
    if b_now is None or b_5ago is None or not hs300 or hs300.get("pct_1d") is None:
        return None
    return {"breadth_now": b_now, "breadth_5ago": b_5ago,
            "index_now": hs300["pct_1d"],
            "note": ("指数与宽度方向相反：指数在涨而上涨占比在降"
                     if hs300["pct_1d"] > 0 > (b_now - b_5ago)
                     else "指数与宽度方向相反：指数在跌而上涨占比在升"
                     if hs300["pct_1d"] < 0 < (b_now - b_5ago) else "")}


# ── 周报文本 ──────────────────────────────────────────────────────────

def weekly_lines(indexes: list, breadth: list) -> list[str]:
    """周报市场环境段的三行；缺数据的那一行整行不出现"""
    out = []
    if len(breadth) >= 1:
        last = breadth[-1]
        chg = None
        if len(breadth) >= 21 and breadth[-21].get("above_ma20_pct") is not None:
            chg = round(last["above_ma20_pct"] - breadth[-21]["above_ma20_pct"], 2)
        s = (f"市场宽度（{last['trade_date'][5:]}）：上涨占比 {last['up_1d_pct']}%，"
             f"站上 20 日线 {last['above_ma20_pct']}%")
        if chg is not None:
            s += f"（20 日变化 {chg:+.2f}pp）"
        s += f"，站上 60 日线 {last['above_ma60_pct']}%。"
        out.append(s)
        out.append(f"趋势结构：强势股 {last['strong_trend_n']} 只，"
                   f"创 20 日新高 {last['new_high_20']} 只、新低 {last['new_low_20']} 只。")
        out.append(f"流动性分层：成交额前 10% 的股票占全市场 {last['liq_top10_share']}%，"
                   f"成交额不低于 10 亿的 {last['n_turnover_ge_10y']} 只、"
                   f"不低于 1 亿的 {last['n_turnover_ge_1y']} 只。")
    div = divergence(indexes, breadth)
    if div and div.get("note"):
        out.append(div["note"] + "。")
    return out
