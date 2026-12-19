"""周度复盘 — 事实层（2026-11-29）

定位：把"周报"做成**与自选基金池相关联**的周度复盘，
而不是泛泛的市场资讯。与外部周报样例相比的三处差异：

1. **事实层 / 叙事层严格分离**：本模块只产出确定性事实 `facts`
   （每个数字带来源与日期），可单测、可回查；LLM 叙事在 P1 层，
   且输出后做数字回查——LLM 写的数字必须出现在 facts 里。
2. **落到基金池**：指数/板块之外，核心是「池内基金本周表现」（全部持仓 +
   整体涨跌家数 / 等权平均 / 相对基准）与「赛道-基金映射」（本周强赛道
   我池里谁吃到了、谁踏空）。
3. **不荐方向**：外部周报的"下周配置方向"是实质荐股、依据链最弱，
   这里砍掉——只做纯数据映射，不下判断。

上游预算（防封约束）：指数 7 + 美股 3 + 行业 1 + 成交额 ≤10 + 利率汇率 2 +
涨停 2 + 交易日历 1 + 估值 1 + 池内每基金 1（走 get_fund_data 主备降级链）。
全部走 AKShareAdapter._call（全局信号量 + 限连类错误不重试），类级缓存 1h。
"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

logger = logging.getLogger(__name__)

# 主要指数（stock_zh_index_daily 的 symbol）——收盘点位自算周涨跌。
# 中证 500 / 1000 用来看"中小盘 vs 大盘"的风格，外部周报只给前 5 个。
INDEX_LIST: list[tuple[str, str]] = [
    ("上证综指", "sh000001"),
    ("深证成指", "sz399001"),
    ("沪深300", "sh000300"),
    ("中证500", "sh000905"),
    ("中证1000", "sh000852"),
    ("创业板指", "sz399006"),
    ("科创50", "sh000688"),
]

# 美股三大指数（index_us_stock_sina 的 symbol）
US_INDEX_LIST: list[tuple[str, str]] = [
    ("纳斯达克", ".IXIC"),
    ("标普500", ".INX"),
    ("道琼斯", ".DJI"),
]

# 周涨跌榜取前/后 N 名
RANK_TOP_N = 8
# 行业主力净流入榜取前/后 N 名
FLOW_TOP_N = 6

# 名称 / 标签命中即视为主要投海外（下周日历据此标注"关联持仓"）。
# 不收"港股"：池内不少 A 股基金带着"含港股"标签（只是可以通过港股通买一点
# 港股），把它们算成海外持仓会让"关联"名单失真（2026-12-12 实测 9 只里 4 只
# 是这种）。
OVERSEAS_HINTS: tuple[str, ...] = (
    "QDII", "海外", "美股", "美元", "纳斯达克", "标普", "道琼斯",
    "恒生", "亚洲", "全球", "互认",
)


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


async def fetch_us_indices(end: date) -> list[dict]:
    """美股三大指数周涨跌（index_us_stock_sina，每指数 1 请求）

    池内有美股 / 海外 QDII，纳指与标普的周表现是它们净值波动的外部背景。
    周五美股收盘在北京时间周六早上，周六生成时本周数据已完整。
    """
    import akshare as ak
    from backend.data_sources.akshare_adapter import AKShareAdapter

    adapter = AKShareAdapter()
    out: list[dict] = []
    for name, symbol in US_INDEX_LIST:
        try:
            df = await adapter._call(ak.index_us_stock_sina, symbol=symbol, _max_attempts=1)
            out.append({"name": name, "symbol": symbol, **weekly_series(
                df["date"].astype(str).tolist(), df["close"].astype(float).tolist(), end)})
        except Exception as e:
            logger.warning(f"美股指数 {name} 取数失败: {type(e).__name__}: {str(e)[:80]}")
            out.append({"name": name, "symbol": symbol, "weekly_pct": None, "daily": []})
    return out


def _series_change(df, date_col: str, val_col: str, monday: date, end: date,
                   transform=lambda v: v, chg: str = "bp") -> Optional[dict]:
    """日线序列 → 本周最后值 vs 上周最后值（纯函数，可单测）

    transform 把原始值换算成展示单位（如中间价 ÷100）；chg="bp" 时变动按
    基点计（国债收益率），"pct" 按百分比计（汇率）。缺上周的值时只报现值。
    """
    pairs: list[tuple[date, float]] = []
    for _, r in df.iterrows():
        raw_d = str(r.get(date_col, ""))[:10]
        v = _to_num(r.get(val_col))
        if v is None:
            continue
        try:
            pairs.append((date.fromisoformat(raw_d), transform(v)))
        except ValueError:
            continue
    pairs.sort(key=lambda p: p[0])
    cur_pts = [p for p in pairs if p[0] <= end]
    if not cur_pts:
        return None
    cur_d, cur_v = cur_pts[-1]
    out = {"date": cur_d.isoformat(), "value": round(cur_v, 4)}
    prev_pts = [p for p in pairs if p[0] < monday]
    if prev_pts:
        pv = prev_pts[-1][1]
        out["prev_value"] = round(pv, 4)
        out["chg"] = (round((cur_v - pv) * 100, 1) if chg == "bp"
                      else pct_change(pv, cur_v))
    return out


async def fetch_macro(end: date) -> dict:
    """利率与汇率：中 / 美 10 年期国债收益率、美元兑人民币（共 2 请求）

    国债是格雷厄姆指数的分母、也是成长股估值的锚；汇率直接进 QDII 的
    人民币净值。两个来源互不影响：任一失败只让对应键为 None。
    """
    import akshare as ak
    from backend.data_sources.akshare_adapter import AKShareAdapter

    monday, _ = week_window(end)
    lo = (monday - timedelta(days=30)).strftime("%Y%m%d")
    adapter = AKShareAdapter()
    out: dict = {"cn10y": None, "us10y": None, "usdcny": None}
    try:
        df = await adapter._call(ak.bond_zh_us_rate, start_date=lo, _max_attempts=1)
        for key, col in (("cn10y", "中国国债收益率10年"), ("us10y", "美国国债收益率10年")):
            out[key] = _series_change(df, "日期", col, monday, end)
    except Exception as e:
        logger.warning(f"国债收益率取数失败: {type(e).__name__}: {str(e)[:80]}")
    try:
        df = await adapter._call(
            ak.currency_boc_sina, symbol="美元", start_date=lo,
            end_date=end.strftime("%Y%m%d"), _max_attempts=1)
        # 央行中间价是「每 100 美元的人民币牌价」→ 换算成 1 美元
        out["usdcny"] = _series_change(df, "日期", "央行中间价", monday, end,
                                       transform=lambda v: v / 100.0, chg="pct")
    except Exception as e:
        logger.warning(f"美元中间价取数失败: {type(e).__name__}: {str(e)[:80]}")
    return out


async def fetch_turnover(end: date, prev_avg: Optional[float] = None) -> dict:
    """两市成交额：本周逐日、合计、日均，以及相对上周的缩量 / 放量（%）

    口径 = 上证所股票成交金额 + 深交所股票成交金额（交易所官方日报，各
    1 请求 / 日）。外部周报用指数日线（上证综指 + 深证成指）的成交额来算，
    2026-12-11 那期两种算法的结果基本一致（日均都是 1.59 万亿、缩量约 18%，
    逐日相差不到 0.01 万亿）——互为印证；这里用交易所日报，口径写得清楚，
    也不依赖指数行情接口。

    请求上限：本周 5 个交易日 × 2 = 10。上周的日均优先用调用方传入的
    prev_avg（来自周度历史，零请求），没有才回补上周的 10 个请求。
    """
    import akshare as ak
    from backend.data_sources.akshare_adapter import AKShareAdapter

    monday, _ = week_window(end)
    adapter = AKShareAdapter()

    async def _day_total(d_iso: str) -> Optional[float]:
        compact = d_iso.replace("-", "")
        try:
            sse = await adapter._call(ak.stock_sse_deal_daily, date=compact, _max_attempts=1)
            szse = await adapter._call(ak.stock_szse_summary, date=compact, _max_attempts=1)
        except Exception as e:
            logger.warning(f"成交额 {d_iso} 取数失败: {type(e).__name__}")
            return None
        if sse is None or sse.empty or szse is None or szse.empty:
            return None
        try:
            # 上交所日报单位是亿元，深交所是元
            sse_amt = _to_num(sse[sse["单日情况"] == "成交金额"]["股票"].iloc[0])
            szse_amt = _to_num(szse[szse["证券类别"] == "股票"]["成交金额"].iloc[0])
        except (IndexError, KeyError):
            return None
        if sse_amt is None or szse_amt is None:
            return None
        return round(sse_amt + szse_amt / 1e8, 2)

    trade_dates = await _recent_trade_dates(end)
    lo = monday.isoformat()
    week_days = [d for d in trade_dates if lo <= d <= end.isoformat()][-5:]
    days: list[dict] = []
    for d in week_days:
        v = await _day_total(d)
        if v is not None:
            days.append({"date": d, "total_yi": v})
    if not days:
        return {"days": [], "week_total_yi": None, "avg_yi": None,
                "prev_avg_yi": prev_avg, "wow_pct": None}
    total = sum(r["total_yi"] for r in days)
    avg = round(total / len(days), 2)
    prev = prev_avg
    if prev is None:
        prev_vals: list[float] = []
        for d in [x for x in trade_dates if x < lo][-5:]:
            v = await _day_total(d)
            if v is not None:
                prev_vals.append(v)
        prev = round(sum(prev_vals) / len(prev_vals), 2) if prev_vals else None
    return {
        "days": days,
        "week_total_yi": round(total, 2),
        "avg_yi": avg,
        "prev_avg_yi": prev,
        "wow_pct": pct_change(prev, avg),
    }


def sector_summary(rows: list[dict], n: int = FLOW_TOP_N) -> dict:
    """全部行业行 → 涨跌家数与主力净流入排行（纯函数，可单测）

    净额单位：亿元（同花顺「净额」列原样）。net_total 是全部行业合计，即
    同花顺口径的全市场主力净流入——与东财 / 新闻稿口径数值不同，不可直接比。

    ⚠️ 口径陷阱（2026-12-13 用户反馈）：同花顺「净额」把每个行业里所有个股的
    主动买入/卖出**双边**累计，全 90 行业加总后量级明显大于东财/数据宝的
    「大单单边净额」。实测同一周：同花顺加总 -1127 亿 vs 数据宝 -112 亿，
    差近 10 倍——都是各自口径下的"对"数，但并列展示会让用户以为系统算错。
    net_total 保留供内部/测试，展示层不再当"全市场主力净流入"直接报绝对值。
    """
    pcts = [r["pct"] for r in rows if r.get("pct") is not None]
    flows = sorted((r for r in rows if r.get("net_flow") is not None),
                   key=lambda r: r["net_flow"], reverse=True)

    def _slim(src: list[dict]) -> list[dict]:
        return [{"name": r["name"], "net_flow": round(r["net_flow"], 2)} for r in src]

    return {
        "up_count": sum(1 for p in pcts if p > 0),
        "down_count": sum(1 for p in pcts if p < 0),
        "flow_top": _slim(flows[:n]),
        "flow_bottom": _slim(list(reversed(flows[-n:])) if len(flows) > n else []),
        "flow_in_count": sum(1 for r in flows if r["net_flow"] > 0),
        "flow_out_count": sum(1 for r in flows if r["net_flow"] < 0),
        "net_total": round(sum(r["net_flow"] for r in flows), 2) if flows else None,
        "flow_caliber": "同花顺行业净额口径（双边累计，量级大于东财/数据宝大单单边口径，"
                        "跨口径不可直接比较；行业间相对排行同口径可比）",
        "flow_count": len(flows),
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


async def _fetch_lhb_row(db) -> Optional[dict]:
    """周报用的龙虎榜一行（零上游请求：只读 KV；当天没数据时尝试补一次）

    返回 {"trade_date", ...build_day 字段, "line"}；没有数据返回 None
    （整行不出现，不写"暂无"）。
    """
    from backend.services import dragon_tiger_service as lhb

    try:
        await lhb.refresh(db)          # 幂等：只补最近 10 个交易日里缺的
    except Exception as e:  # noqa: BLE001 - 补数失败不影响读旧数据
        logger.debug("周报补龙虎榜失败: %s: %s", type(e).__name__, str(e)[:80])
    payload = await lhb.get_series(db, days_n=1)
    latest = payload.get("latest")
    if not latest or latest.get("status") != "ok":
        return None
    line = lhb.sentiment_line(latest)
    if not line:
        return None
    return {**latest, "line": line}


async def _fetch_breadth_rows(db) -> Optional[dict]:
    """周报用的市场宽度三行（零上游请求：只读本地 DuckDB 面板）

    返回 {"breadth": [...], "indexes": [...], "lines": [...]}；没有数据返回 None。
    """
    from backend.services import market_breadth_service as svc

    try:
        breadth = await asyncio.to_thread(svc.read_breadth, 30)
        indexes = await asyncio.to_thread(svc.read_indexes, 30)
    except Exception as e:  # noqa: BLE001 - duckdb 未装 / 库损坏按无数据处理
        logger.debug("周报读市场宽度失败: %s: %s", type(e).__name__, str(e)[:80])
        return None
    lines = svc.weekly_lines(indexes, breadth)
    if not lines:
        return None
    return {"breadth": breadth, "indexes": indexes, "lines": lines}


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


def pool_stats(rows: list[dict], bench_pct: Optional[float] = None) -> dict:
    """池内周度整体表现（纯函数，可单测）

    等权平均 = 各基金周涨跌的简单平均（不看仓位）；excess = 等权平均 −
    基准周涨跌（百分点）。算不出周涨跌的基金不进任何统计，只计入 unavailable
    ——报告此前只列前后 8 名，回答不了"池子整体跑没跑赢基准"。
    """
    import statistics

    pcts = [r["weekly_pct"] for r in rows if r.get("weekly_pct") is not None]
    n = len(pcts)
    out = {
        "total": len(rows), "n": n, "unavailable": len(rows) - n,
        "up": sum(1 for p in pcts if p > 0),
        "down": sum(1 for p in pcts if p < 0),
        "flat": sum(1 for p in pcts if p == 0),
        "avg": round(sum(pcts) / n, 2) if n else None,
        "median": round(statistics.median(pcts), 2) if n else None,
        "bench": bench_pct,
        "excess": None,
    }
    if n and bench_pct is not None:
        out["excess"] = round(out["avg"] - bench_pct, 2)
    return out


async def fetch_pool_signals(db) -> dict[str, dict]:
    """池内每只基金最近一次分析的信号（库内数据，零上游请求）

    每只基金只取最新一条。analysis_date 原样带出——池内各基金的分析频率
    不同，有的可能停在几周前，渲染时必须把日期显示出来。
    """
    from sqlalchemy import func as _func, select as _select

    from backend.models.analysis_result import AnalysisResult
    from backend.models.fund import Fund

    latest = _select(
        AnalysisResult.fund_id, AnalysisResult.analysis_date,
        AnalysisResult.signal_direction, AnalysisResult.equity_ratio,
    ).where(AnalysisResult.id.in_(
        _select(_func.max(AnalysisResult.id)).group_by(AnalysisResult.fund_id)))
    by_fund = {r.fund_id: r for r in (await db.execute(latest)).all()}
    funds = (await db.execute(
        _select(Fund.id, Fund.code).where(Fund.status == "active")
    )).all()
    out: dict[str, dict] = {}
    for f in funds:
        r = by_fund.get(f.id)
        if r is None:
            continue
        out[f.code] = {
            "direction": r.signal_direction,
            "equity_ratio": r.equity_ratio,
            "date": r.analysis_date.isoformat() if r.analysis_date else None,
        }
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

    fund_sector: dict[str, list[tuple]] = {}
    for f in funds:
        # 同一条赛道标签可能命中好几个同名的行业（"家电" ⊂ 小家电 / 黑色家电 /
        # 白色家电）。暴露占比只有一份，不能每个行业都记一次——每条标签每一侧
        # 只留波动最大的那个行业
        by_label: dict[tuple[str, str], tuple] = {}
        for label, _n, pct in f.get("exposure") or []:
            for grp, tag in ((strong, "强"), (weak, "弱")):
                for s in grp:
                    n = s["name"]
                    if n and (n in label or label in n):
                        key = (label, tag)
                        if key not in by_label or abs(s["pct"]) > abs(by_label[key][3]):
                            by_label[key] = (n, pct, tag, s["pct"])
        fund_sector[f["code"]] = list(by_label.values())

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

    市场层采集器 + 基金池层；任一采集器失败对应块降级为空（或 None）并记
    warning，其余块照常产出。with_policy=True 时额外采集新闻联播标题
    （本周每天 1 请求，≤7）——默认关闭：防封约束下不做"用不上也发"的请求。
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

    # 上周的日均成交额：有周度历史就零请求拿到，省掉回补上周的 10 个请求
    prev_avg = None
    try:
        last_key = (filed_week_end(end) - timedelta(days=7)).isoformat()
        for h in await load_weekly_history(db, limit=6):
            if h.get("week_end") == last_key:
                prev_avg = (h.get("turnover") or {}).get("avg_yi")
    except Exception as e:  # noqa: BLE001 - 读不到历史只是多花几个请求
        logger.debug(f"读取上周成交额历史失败: {type(e).__name__}")

    indices = await _safe("indices", lambda: fetch_indices(end), [])
    bench = next((i.get("weekly_pct") for i in indices
                  if i.get("name") == "沪深300"), None)
    sectors = await _safe("sectors", lambda: fetch_sector_rank(),
                          {"rows": [], "source_note": "板块排行不可用"})
    us_indices = await _safe("us_indices", lambda: fetch_us_indices(end), [])
    macro = await _safe("macro", lambda: fetch_macro(end),
                        {"cn10y": None, "us10y": None, "usdcny": None})
    turnover = await _safe(
        "turnover", lambda: fetch_turnover(end, prev_avg),
        {"days": [], "week_total_yi": None, "avg_yi": None,
         "prev_avg_yi": prev_avg, "wow_pct": None})
    sentiment = await _safe("sentiment", lambda: fetch_sentiment(end),
                            {"limit_up_count": None, "note": "情绪数据不可用"})
    # 龙虎榜一行 + 市场宽度三行（2026-12-19，M1/M2）：只读本地缓存/面板，零上游请求；
    # 没有数据时整块不出现（不占位、不写"暂无"）
    lhb = await _safe("lhb", lambda: _fetch_lhb_row(db), None)
    breadth = await _safe("breadth", lambda: _fetch_breadth_rows(db), None)
    valuation = await _safe("valuation", lambda: fetch_market_valuation(),
                            {"pb_pct_all": None})
    policy = None
    if with_policy:
        policy = await _safe("policy", lambda: fetch_policy_signals(end),
                             {"items": [], "note": "政策信号不可用"})

    # 基金池层：周榜 + 信号 + 暴露解析（赛道映射是纯函数）
    pool = await _safe("pool_weekly", lambda: fetch_pool_weekly(db, end), [])
    signals = await _safe("pool_signals", lambda: fetch_pool_signals(db), {})
    funds_rows = (await db.execute(
        _select(Fund.code, Fund.name, Fund.tags, Fund.exposure_tags)
        .where(Fund.status == "active")
    )).all()
    expo_by_code = {c: parse_exposure(e) for c, _n, _t, e in funds_rows}
    overseas = [
        (n or c) for c, n, t, _e in funds_rows
        if any(h in (n or "") + (t or "") for h in OVERSEAS_HINTS)
    ]
    for r in pool:
        if r.get("weekly_pct") is not None and bench is not None:
            r["excess"] = round(r["weekly_pct"] - bench, 2)
        if r["code"] in signals:
            r["signal"] = signals[r["code"]]

    sec_rows = sectors.get("rows") or []
    pool_top, pool_bottom = pool_ranking(pool)
    facts = {
        # week_end 必须是纯日期：缓存键 key 带 "|p" 后缀，
        # 曾把历史落库的周键污染成 "2026-11-29|p"（同一周存成两条）
        "week_end": end.isoformat(),
        "week_range": [_d.isoformat() for _d in week_window(end)],
        "generated_at": None,  # 由入口填（北京时间）
        "indices": indices,
        "us_indices": us_indices,
        "macro": macro,
        "turnover": turnover,
        "sentiment": sentiment,
        # 龙虎榜：{"trade_date", ...build_day 字段, "line"} 或 None
        "lhb": lhb,
        # 市场宽度：{"breadth": [...], "indexes": [...], "lines": [...]} 或 None
        "breadth": breadth,
        "valuation": valuation,
        "policy": policy,   # None = 未启用采集（区别于采集后为空列表）
        "sectors": {
            "top": sec_rows[:RANK_TOP_N],
            "bottom": list(reversed(sec_rows[-RANK_TOP_N:])) if sec_rows else [],
            "all_up": bool(sec_rows) and all(r["pct"] > 0 for r in sec_rows),
            "count": len(sec_rows),
            "source_note": sectors.get("source_note", ""),
            **sector_summary(sec_rows),
        },
        "pool": {
            "rows": pool,
            "top": pool_top,
            "bottom": pool_bottom,
            "count": len(pool),
            "unavailable": sum(1 for r in pool if r["weekly_pct"] is None),
            "stats": pool_stats(pool, bench),
            "overseas": overseas,
        },
        "sector_map": map_sectors_to_pool(
            [{"code": r["code"], "name": r["name"],
              "weekly_pct": r["weekly_pct"],
              "exposure": expo_by_code.get(r["code"], [])}
             for r in pool],
            sec_rows,
        )[:12],
    }
    _cache[key] = {"ts": now, "facts": facts}
    return facts


def reset_cache() -> None:
    _cache.clear()


# ── P1：政策信号（新闻联播标题，事实层延伸）──────────────────────────

# 只做**标题级事实摘录**，不解读、不推断政策含义。关键词分两类：
# ① 宏观 / 资本市场：直接作用于整体估值与流动性的事件本身；
# ② 产业：与池内赛道相关的产业政策 / 行业新闻，命中时带上是哪个产业。
#
# 不要放裸的"国务院""金融""发改委"——任何一个国务院新闻办见面会都会命中
# （2026-12-06 那期把"最美医生代表见面会"当成了政策信号）。
POLICY_KEYWORDS: tuple[str, ...] = (
    "国务院常务会议", "中央经济工作会议", "政治局会议", "资本市场", "证监会",
    "央行", "人民银行", "降准", "降息", "货币政策", "财政政策", "股市",
    "汇金", "平准基金", "印花税", "中长期资金", "逆周期", "稳市",
    "国家金融监督管理总局", "金融监管总局", "设备更新", "以旧换新", "促消费",
)
POLICY_INDUSTRY_KEYWORDS: tuple[str, ...] = (
    "半导体", "芯片", "人工智能", "算力", "数字经济", "新能源", "锂电池",
    "光伏", "储能", "电力", "电网", "军工", "国防", "医药", "医疗", "创新药",
    "集采", "消费电子", "先进制造", "高端装备", "机器人", "低空经济", "黄金",
)

# 标题噪声词：命中则剔除。前两行是礼节性 / 文艺类新闻；第三行是同一事件
# 的衍生稿（评论员文章、学习心得、反响报道）——事件本身那一条已经收了。
POLICY_NOISE: tuple[str, ...] = (
    "慰问", "会见", "致辞", "访问", "抵达", "出访", "电贺", "唁电", "贺电",
    "文艺", "晚会", "演出", "展览", "文化节", "艺术",
    "见面会", "评论员文章", "热烈反响", "学习贯彻", "答记者问", "伟大历程",
)


def filter_policy_titles(titles: list[dict]) -> list[dict]:
    """新闻联播标题 → 政策信号（纯函数，可单测）

    titles: [{date, title}]。规则：不含噪声词，且命中宏观 / 资本市场关键词
    （kind="宏观/市场"）或产业关键词（kind="产业:半导体"）。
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
        kind = None
        if any(k in title for k in POLICY_KEYWORDS):
            kind = "宏观/市场"
        else:
            hit = next((k for k in POLICY_INDUSTRY_KEYWORDS if k in title), None)
            if hit:
                kind = f"产业:{hit}"
        if kind:
            seen.add(title)
            out.append({"date": t.get("date"), "title": title, "kind": kind})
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
        "note": "新闻联播标题摘录（关键词匹配，未做内容解读）",
    }


