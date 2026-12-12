"""周度复盘 — 事实层（2026-11-29）

定位：把"周报"做成**与自选基金池相关联**的周度复盘 + 下周作战板，
而不是泛泛的市场资讯。与外部周报样例相比的三处差异：

1. **事实层 / 叙事层严格分离**：本模块只产出确定性事实 `facts`
   （每个数字带来源与日期），可单测、可回查；LLM 叙事在 P1 层，
   且输出后做数字回查——LLM 写的数字必须出现在 facts 里。
2. **落到基金池**：指数/板块/ETF 之外，核心是「池内基金本周表现榜」
   与「赛道-基金映射」（本周强赛道我池里谁吃到了、谁踏空）。
3. **不荐方向**：外部周报的"下周配置方向"是实质荐股、依据链最弱，
   这里砍掉——只做纯数据映射，不下判断。

上游预算（防封约束）：约 8 个请求/周，全部走 AKShareAdapter._call
（全局信号量 + 限连类错误不重试），类级缓存 1h。
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

logger = logging.getLogger(__name__)

# 主要指数（stock_zh_index_daily 的 symbol）——收盘点位自算周涨跌
INDEX_LIST: list[tuple[str, str]] = [
    ("上证综指", "sh000001"),
    ("深证成指", "sz399001"),
    ("沪深300", "sh000300"),
    ("创业板指", "sz399006"),
    ("科创50", "sh000688"),
]

# 周涨跌榜取前/后 N 名
RANK_TOP_N = 8


# ── 纯函数工具 ───────────────────────────────────────────────────────

def week_window(d: Optional[date] = None) -> tuple[date, date]:
    """指定日期所在自然周的 (周一, 周日)；None = 本周"""
    d = d or date.today()
    monday = d - timedelta(days=d.weekday())
    return monday, monday + timedelta(days=6)


def filed_week_end(today: Optional[date] = None) -> date:
    """本周报告的归档键：所在自然周的周日

    调度入口和「立即生成」入口必须算出同一个键。此前调度入口不传 end
    （= 生成当天，周六），手动入口传周日：同一周会存成两个文件、周度
    历史落两条，下周事件日历的窗口也错开一天。周六取周日不影响数据——
    各采集器以 end 截断，周日没有交易日。
    """
    today = today or date.today()
    return today + timedelta(days=6 - today.weekday())


def week_close_dates(trade_dates: list[str], end: date) -> tuple[Optional[str], Optional[str]]:
    """周涨跌的两端：上周最后一个交易日收盘 → 本周截至 end 的最后一个交易日收盘

    trade_dates 为升序的 YYYY-MM-DD 列表。返回 (prev_close_date, this_close_date)。

    **截至 end 截断**（单测抓出的真 bug）：传入的往往是全历史日线，含 end 之后
    的"未来"日期。不截断的话周三生成周报会把周五的收盘算进"本周涨跌"——
    看起来像是预知未来。本周截至 end 无交易日（整周假期）时 this 为 None。
    """
    monday, _ = week_window(end)
    lo, hi = monday.isoformat(), end.isoformat()
    this = [d for d in trade_dates if lo <= d <= hi]
    before = [d for d in trade_dates if d < lo]
    prev = before[-1] if before else None
    return prev, (this[-1] if this else None)


def pct_change(prev: Optional[float], cur: Optional[float]) -> Optional[float]:
    """(cur - prev) / prev × 100；任一端缺失或 prev≤0 → None（不给假数字）"""
    if prev is None or cur is None or prev <= 0:
        return None
    return round((cur - prev) / prev * 100.0, 2)


def weekly_series(
    dates: list[str], closes: list[float], end: date,
) -> dict:
    """日线 → 周度摘要（周涨跌 + 逐日涨跌 + 两端日期）

    Returns:
        {prev_date, last_date, prev_close, last_close, weekly_pct, daily: [{date, pct}]}
        数据不足以算周涨跌时 weekly_pct=None（如实降级）。
    """
    pairs = [(d, c) for d, c in zip(dates, closes) if d and c is not None]
    if not pairs:
        return {"prev_date": None, "last_date": None, "prev_close": None,
                "last_close": None, "weekly_pct": None, "daily": []}
    trade_dates = [p[0] for p in pairs]
    prev_date, this_date = week_close_dates(trade_dates, end)
    by_date = dict(pairs)
    prev_close = by_date.get(prev_date) if prev_date else None
    last_close = by_date.get(this_date) if this_date else None

    monday, _ = week_window(end)
    lo = monday.isoformat()
    hi = end.isoformat()   # 逐日表同样截至 end，不含"未来"交易日
    daily: list[dict] = []
    prev_c = prev_close
    for d, c in pairs:
        if d < lo or d > hi:
            continue
        daily.append({"date": d, "pct": pct_change(prev_c, c)})
        prev_c = c
    return {
        "prev_date": prev_date, "last_date": this_date,
        "prev_close": prev_close, "last_close": last_close,
        "weekly_pct": pct_change(prev_close, last_close),
        "daily": daily,
    }


_EXPO_ITEM = re.compile(r"^(?P<label>.+?)×(?P<n>\d+)\s+(?P<pct>[\d.]+)%$")


def parse_exposure(text: Optional[str]) -> list[tuple[str, int, float]]:
    """解析 exposure_tags 字符串 → [(赛道名, 持仓只数, 占比%)]

    实际落库格式（fund_tag_service.format_exposure）：
        "光模块/CPO×3 27.0%, 新能源×2 16.7% (覆盖87%)"
    这是**字符串不是 JSON**——此前评审团按 JSON 解析永远失败，导致赛道
    评委全部弃权（2026-11-29 修复，评审团与本模块共用本解析器）。
    """
    if not text:
        return []
    out: list[tuple[str, int, float]] = []
    body = text.split("(覆盖")[0]
    for part in body.split(","):
        m = _EXPO_ITEM.match(part.strip())
        if not m:
            continue
        try:
            out.append((m.group("label"), int(m.group("n")), float(m.group("pct"))))
        except (TypeError, ValueError):
            continue
    return out


def exposure_coverage(text: Optional[str]) -> Optional[float]:
    """"(覆盖87%)" → 87.0；无则 None"""
    if not text:
        return None
    m = re.search(r"覆盖([\d.]+)%", text)
    return float(m.group(1)) if m else None


def rank_extremes(
    rows: list[dict], key: str = "pct", n: int = RANK_TOP_N,
) -> tuple[list[dict], list[dict]]:
    """按 pct 排序 → (涨幅前 n, 跌幅前 n)；None 值剔除（不参与排名）"""
    valid = [r for r in rows if r.get(key) is not None]
    valid.sort(key=lambda r: r[key], reverse=True)
    return valid[:n], list(reversed(valid[-n:])) if len(valid) > n else []


def pool_ranking(
    rows: list[dict], n: int = RANK_TOP_N,
) -> tuple[list[dict], list[dict]]:
    """池内周榜 → (前 n, 后 n)；周涨跌为 None 的剔除，不进任何一侧

    rows 已按周涨跌降序、None 在后（fetch_pool_weekly 的排序）。直接切
    rows[-n:] 会把算不出周涨跌的那只当成跌幅榜最后一名渲染成"—"
    （2026-12-06 那期实测）。
    """
    ranked = [r for r in rows if r.get("weekly_pct") is not None]
    return ranked[:n], list(reversed(ranked[-n:])) if ranked else []


# ── 市场层采集（每个采集器独立 try：单项失败不拖垮整份周报）──────────

async def _safe(label: str, fn, default):
    """采集器包装：失败记 warning 并返回 default（周报里对应块如实标"不可用"）"""
    try:
        out = await fn()
        if out is None:
            logger.warning(f"周报采集 {label}: 无数据")
            return default
        return out
    except Exception as e:
        logger.warning(f"周报采集 {label} 失败: {type(e).__name__}: {str(e)[:100]}")
        return default


async def fetch_indices(end: date) -> list[dict]:
    """主要指数周涨跌 + 逐日涨跌（stock_zh_index_daily，每指数 1 请求）"""
    import akshare as ak
    from backend.data_sources.akshare_adapter import AKShareAdapter

    adapter = AKShareAdapter()
    out: list[dict] = []
    for name, symbol in INDEX_LIST:
        try:
            df = await adapter._call(ak.stock_zh_index_daily, symbol=symbol, _max_attempts=1)
            if df is None or df.empty:
                out.append({"name": name, "symbol": symbol, "weekly_pct": None, "daily": []})
                continue
            dates = df["date"].astype(str).tolist()
            closes = df["close"].astype(float).tolist()
            s = weekly_series(dates, closes, end)
            out.append({"name": name, "symbol": symbol, **s})
        except Exception as e:
            logger.warning(f"指数 {name} 取数失败: {type(e).__name__}: {str(e)[:80]}")
            out.append({"name": name, "symbol": symbol, "weekly_pct": None, "daily": []})
    return out


async def fetch_sector_rank() -> dict:
    """行业板块阶段涨跌 + 资金净额（同花顺 5日排行，单请求拿全部行业）

    注意：'5日排行' 是**近 5 个交易日**，与自然周在长假周不完全对齐；
    payload 里带 source_note 说明口径，前端/叙事不得当成严格自然周。
    """
    import akshare as ak
    from backend.data_sources.akshare_adapter import AKShareAdapter

    df = await AKShareAdapter()._call(
        ak.stock_fund_flow_industry, symbol="5日排行", _max_attempts=1,
    )
    if df is None or df.empty:
        return {"rows": [], "source_note": "同花顺 5 日排行不可用"}
    rows: list[dict] = []
    for _, r in df.iterrows():
        raw = str(r.get("阶段涨跌幅", "")).replace("%", "")
        try:
            pct = float(raw)
        except (TypeError, ValueError):
            continue
        rows.append({
            "name": str(r.get("行业", "")),
            "pct": round(pct, 2),
            "net_flow": _to_num(r.get("净额")),
        })
    rows.sort(key=lambda x: x["pct"], reverse=True)
    return {
        "rows": rows,
        "source_note": "同花顺行业 5 日排行（近 5 个交易日口径，非严格自然周）",
    }


async def fetch_sector_snapshot() -> dict:
    """东财行业板块**当日**快照（单请求拿全 496 个板块）

    为什么不是周涨跌：东财细分板块没有"一次拿全周涨跌"的接口，逐板块拉
    日线 = 496 请求/周，违反防封约束。所以周度口径用同花顺行业
    （fetch_sector_rank，1 请求拿全），这里只补"本周最后交易日谁最强"的
    细粒度切片——两个口径并存、各自标注，不混为一谈。
    """
    import akshare as ak
    from backend.data_sources.akshare_adapter import AKShareAdapter

    df = await AKShareAdapter()._call(
        ak.stock_board_industry_name_em, _max_attempts=1,
    )
    if df is None or df.empty or "涨跌幅" not in df.columns:
        return {"rows": [], "source_note": "东财板块快照不可用"}
    rows: list[dict] = []
    for _, r in df.iterrows():
        pct = _to_num(r.get("涨跌幅"))
        if pct is None:
            continue
        rows.append({
            "name": str(r.get("板块名称", "")),
            "pct": round(pct, 2),
            "up": _to_num(r.get("上涨家数")),
            "down": _to_num(r.get("下跌家数")),
            "leader": str(r.get("领涨股票", "")),
        })
    rows.sort(key=lambda x: x["pct"], reverse=True)
    return {
        "rows": rows,
        "source_note": "东财行业板块当日涨跌（快照日，非周度口径）",
    }


async def fetch_market_fund_flow(end: date) -> dict:
    """大盘资金流四档（stock_market_fund_flow，120 日历史，单请求）

    比外部周报引用的"主力净流入"更完整：超大单/大单/中单/小单分档，
    能分辨"机构在买、散户在卖"这类结构信息。
    """
    import akshare as ak
    from backend.data_sources.akshare_adapter import AKShareAdapter

    df = await AKShareAdapter()._call(ak.stock_market_fund_flow, _max_attempts=1)
    if df is None or df.empty:
        return {"days": [], "weekly_total": None}
    cols = ["主力净流入-净额", "超大单净流入-净额", "大单净流入-净额",
            "中单净流入-净额", "小单净流入-净额"]
    monday, _ = week_window(end)
    lo, hi = monday.isoformat(), end.isoformat()
    days: list[dict] = []
    for _, r in df.iterrows():
        d = str(r.get("日期", ""))[:10]
        if d < lo or d > hi:   # 与周窗口同口径：截至 end 截断
            continue
        row = {"date": d}
        for c in cols:
            if c in df.columns:
                v = _to_num(r.get(c))
                row[c.split("-")[0]] = round(v / 1e8, 2) if v is not None else None
        days.append(row)
    total = sum(r["主力净流入"] for r in days if r.get("主力净流入") is not None)
    # 分档累计（四档同屏才有信息量：超大单 vs 小单的方向分歧 = 机构/散户行为分化）
    def _sum(col: str) -> Optional[float]:
        vals = [r.get(col) for r in days if r.get(col) is not None]
        return round(sum(vals), 2) if vals else None

    return {
        "days": days,
        "weekly_total": round(total, 2) if days else None,
        "weekly_by_tier": {
            "超大单净流入": _sum("超大单净流入"),
            "大单净流入": _sum("大单净流入"),
            "中单净流入": _sum("中单净流入"),
            "小单净流入": _sum("小单净流入"),
        },
        # 口径必须标注：东财口径与新闻稿常引的"沪深两市"口径数值不同
        # （2026-11-27 实测：东财 1076.7 亿 vs 某周报引自新闻稿 651.19 亿），
        # 两者不是谁对谁错，是统计范围不同——同屏比较时必须说明。
        "source_note": "东方财富大盘资金流口径（元→亿，主力=超大单+大单）；"
                       "与新闻稿常见「沪深两市」口径数值不同，不可直接对比",
        "unit": "亿元",
    }


async def fetch_sentiment(end: date) -> dict:
    """情绪温度：涨停数 + 昨日涨停股今日表现（炸板率探针实测返回空，不采）

    两个实测坑（2026-11-29）：
    ① `date` 参数必须是紧凑 **YYYYMMDD**——传带横线的 ISO 串时东财不报错，
       静默返回空表（曾让整个情绪块误报"本周无数据"）。
    ② 周末/非交易日请求时东财返回的是**最近一个交易日**的数据但不标注日期，
       所以只请求"上周最后交易日"这一个确定日期，并从返回列反推真实日期，
       不逐日试探、也不把请求日期当成数据日期。
    """
    import akshare as ak
    from backend.data_sources.akshare_adapter import AKShareAdapter

    adapter = AKShareAdapter()
    trade_dates = await _recent_trade_dates(end)
    _, last_date = week_close_dates(trade_dates, end)
    out: dict = {"date": None, "limit_up_count": None,
                 "prev_limit_up_avg_pct": None, "note": ""}
    if last_date is None:
        out["note"] = "本周无交易日（整周假期）"
        return out
    compact = last_date.replace("-", "")
    df = await adapter._call(ak.stock_zt_pool_em, date=compact, _max_attempts=1)
    if df is None or df.empty:
        out["note"] = "涨停池接口无数据"
        return out
    out["limit_up_count"] = int(len(df))
    # 数据日期以返回列为准（东财周末会静默回落到最近交易日）
    date_col = next((c for c in df.columns if "日期" in str(c)), None)
    if date_col is not None and len(df):
        out["date"] = str(df[date_col].iloc[0])[:10] or last_date
    if not out["date"]:
        out["date"] = last_date
    try:
        prev = await adapter._call(
            ak.stock_zt_pool_previous_em, date=compact, _max_attempts=1,
        )
        if prev is not None and not prev.empty and "涨跌幅" in prev.columns:
            vals = [_to_num(v) for v in prev["涨跌幅"]]
            vals = [v for v in vals if v is not None]
            if vals:
                out["prev_limit_up_avg_pct"] = round(sum(vals) / len(vals), 2)
    except Exception as e:
        logger.warning(f"昨日涨停表现取数失败: {type(e).__name__}")
    return out


async def _recent_trade_dates(end: date, days: int = 30) -> list[str]:
    """近 N 天的 A 股交易日（升序 YYYY-MM-DD）——用新浪交易日历，单请求、可缓存

    涨停池/板块等"按交易日取"的采集器需要确定的目标日期，这里提供统一来源。
    """
    import time as _time

    import akshare as ak
    from backend.data_sources.akshare_adapter import AKShareAdapter

    key = "_trade_dates"
    hit = _cache.get(key)
    if hit and _time.time() - hit["ts"] < 6 * 3600.0:
        return [d for d in hit["facts"] if d <= end.isoformat()]
    df = await AKShareAdapter()._call(
        ak.tool_trade_date_hist_sina, _max_attempts=1,
    )
    if df is None or df.empty:
        return []
    col = "trade_date" if "trade_date" in df.columns else df.columns[0]
    dates = sorted(str(v)[:10] for v in df[col])
    _cache[key] = {"ts": _time.time(), "facts": dates}
    return [d for d in dates if d <= end.isoformat()]


async def fetch_market_valuation() -> dict:
    """全 A 估值（乐咕 stock_a_all_pb，单请求）

    **只取 PB 分位**：同源 PE 接口的分位列实测为 NaN（stock_a_ttm_lyr 的
    quantileInAllHistory 列全空），不可用——不拿 NaN 当 0 分位展示。
    """
    import akshare as ak
    from backend.data_sources.akshare_adapter import AKShareAdapter

    df = await AKShareAdapter()._call(ak.stock_a_all_pb, _max_attempts=1)
    if df is None or df.empty:
        return {"date": None, "pb": None, "pb_pct_all": None, "pb_pct_10y": None}
    r = df.iloc[-1]
    return {
        "date": str(r.get("date", ""))[:10],
        "pb": _to_num(r.get("middlePB")),
        "pb_pct_all": _pct01(_to_num(r.get("quantileInAllHistoryMiddlePB"))),
        "pb_pct_10y": _pct01(_to_num(r.get("quantileInRecent10YearsMiddlePB"))),
    }


def _to_num(v) -> Optional[float]:
    """任意值 → float；NaN/空/非数 → None"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return f


