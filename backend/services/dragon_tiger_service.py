"""龙虎榜机构与游资观察（2026-12-19，M1）

市场情绪的一个只读观察面板：机构与游资在龙虎榜上的净额结构、上榜股票、活跃游资。
**不是择时信号** —— 用东财数据近 68 个交易日粗算，机构净买额与沪深300 当日涨跌的
相关系数 +0.19、与次日 −0.30、与后 5 日 −0.11，没有稳定的领先关系；量级也小
（全榜一天净买额中位 9.3 亿）。它的价值是回答「这几天是谁在活跃」。

数据来自同花顺龙虎榜接口（见 docs/HITHINK_BORROW_PLAN.md §3.1）：
- 每个交易日 2 个请求（全部榜 + 游资榜），不分页；
- 历史回填分批：首次最近 25 个交易日，之后每次顺手多补 5 个更早的，
  补到 120 个交易日为止；
- 存放沿用 fund_cache_service 的 KV：`lhb_daily` = {交易日: 汇总}，保留 250 个交易日。

契约里必须照着处理的几点：
- 省略 date 时上游取**上一个**交易日；要当天就得显式传日期，且当天榜单收盘后
  才生成（取不到就保留前一日，下次访问再试）。
- 同一只股票可能同时上当日榜和 3 日榜（`range_days` 为 1 或 3）。统计当日金额
  只算 `range_days == 1` 的记录，股票数按代码去重。
- 涨跌幅与占比是小数（0.09994 是 9.994%），金额单位是元，`null` 就是 `null`。
- 响应里的 `count`（上游记录数）与 `stock_count`（去重股票数）用来核对解析结果；
  对不上时记一条告警，不悄悄算下去。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Optional

from backend.utils.timezone import beijing_today, now_beijing

logger = logging.getLogger(__name__)

KV_KEY = "lhb_daily"
KEEP_DAYS = 250               # 接口只支持一年
FIRST_BACKFILL = 25           # 首次回填的交易日数
DAILY_BACKFILL = 5            # 之后每次顺手多补的交易日数
BACKFILL_LIMIT = 120          # 补到这里为止
SCAN_WINDOW = 10              # 每次按「最近 10 个交易日里缺哪天补哪天」
REFRESH_COOLDOWN = 60.0       # 手动刷新冷却
TOP_N = 10                    # 当日净买额前 N

DISCLAIMER = ("龙虎榜只反映上榜股票的席位交易，不代表机构整体动向，"
              "不构成投资建议。")
CUTOFF_HOUR = 18              # 18:00 之后才取当天（榜单收盘后生成）

_last_refresh_at = 0.0


class CooldownError(RuntimeError):
    def __init__(self, left: float) -> None:
        super().__init__(left)
        self.left = left


def refresh_cooldown_left() -> float:
    import time

    return max(0.0, _last_refresh_at + REFRESH_COOLDOWN - time.time())


# ── 解析 ──────────────────────────────────────────────────────────────

def _f(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def _i(v) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _concepts(raw) -> list[str]:
    """concept_list 可能是 [{name}] 或 [str]"""
    out = []
    for c in raw or []:
        if isinstance(c, dict):
            name = str(c.get("name") or "").strip()
        else:
            name = str(c or "").strip()
        if name:
            out.append(name)
    return out


def parse_stock_item(raw: dict) -> dict:
    """全部榜 / 机构榜的一行 → 归一后的记录（null 保持 null，不补零）"""
    return {
        "thscode": str(raw.get("thscode") or ""),
        "ticker": str(raw.get("ticker") or ""),
        "name": str(raw.get("name") or ""),
        "change": _f(raw.get("change")),
        "net_value": _f(raw.get("net_value")),
        "net_rate": _f(raw.get("net_rate")),
        "hot_rank": _i(raw.get("hot_rank")),
        "buy_value": _f(raw.get("buy_value")),
        "sell_value": _f(raw.get("sell_value")),
        "limit_reason": str(raw.get("limit_reason") or ""),
        "range_days": _i(raw.get("range_days")),
        "org_net_value": _f(raw.get("org_net_value")),
        "org_net_rate": _f(raw.get("org_net_rate")),
        "org_buy_num": _i(raw.get("org_buy_num")),
        "org_sell_num": _i(raw.get("org_sell_num")),
        "amount": _f(raw.get("amount")),
        "hot_money_net_value": _f(raw.get("hot_money_net_value")),
        "concepts": _concepts(raw.get("concept_list")),
    }


def parse_dragon_tiger(payload: Optional[dict], board_type: str) -> dict:
    """响应 data → {"trade_date", "count", "stock_count", "records", "hot_money", "warnings"}

    两种榜单各走一个分支；count / stock_count 与实际解析结果核对，对不上记告警。
    """
    data = payload if isinstance(payload, dict) else {}
    trade_date = str(data.get("trade_date") or "")
    warnings: list[str] = []
    records: list[dict] = []
    hot_money: list[dict] = []

    if board_type in ("all", "org"):
        for raw in data.get("stock_items") or []:
            if isinstance(raw, dict):
                records.append(parse_stock_item(raw))
        up_count, stock_count = _i(data.get("count")), _i(data.get("stock_count"))
        if up_count is not None and up_count != len(records):
            warnings.append(f"上游记录数 {up_count} ≠ 解析 {len(records)}")
        if stock_count is not None:
            parsed = len({r["thscode"] or r["ticker"] for r in records})
            if stock_count != parsed:
                warnings.append(f"上游股票数 {stock_count} ≠ 解析去重 {parsed}")
    elif board_type == "hot_money":
        for raw in data.get("hot_money_items") or []:
            if not isinstance(raw, dict):
                continue
            rows = [parse_stock_item(r) for r in raw.get("rows") or []
                    if isinstance(r, dict)]
            hot_money.append({
                "name": str(raw.get("name") or ""),
                "buying": _f(raw.get("buying")),
                "stock_count": len({r["thscode"] or r["ticker"] for r in rows}),
                "stocks": [{"ticker": r["ticker"], "name": r["name"],
                            "net_value": r["net_value"],
                            "change": r["change"]} for r in rows],
            })
        hot_money.sort(key=lambda x: -(x["buying"] or 0))

    return {
        "trade_date": trade_date,
        "count": _i(data.get("count")),
        "stock_count": _i(data.get("stock_count")),
        "records": records,
        "hot_money": hot_money,
        "warnings": warnings,
    }


# ── 每日汇总 ──────────────────────────────────────────────────────────

def _sum(rows, field) -> Optional[float]:
    vals = [r[field] for r in rows if r.get(field) is not None]
    return sum(vals) if vals else None


def build_day(all_board: dict, hot_money_board: Optional[dict], trade_date: str) -> dict:
    """纯函数：两种榜单 → 一天一条汇总。

    统计当日金额只算 `range_days == 1` 的记录；股票数按代码去重。
    """
    day_rows = [r for r in (all_board or {}).get("records") or []
                if r.get("range_days") == 1]
    hot = (hot_money_board or {}).get("hot_money") or []

    codes = {r["thscode"] or r["ticker"] for r in day_rows if r.get("thscode") or r.get("ticker")}
    org_rows = [r for r in day_rows if r.get("org_net_value") is not None]
    org_buy = [r for r in org_rows if r["org_net_value"] > 0]
    org_sell = [r for r in org_rows if r["org_net_value"] < 0]
    hm_rows = [r for r in day_rows if r.get("hot_money_net_value") is not None]
    hm_net = [r for r in hm_rows if r["hot_money_net_value"] > 0]

    def _pick(field: str, n: int = TOP_N) -> list[dict]:
        rows = sorted((r for r in day_rows if r.get(field) is not None),
                      key=lambda r: -r[field])[:n]
        # thscode 一并带上：前端下钻（个股机构明细）要用完整代码，只有 ticker 拼不出来
        return [{k: r[k] for k in ("thscode", "ticker", "name", "change", "net_value",
                                   "buy_value", "sell_value",
                                   "org_net_value", "hot_money_net_value",
                                   "limit_reason", "hot_rank")} for r in rows]

    return {
        "trade_date": trade_date,
        "stock_n": len(codes),
        "buy_total": _sum(day_rows, "buy_value"),
        "sell_total": _sum(day_rows, "sell_value"),
        "net_total": _sum(day_rows, "net_value"),
        "org_net_total": _sum(org_rows, "org_net_value"),
        "org_buy_n": len(org_buy),
        "org_sell_n": len(org_sell),
        "org_three_plus_n": sum(1 for r in org_buy if (r.get("org_buy_num") or 0) >= 3),
        "hot_money_active_n": len(hot),
        "hot_money_net_total": _sum(hot, "buying"),
        "hot_money_stock_n": len(hm_net),
        "hot_money_top": [{"name": h["name"], "buying": h["buying"],
                           "stock_count": h["stock_count"]} for h in hot[:5]],
        "top": _pick("net_value"),
        # 机构榜 / 游资榜两个视角各取前 10：前端三个视角切换直接读这三个列表，
        # 不必在前端重排（排序口径与「净买额」不同，重排容易把两个口径混掉）
        "top_org": _pick("org_net_value"),
        "top_hot_money": _pick("hot_money_net_value"),
        "warnings": list((all_board or {}).get("warnings") or [])
        + list((hot_money_board or {}).get("warnings") or []),
        "status": "ok",
    }


def rolling(days: dict, end: str, window: int, field: str) -> Optional[float]:
    """end 之前（含 end）window 个交易日里 field 的合计；缺任一日的值返回 None"""
    keys = sorted(k for k in (days or {}) if k <= end and (days[k] or {}).get("status") == "ok")
    picked = keys[-window:]
    if len(picked) < window:
        return None
    vals = [(days[k] or {}).get(field) for k in picked]
    if any(v is None for v in vals):
        return None
    return sum(vals)


def with_rolling(days: dict, trade_date: str) -> dict:
    """给一天的记录补上 5 日 / 20 日滚动合计（就地返回副本）"""
    row = dict(days.get(trade_date) or {})
    if not row:
        return row
    row["net_5d"] = rolling(days, trade_date, 5, "net_total")
    row["net_20d"] = rolling(days, trade_date, 20, "net_total")
    row["org_net_5d"] = rolling(days, trade_date, 5, "org_net_total")
    row["org_net_20d"] = rolling(days, trade_date, 20, "org_net_total")
    return row


# ── 取数与回填 ────────────────────────────────────────────────────────

def recent_trade_days(end: date, count: int) -> list[date]:
    """end 起往前 count 个交易日（含 end 若是交易日）"""
    from backend.data_sources.trading_calendar import is_trading_day

    out: list[date] = []
    d = end
    for _ in range(count * 3):     # 长假时最多回溯 3 倍
        if is_trading_day(d):
            out.append(d)
            if len(out) >= count:
                break
        d -= timedelta(days=1)
    return list(reversed(out))


def _parse_day(s) -> Optional[date]:
    try:
        return date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def missing_days(existing: dict, today: date, now: Optional[datetime] = None) -> list[date]:
    """最近 SCAN_WINDOW 个交易日里还没取到的（不含当天，除非已过 18:00）"""
    now = now or now_beijing()
    days = recent_trade_days(today, SCAN_WINDOW)
    out = []
    for d in days:
        key = d.isoformat()
        if key in (existing or {}) and (existing[key] or {}).get("status") == "ok":
            continue
        if d == today and now.hour < CUTOFF_HOUR:
            continue                      # 当天榜单收盘后才生成
        out.append(d)
    return out


def backfill_days(existing: dict, today: date, limit: int = BACKFILL_LIMIT) -> list[date]:
    """比现有最早日期更早、还没取的交易日（每次最多 DAILY_BACKFILL 个）"""
    keys = sorted(k for k in (existing or {})
                  if (existing[k] or {}).get("status") == "ok")
    if not keys:
        return []
    oldest = _parse_day(keys[0])
    if oldest is None:
        return []
    have = set(keys)
    out: list[date] = []
    d = oldest - timedelta(days=1)
    while len(out) < DAILY_BACKFILL:
        from backend.data_sources.trading_calendar import is_trading_day

        if (today - d).days > limit:
            break
        if is_trading_day(d) and d.isoformat() not in have:
            out.append(d)
        d -= timedelta(days=1)
    return list(reversed(out))


async def refresh(db, *, now: Optional[datetime] = None, force: bool = False) -> dict:
    """补数：最近 10 个交易日里缺哪天补哪天 + 每次顺手多补几个更早的。

    幂等：已经取到的日期不再请求。单日取不到不影响其他日期。
    `force=True`（手动刷新）受 60 秒冷却。
    """
    global _last_refresh_at
    import time

    from backend.data_sources import hithink_source
    from backend.services.fund_cache_service import get_cached_json, set_cached_json

    now = now or now_beijing()
    if force:
        left = refresh_cooldown_left()
        if left > 0:
            raise CooldownError(left)
        _last_refresh_at = time.time()

    stored, _at = await get_cached_json(db, KV_KEY)
    days: dict = dict(stored) if isinstance(stored, dict) else {}
    key = await hithink_source.get_key(db)
    ok, why = hithink_source.status(key)
    if not ok:
        return {"updated": [], "skipped": why, "days": days,
                "hithink_available": False}

    today = now.date()
    targets = missing_days(days, today, now)
    if targets and not days:
        # 首次（KV 为空）回填 25 个交易日；之后每次顺手补 5 个更早的。
        # 首轮同样要排除 18:00 前的当天：那时榜单还没生成，请求只会白跑一趟
        targets = [d for d in recent_trade_days(today, FIRST_BACKFILL)
                   if not (d == today and now.hour < CUTOFF_HOUR)]
    targets += backfill_days(days, today)

    updated, failed = [], []
    for d in targets:
        try:
            all_board = await hithink_source.get_dragon_tiger(key, "all", d)
            if all_board is None:
                failed.append({"date": d.isoformat(), "reason": "全部榜未取到"})
                continue
            hot = await hithink_source.get_dragon_tiger(key, "hot_money", d)
            if hot is None:
                # 游资榜缺失不拖垮当日：机构与全榜数字照常入账，游资字段留空
                logger.info("龙虎榜游资榜未取到 %s，当日只记全部榜", d)
            days[d.isoformat()] = build_day(
                parse_dragon_tiger(all_board, "all"),
                parse_dragon_tiger(hot, "hot_money") if hot is not None else None,
                d.isoformat(),
            )
            updated.append(d.isoformat())
        except hithink_source.HithinkBadRequest as e:
            # 显式传非交易日是 1002 —— 说明本地日历与上游不一致，记下来不再重试该日
            logger.warning("龙虎榜日期 %s 被上游拒绝：%s", d, e)
            failed.append({"date": d.isoformat(), "reason": "上游拒绝该日期"})
        except hithink_source.HithinkError as e:
            failed.append({"date": d.isoformat(), "reason": str(e)[:80]})
            if isinstance(e, (hithink_source.HithinkAuthError,
                              hithink_source.HithinkDailyQuota,
                              hithink_source.HithinkRateLimited)):
                break                    # 鉴权 / 额度 / 限流：后续日期也打不通，停
        except Exception as e:  # noqa: BLE001 - 单日失败不影响其他日期
            logger.warning("龙虎榜 %s 取数异常：%s: %s", d, type(e).__name__, str(e)[:100])
            failed.append({"date": d.isoformat(), "reason": type(e).__name__})

    # 失败的日期也落一条「未取到」，页面据此显示原因而不是显示成 0
    for f in failed:
        days.setdefault(f["date"], {"trade_date": f["date"], "status": "missing",
                                    "reason": f["reason"]})

    if updated or failed:
        days = _prune(days)
        await set_cached_json(db, KV_KEY, days)
    return {"updated": updated, "failed": failed, "skipped": "", "days": days,
            "hithink_available": True}


def _prune(days: dict) -> dict:
    keys = sorted(k for k in days if _parse_day(k))
    keep = set(keys[-KEEP_DAYS:])
    return {k: v for k, v in days.items() if k in keep}


# ── 读取 ──────────────────────────────────────────────────────────────

async def get_series(db, days_n: int = 20) -> dict:
    """日度序列（升序）与最新一天的明细；零上游请求（取数由 refresh 负责）"""
    from backend.services.fund_cache_service import get_cached_json

    stored, updated_at = await get_cached_json(db, KV_KEY)
    all_days: dict = stored if isinstance(stored, dict) else {}
    ok_keys = sorted(k for k, v in all_days.items() if (v or {}).get("status") == "ok")
    picked = ok_keys[-max(1, min(days_n, KEEP_DAYS)):]
    series = [with_rolling(all_days, k) for k in picked]
    latest_key = picked[-1] if picked else None
    latest = with_rolling(all_days, latest_key) if latest_key else None
    missing = sorted(k for k, v in all_days.items() if (v or {}).get("status") != "ok")
    return {
        "latest": latest,
        "series": series,
        "updated_at": updated_at,
        "missing_dates": missing[-10:],
        "disclaimer": DISCLAIMER,
    }


async def get_stock_detail(db, thscode: str, day: Optional[date]) -> dict:
    """个股机构买卖明细（下钻）。按「代码 + 日期」缓存在 KV 里，当天不再重复请求。"""
    from backend.data_sources import hithink_source
    from backend.services.fund_cache_service import get_cached_json, set_cached_json

    code = str(thscode or "").strip()
    if not code:
        raise ValueError("thscode 不能为空")
    cache_key = f"lhb_stock_{code}_{(day or beijing_today()).isoformat()}"
    cached, _at = await get_cached_json(db, cache_key)
    if isinstance(cached, dict) and cached.get("item") is not None:
        return cached

    key = await hithink_source.get_key(db)
    ok, why = hithink_source.status(key)
    if not ok:
        return {"thscode": code, "trade_date": None, "item": [],
                "unavailable": why}
    data = await hithink_source.get_stock_institution(key, code, day)
    if data is None:
        return {"thscode": code, "trade_date": None, "item": [],
                "unavailable": "未取到个股机构明细"}
    out = {
        "thscode": str(data.get("thscode") or code),
        "trade_date": str(data.get("trade_date") or ""),
        "item": [_parse_institution(row) for row in data.get("item") or []
                 if isinstance(row, dict)],
        "disclaimer": DISCLAIMER,
    }
    await set_cached_json(db, cache_key, out)
    return out


def _parse_institution(raw: dict) -> dict:
    def _depts(items):
        return [{"department_id": str(d.get("department_id") or ""),
                 "name": str(d.get("name") or "")}
                for d in items or [] if isinstance(d, dict)]

    return {
        "range_days": _i(raw.get("range_days")),
        "start_date": str(raw.get("start_date") or ""),
        "end_date": str(raw.get("end_date") or ""),
        "org_buy_value": _f(raw.get("org_buy_value")),
        "org_sell_value": _f(raw.get("org_sell_value")),
        "org_net_value": _f(raw.get("org_net_value")),
        "org_buy_num": _i(raw.get("org_buy_num")),
        "org_sell_num": _i(raw.get("org_sell_num")),
        "org_net_rate": _f(raw.get("org_net_rate")),
        "buy_departments": _depts(raw.get("buy_departments")),
        "sell_departments": _depts(raw.get("sell_departments")),
    }


# ── 文本（周报一行 / 卡片） ────────────────────────────────────────────

def fmt_yi(v) -> str:
    if v is None:
        return "—"
    yi = v / 1e8
    return f"{yi / 10000:.2f} 万亿" if abs(yi) >= 10000 else f"{yi:,.1f} 亿"


def sentiment_line(row: Optional[dict]) -> str:
    """周报「市场情绪」段的一行；没有数据返回空串（整行不出现）"""
    if not row or row.get("status") != "ok":
        return ""
    parts = [f"上榜 {row.get('stock_n') or 0} 只",
             f"机构净{'买入' if (row.get('org_net_total') or 0) >= 0 else '卖出'}"
             f" {fmt_yi(abs(row['org_net_total']) if row.get('org_net_total') is not None else None)}"
             f"（{row.get('org_buy_n') or 0} 只净买、{row.get('org_sell_n') or 0} 只净卖）"]
    if row.get("hot_money_active_n"):
        parts.append(f"活跃游资 {row['hot_money_active_n']} 个")
    tops = row.get("hot_money_top") or []
    if tops:
        parts.append("游资净买前五 " + "、".join(
            f"{t['name']} {fmt_yi(t['buying'])}" for t in tops[:3]))
    return f"龙虎榜（{str(row.get('trade_date') or '')[5:]}）：" + "，".join(parts) + "。"


def build_card(payload: dict) -> str:
    """仪表盘卡片的纯文本（前端渲染用；这里只给一句结论 + 明细在接口里）"""
    latest = payload.get("latest")
    if not latest:
        missing = payload.get("missing_dates") or []
        tail = f"（最近缺 {len(missing)} 个交易日）" if missing else ""
        return "龙虎榜：暂无数据" + tail + "。" + DISCLAIMER
    line = sentiment_line(latest)
    return (line or "龙虎榜：暂无数据。") + DISCLAIMER