# ── P2：周度 facts 历史落库 ─────────────────────────────────────────
#
# 复用项目通用 KV 缓存（fund_cache_service.get/set_cached_json）：一个键存
# {week_end: 精简 facts} 的字典，与现有 extended_detail 的用法同构，
# 不新建表。落库的是精简版（指数周涨跌/板块榜与资金/成交额/情绪/估值/池内榜
# 与整体统计），不含逐日明细——每周几 KB。
#
# 用途：有了历史才能回答"上一次 PB 分位在这个位置是哪周、之后怎样"这类问题；
# 下周的成交额环比也从这里取上周的日均（省 10 个请求）；也是后续做周度
# 观点回看的数据基础。只存事实，不存 LLM 叙事（叙事有编造风险，且可由
# facts 重新生成）。

WEEKLY_FACTS_KEY = "weekly_facts"
WEEKLY_FACTS_MAX_WEEKS = 260   # 5 年，防止无限增长

_SLIM_POOL_N = 10


def slim_facts_for_storage(facts: dict) -> dict:
    """facts → 落库精简版（纯函数；去掉逐日明细与大数组）"""
    def top(rows, n=_SLIM_POOL_N):
        return [
            {k: r.get(k) for k in ("name", "code", "pct", "weekly_pct", "excess",
                                   "net_flow") if k in r}
            for r in (rows or [])[:n]
        ]
    sec = facts.get("sectors") or {}
    turnover = facts.get("turnover") or {}
    pool = facts.get("pool") or {}
    return {
        "week_end": facts.get("week_end"),
        "indices": [
            {"name": i.get("name"), "weekly_pct": i.get("weekly_pct"),
             "last_close": i.get("last_close")}
            for i in facts.get("indices") or []
        ],
        "us_indices": [
            {"name": i.get("name"), "weekly_pct": i.get("weekly_pct")}
            for i in facts.get("us_indices") or []
        ],
        "sectors": {
            "top": top(sec.get("top"), 5),
            "bottom": top(sec.get("bottom"), 5),
            "count": sec.get("count"),
            "up_count": sec.get("up_count"),
            "down_count": sec.get("down_count"),
            # net_total 不再传给叙事：同花顺双边累计口径，量级比东财/数据宝大
            # 近 10 倍，让 AI 引用会产出误导的"合计净流出 XXX 亿"（2026-12-13 反馈）
            "flow_in_count": sec.get("flow_in_count"),
            "flow_out_count": sec.get("flow_out_count"),
            "flow_top": top(sec.get("flow_top"), 3),
            "flow_bottom": top(sec.get("flow_bottom"), 3),
        },
        "turnover": {k: turnover.get(k)
                     for k in ("week_total_yi", "avg_yi", "wow_pct")},
        "macro": facts.get("macro") or None,
        "sentiment": {
            k: (facts.get("sentiment") or {}).get(k)
            for k in ("date", "limit_up_count", "prev_limit_up_avg_pct")
        },
        "valuation": facts.get("valuation"),
        "pool": {
            "top": top(pool.get("top")),
            "bottom": top(pool.get("bottom")),
            "count": pool.get("count"),
            "stats": pool.get("stats") or None,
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
            # 交易日历用来推算下周的 A 股休市；日历覆盖到年底，多取一个月足够
            calendar = build_calendar(
                end, release=rel,
                trade_dates=await _recent_trade_dates(end + _td(days=30)),
                overseas_funds=(facts.get("pool") or {}).get("overseas") or [],
            )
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