def _pct01(v: Optional[float]) -> Optional[float]:
    """0~1 分位 → 0~100%；None 透传"""
    return None if v is None else round(v * 100.0, 1)


# ── 基金池层（本模块与外部周报的核心差异）──────────────────────────

async def fetch_pool_weekly(db, end: date) -> list[dict]:
    """池内活跃基金本周表现（每基金 1 请求，走 get_fund_data 主备降级链）

    period=15 足够覆盖"上周最后交易日 → 本周最后交易日"（含长假余量）。
    单只失败记 error 不中断（榜单里标注"数据不可用"而不是消失）。
    """
    from sqlalchemy import select as _select

    from backend.data_sources.akshare_adapter import AKShareAdapter
    from backend.models.fund import Fund

    funds = (await db.execute(
        _select(Fund).where(Fund.status == "active")
    )).scalars().all()
    adapter = AKShareAdapter()
    out: list[dict] = []
    for f in funds:
        row = {"code": f.code, "name": f.name or f.code, "weekly_pct": None,
               "last_date": None, "error": None}
        try:
            fd = await adapter.get_fund_data(f.code, period=15, fund_type=f.fund_type)
            s = weekly_series(
                [str(d)[:10] for d in (fd.date_history or [])],
                list(fd.close_history or []), end,
            )
            row["weekly_pct"] = s["weekly_pct"]
            row["last_date"] = s["last_date"]
            if s["weekly_pct"] is None:
                row["error"] = "净值序列不足以计算周涨跌"
        except Exception as e:
            row["error"] = f"{type(e).__name__}"
        out.append(row)
    out.sort(key=lambda r: (r["weekly_pct"] is None,
                            -(r["weekly_pct"] or 0.0)))
    return out


def map_sectors_to_pool(
    funds: list[dict], sector_rows: list[dict],
) -> list[dict]:
    """赛道-基金映射：本周强/弱赛道 × 池内基金暴露 → 谁吃到、谁踏空

    纯函数（可单测）。匹配规则：赛道名与行业名做**子串双向包含**
    （如赛道"半导体设备材料" ⊃ 行业"半导体设备"；概念类赛道如
    "光模块/CPO"在行业榜无对应则不匹配——如实不映射，不硬凑）。
    只做数据映射不下判断：输出的是"暴露了哪些强/弱行业"，不是买卖建议。
    """
    if not sector_rows:
        return []
    ranked = [r for r in sector_rows if r.get("pct") is not None]
    if len(ranked) < 3:
        return []
    cut = max(1, len(ranked) // 5)  # 前/后 20%
    strong = ranked[:cut]
    weak = ranked[-cut:]

    fund_sector: dict[str, list[tuple[str, float]]] = {}
    for f in funds:
        hits: list[tuple[str, float]] = []
        for label, _n, pct in f.get("exposure") or []:
            for grp, tag in ((strong, "强"), (weak, "弱")):
                for s in grp:
                    n = s["name"]
                    if n and (n in label or label in n):
                        hits.append((n, pct, tag, s["pct"]))
        fund_sector[f["code"]] = hits

    out: list[dict] = []
    for f in funds:
        hits = fund_sector.get(f["code"]) or []
        if not hits:
            continue
        # 同一基金同一行业可能被多条赛道命中，按行业去重取最大暴露占比
        best: dict[str, tuple] = {}
        for n, pct, tag, spct in hits:
            if n not in best or pct > best[n][1]:
                best[n] = (tag, pct, spct)
        out.append({
            "code": f["code"], "name": f["name"],
            "fund_weekly_pct": f.get("weekly_pct"),
            "sectors": [{"name": n, "side": t, "exposure_pct": round(p, 1),
                         "sector_pct": sp} for n, (t, p, sp) in best.items()],
        })
    # 强赛道暴露多的基金排前（同分按基金自身周涨跌）
    out.sort(key=lambda r: (
        -sum(1 for s in r["sectors"] if s["side"] == "强"),
        -(r["fund_weekly_pct"] or -999.0),
    ))
    return out


# ── 组装与缓存 ───────────────────────────────────────────────────────

_CACHE_TTL = 3600.0
_cache: dict = {}  # key = end_date 的 isoformat → {"ts", "facts"}


async def collect_facts(
    db, end: Optional[date] = None, force: bool = False,
    with_policy: bool = False,
) -> dict:
    """组装一份周度事实（事实层唯一入口）

    市场层采集器 + 基金池层；任一采集器失败对应块降级为空并标注，
    其余块照常产出。上游预算（默认）：指数 5 + 板块 2 + 资金流 1 + 涨停 1~2 +
    交易日历 1 + 估值 1 + 池内每基金 1（走已有主备降级链）。

    with_policy=True 时额外采集新闻联播政策信号（本周每天 1 请求，≤7）——
    默认关闭：防封约束下不做"用不上也发"的请求，需要时由入口按开关打开。
    """
    import time as _time

    end = end or date.today()
    key = end.isoformat() + ("|p" if with_policy else "")
    now = _time.time()
    if not force:
        hit = _cache.get(key)
        if hit and now - hit["ts"] < _CACHE_TTL:
            return hit["facts"]

    from sqlalchemy import select as _select

    from backend.models.fund import Fund

    # 市场层：并行发起（受 adapter 全局信号量约束，不会打满上游）
    indices = await _safe("indices", lambda: fetch_indices(end), [])
    sectors = await _safe("sectors", lambda: fetch_sector_rank(),
                          {"rows": [], "source_note": "板块排行不可用"})
    flow = await _safe("fund_flow", lambda: fetch_market_fund_flow(end),
                       {"days": [], "weekly_total": None})
    sentiment = await _safe("sentiment", lambda: fetch_sentiment(end),
                            {"limit_up_count": None, "note": "情绪数据不可用"})
    valuation = await _safe("valuation", lambda: fetch_market_valuation(),
                            {"pb_pct_all": None})
    em_sectors = await _safe("em_sectors", lambda: fetch_sector_snapshot(),
                             {"rows": [], "source_note": "东财板块快照不可用"})
    policy = None
    if with_policy:
        policy = await _safe("policy", lambda: fetch_policy_signals(end),
                             {"items": [], "note": "政策信号不可用"})

    # 基金池层：周榜 + 暴露解析（赛道映射是纯函数）
    pool = await _safe("pool_weekly", lambda: fetch_pool_weekly(db, end), [])
    funds_rows = (await db.execute(
        _select(Fund.code, Fund.exposure_tags).where(Fund.status == "active")
    )).all()
    expo_by_code = {c: parse_exposure(e) for c, e in funds_rows}
    for r in pool:
        r["exposure"] = expo_by_code.get(r["code"], [])

    sec_rows = sectors.get("rows") or []
    pool_top, pool_bottom = pool_ranking(pool)
    facts = {
        # week_end 必须是纯日期：缓存键 key 带 "|p" 后缀，
        # 曾把历史落库的周键污染成 "2026-11-29|p"（同一周存成两条）
        "week_end": end.isoformat(),
        "week_range": [_d.isoformat() for _d in week_window(end)],
        "generated_at": None,  # 由入口填（北京时间）
        "indices": indices,
        "sectors": {
            "top": sec_rows[:RANK_TOP_N],
            "bottom": list(reversed(sec_rows[-RANK_TOP_N:])) if sec_rows else [],
            "all_up": bool(sec_rows) and all(r["pct"] > 0 for r in sec_rows),
            "count": len(sec_rows),
            "source_note": sectors.get("source_note", ""),
        },
        "em_sectors": {
            "top": (em_sectors.get("rows") or [])[:RANK_TOP_N],
            "bottom": list(reversed((em_sectors.get("rows") or [])[-RANK_TOP_N:]))
            if em_sectors.get("rows") else [],
            "count": len(em_sectors.get("rows") or []),
            "all_up": bool(em_sectors.get("rows")) and all(
                r["pct"] > 0 for r in em_sectors["rows"]),
            "source_note": em_sectors.get("source_note", ""),
        },
        "fund_flow": flow,
        "sentiment": sentiment,
        "valuation": valuation,
        "policy": policy,   # None = 未启用采集（区别于采集后为空列表）
        "pool": {
            "top": pool_top,
            "bottom": pool_bottom,
            "count": len(pool),
            "unavailable": sum(1 for r in pool if r["weekly_pct"] is None),
        },
        "sector_map": map_sectors_to_pool(
            [{"code": r["code"], "name": r["name"],
              "weekly_pct": r["weekly_pct"], "exposure": r["exposure"]}
             for r in pool],
            sec_rows,
        )[:12],
    }
    _cache[key] = {"ts": now, "facts": facts}
    return facts


def reset_cache() -> None:
    _cache.clear()


# ── P1：政策信号（新闻联播标题，事实层延伸）──────────────────────────

# 资本市场相关关键词：命中即视为"本周有政策信号"，只做**标题级事实摘录**，
# 不解读、不推断政策含义（解读交给叙事层并受数字回查约束）。
POLICY_KEYWORDS: tuple[str, ...] = (
    "国务院常务会议", "资本市场", "证监会", "央行", "人民银行", "降准", "降息",
    "货币政策", "财政政策", "金融", "股市", "汇金", "平准基金", "印花税",
    "中长期资金", "投融资", "逆周期", "中央经济工作会议", "政治局会议",
    "国务院", "国家金融监督管理总局", "金融监管总局", "发改委", "设备更新",
)

# 标题噪声词：命中则剔除（"金融"会带出大量无关的地域/人物新闻）
POLICY_NOISE: tuple[str, ...] = (
    "慰问", "会见", "致辞", "访问", "抵达", "出访", "电贺", "唁电", "贺电",
    "文艺", "晚会", "演出", "展览", "文化节", "艺术",
)


def filter_policy_titles(titles: list[dict]) -> list[dict]:
    """新闻联播标题 → 资本市场相关政策信号（纯函数，可单测）

    titles: [{date, title}]。规则：标题含任一 POLICY_KEYWORDS 且不含噪声词。
    返回按日期升序；同标题跨日重复只留首条。
    """
    out: list[dict] = []
    seen: set[str] = set()
    for t in sorted(titles, key=lambda x: x.get("date", "")):
        title = str(t.get("title") or "").strip()
        if not title or title in seen:
            continue
        if any(n in title for n in POLICY_NOISE):
            continue
        if any(k in title for k in POLICY_KEYWORDS):
            seen.add(title)
            out.append({"date": t.get("date"), "title": title})
    return out


async def fetch_policy_signals(end: date) -> dict:
    """本周新闻联播里的资本市场政策信号（每天 1 请求，最多 5 个交易日 + 周末）

    上游预算：本周自然周内每天各 1 请求（≤7）。失败的天跳过，不重试。
    """
    import akshare as ak
    from backend.data_sources.akshare_adapter import AKShareAdapter

    adapter = AKShareAdapter()
    monday, sunday = week_window(end)
    lo, hi = monday.isoformat(), end.isoformat()
    titles: list[dict] = []
    failed_days: list[str] = []
    cur = monday
    while cur <= sunday and cur.isoformat() <= hi:
        compact = cur.strftime("%Y%m%d")
        try:
            df = await adapter._call(ak.news_cctv, date=compact, _max_attempts=1)
        except Exception as e:
            failed_days.append(cur.isoformat())
            logger.warning(f"新闻联播 {compact} 取数失败: {type(e).__name__}")
            cur += timedelta(days=1)
            continue
        if df is not None and not df.empty:
            col = "title" if "title" in df.columns else df.columns[0]
            for v in df[col]:
                titles.append({"date": cur.isoformat(), "title": str(v)})
        cur += timedelta(days=1)
    picked = filter_policy_titles(titles)
    return {
        "items": picked,
        "scanned_titles": len(titles),
        "failed_days": failed_days,
        "note": (
            "新闻联播标题级摘录（含关键词匹配，未做内容解读）；"
            "标题在并不等于政策落地，需以官方原文为准"
        ),
    }


# ── P2：周度 facts 历史落库 ─────────────────────────────────────────
#
# 复用项目通用 KV 缓存（fund_cache_service.get/set_cached_json）：一个键存
# {week_end: 精简 facts} 的字典，与现有 extended_detail 的用法同构，
# 不新建表。落库的是精简版（指数周涨跌/板块榜/资金流累计/情绪/估值/池内榜），
# 不含逐日明细——每周几 KB。
#
# 用途：有了历史才能回答"上一次 PB 分位在这个位置是哪周、之后怎样"这类问题；
# 也是后续做周度观点回看的数据基础。只存事实，不存 LLM 叙事（叙事有编造风险，
# 且可由 facts 重新生成）。

WEEKLY_FACTS_KEY = "weekly_facts"
WEEKLY_FACTS_MAX_WEEKS = 260   # 5 年，防止无限增长

_SLIM_POOL_N = 10


def slim_facts_for_storage(facts: dict) -> dict:
    """facts → 落库精简版（纯函数；去掉逐日明细与大数组）"""
    def top(rows, n=_SLIM_POOL_N):
        return [
            {k: r.get(k) for k in ("name", "code", "pct", "weekly_pct") if k in r}
            for r in (rows or [])[:n]
        ]
    flow = facts.get("fund_flow") or {}
    return {
        "week_end": facts.get("week_end"),
        "indices": [
            {"name": i.get("name"), "weekly_pct": i.get("weekly_pct"),
             "last_close": i.get("last_close")}
            for i in facts.get("indices") or []
        ],
        "sectors": {
            "top": top((facts.get("sectors") or {}).get("top"), 5),
            "bottom": top((facts.get("sectors") or {}).get("bottom"), 5),
            "count": (facts.get("sectors") or {}).get("count"),
        },
        "fund_flow": {
            "weekly_total": flow.get("weekly_total"),
            "weekly_by_tier": flow.get("weekly_by_tier"),
        },
        "sentiment": {
            k: (facts.get("sentiment") or {}).get(k)
            for k in ("date", "limit_up_count", "prev_limit_up_avg_pct")
        },
        "valuation": facts.get("valuation"),
        "pool": {
            "top": top((facts.get("pool") or {}).get("top")),
            "bottom": top((facts.get("pool") or {}).get("bottom")),
            "count": (facts.get("pool") or {}).get("count"),
        },
    }


async def save_weekly_facts(db, facts: dict) -> dict:
    """把本周精简 facts 并入历史（同 week_end 覆盖）→ {weeks, saved_week}"""
    from backend.services.fund_cache_service import get_cached_json, set_cached_json

    week_end = facts.get("week_end")
    if not week_end:
        return {"weeks": 0, "saved_week": None}
    # 归档键一律归到所在周的周日：传进来的 end 可能是生成当天，甚至是调用方
    # 随手指定的日期，不归一的话同一周会在历史里存成多条（NAS 实测：
    # 12-05≡12-06、12-12≡12-13 各存了两份）
    try:
        key = filed_week_end(date.fromisoformat(str(week_end))).isoformat()
    except ValueError:
        return {"weeks": 0, "saved_week": None}
    history, _ = await get_cached_json(db, WEEKLY_FACTS_KEY)
    if not isinstance(history, dict):
        history = {}
    history[key] = {**slim_facts_for_storage(facts), "week_end": key}
    # 超上上限时丢最旧的几周（键是 ISO 日期，字典序即时间序）
    if len(history) > WEEKLY_FACTS_MAX_WEEKS:
        for k in sorted(history)[: len(history) - WEEKLY_FACTS_MAX_WEEKS]:
            history.pop(k, None)
    await set_cached_json(db, WEEKLY_FACTS_KEY, history)
    return {"weeks": len(history), "saved_week": key}


async def load_weekly_history(db, limit: int = 12) -> list[dict]:
    """读最近 N 周的精简 facts（时间升序，旧→新）"""
    from backend.services.fund_cache_service import get_cached_json

    history, _ = await get_cached_json(db, WEEKLY_FACTS_KEY)
    if not isinstance(history, dict) or not history:
        return []
    keys = sorted(history)[-limit:]
    return [history[k] for k in keys]


def valuation_history_note(history: list[dict]) -> Optional[dict]:
    """历史上与本周 PB 分位最接近的一周（纯函数）

    只找"分位最接近"并如实报出对方当时的上证指数与周涨跌——
    不推断"之后怎样"（样本少时那就是对噪声做回测）。样本 < 4 周不出结论。
    """
    if len(history) < 4:
        return None
    cur = history[-1]
    cur_pb = (cur.get("valuation") or {}).get("pb_pct_all")
    if cur_pb is None:
        return None
    prior = [h for h in history[:-1]
             if (h.get("valuation") or {}).get("pb_pct_all") is not None]
    if not prior:
        return None
    nearest = min(prior, key=lambda h: abs(
        (h["valuation"]["pb_pct_all"]) - cur_pb))
    return {
        "week_end": nearest.get("week_end"),
        "pb_pct_all": nearest["valuation"]["pb_pct_all"],
        "hs300_weekly_pct": next(
            (i.get("weekly_pct") for i in nearest.get("indices") or []
             if i.get("name") == "沪深300"), None),
        "sample_weeks": len(history) - 1,
    }


# -- P3: auto config (same system_config pattern as auto_backtest) -------------
# Keys live in system_config; enabled defaults to False so that upgrading never
# starts firing requests or LLM calls on its own.
WEEKLY_CFG_ENABLED = "weekly_report_enabled"
WEEKLY_CFG_TIME = "weekly_report_time"          # "HH:MM", Beijing time, Saturday
WEEKLY_CFG_POLICY = "weekly_report_policy"
WEEKLY_CFG_NARRATE = "weekly_report_narrate"
WEEKLY_CFG_CALENDAR = "weekly_report_calendar"
WEEKLY_CFG_SAVE = "weekly_report_save"
WEEKLY_DEFAULT_TIME = "09:00"


def _cfg_flag(kv: dict, key: str) -> bool:
    raw = (kv.get(key) or "").strip().lower()
    return raw in ("true", "1", "yes")


def parse_weekly_time(raw) -> tuple[int, int]:
    """'HH:MM' -> (hour, minute); anything else falls back to the default.

    Raises nothing: a hand-edited config value must not stop the scheduler from
    registering the job.
    """
    text = str(raw or "").strip()
    try:
        hh_s, mm_s = text.split(":")
        hh, mm = int(hh_s), int(mm_s)
    except ValueError:
        return 9, 0
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return 9, 0
    return hh, mm


async def get_weekly_config(db) -> dict:
    from sqlalchemy import select

    from backend.models.system_config import SystemConfig

    rows = (await db.execute(select(SystemConfig))).scalars().all()
    kv = {r.config_key: (r.config_value or "") for r in rows}
    hh, mm = parse_weekly_time(kv.get(WEEKLY_CFG_TIME))
    return {
        "enabled": _cfg_flag(kv, WEEKLY_CFG_ENABLED),
        "time": f"{hh:02d}:{mm:02d}",
        "policy": _cfg_flag(kv, WEEKLY_CFG_POLICY),
        "narrate": _cfg_flag(kv, WEEKLY_CFG_NARRATE),
        "calendar": _cfg_flag(kv, WEEKLY_CFG_CALENDAR),
        "save": _cfg_flag(kv, WEEKLY_CFG_SAVE),
        "day": "sat",
    }


async def save_weekly_config(db, changes: dict) -> dict:
    """Write only the keys present in `changes`; unknown keys are ignored.

    Each change is validated by type so a malformed body cannot store a value
    the scheduler later chokes on.
    """
    from sqlalchemy import select

    from backend.models.system_config import SystemConfig
    from backend.utils.timezone import now_beijing

    flags = {
        WEEKLY_CFG_ENABLED: "enabled",
        WEEKLY_CFG_POLICY: "policy",
        WEEKLY_CFG_NARRATE: "narrate",
        WEEKLY_CFG_CALENDAR: "calendar",
        WEEKLY_CFG_SAVE: "save",
    }
    updates: dict[str, str] = {}
    for key, field_name in flags.items():
        if field_name in changes and isinstance(changes[field_name], bool):
            updates[key] = str(changes[field_name]).lower()
    if isinstance(changes.get("time"), str):
        hh, mm = parse_weekly_time(changes["time"])
        updates[WEEKLY_CFG_TIME] = f"{hh:02d}:{mm:02d}"
    if not updates:
        return await get_weekly_config(db)

    rows = (await db.execute(
        select(SystemConfig).where(SystemConfig.config_key.in_(list(updates)))
    )).scalars().all()
    existing = {r.config_key: r for r in rows}
    now = now_beijing()
    for key, value in updates.items():
        row = existing.get(key)
        if row is not None:
            row.config_value = value
            row.updated_at = now
        else:
            db.add(SystemConfig(
                config_key=key, config_value=value,
                description="weekly report scheduler", updated_at=now,
            ))
    await db.commit()
    return await get_weekly_config(db)


async def run_weekly_job(
    db, with_policy: bool, with_narrate: bool, with_calendar: bool,
    do_save: bool, end=None,
) -> dict:
    """One scheduled run: collect, optionally narrate/calendar/save, keep the HTML.

    Returns a summary dict for logging and the "last run" endpoint. Every
    optional step is isolated: a failure there must not discard facts that were
    already collected (those cost real upstream requests).
    """
    from datetime import date as _date

    from backend.services.weekly_calendar import build_calendar, release_events
    from backend.services.weekly_narrative import narrate
    from backend.services.weekly_report_render import render_html

    end = end or _date.today()
    out: dict = {"week_end": end.isoformat(), "errors": []}
    try:
        facts = await collect_facts(
            db, end=end, force=True, with_policy=with_policy,
        )
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"collect: {type(e).__name__}")
        return out

    calendar = None
    if with_calendar:
        try:
            from datetime import timedelta as _td

            rel = await release_events(end + _td(days=1), end + _td(days=7))
            calendar = build_calendar(end, release=rel)
        except Exception as e:  # noqa: BLE001
            out["errors"].append(f"calendar: {type(e).__name__}")

    narrative = None
    if with_narrate:
        narrative = await narrate(db, facts)
        if narrative.get("error"):
            out["errors"].append(f"narrate: {narrative['error']}")

    saved = None
    if do_save:
        try:
            saved = await save_weekly_facts(db, facts)
            hist = await load_weekly_history(db, limit=60)
            facts["similar_week"] = valuation_history_note(hist)
        except Exception as e:  # noqa: BLE001
            out["errors"].append(f"save: {type(e).__name__}")

    from backend.utils.timezone import now_beijing
    facts = {**facts, "generated_at": now_beijing().strftime("%Y-%m-%d %H:%M:%S")}
    out["facts"] = facts
    out["narrative"] = narrative
    out["calendar"] = calendar
    out["saved"] = saved
    out["pool_count"] = (facts.get("pool") or {}).get("count")
    out["pool_unavailable"] = (facts.get("pool") or {}).get("unavailable")
    try:
        out["html"] = render_html(facts, narrative, calendar)
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"render: {type(e).__name__}")
    return out
