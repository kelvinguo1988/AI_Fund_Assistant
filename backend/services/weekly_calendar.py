"""周度复盘 — 下周事件日历（P2）

设计原则：**不让 LLM 编日期**。外部周报的"下周关键事件"是最容易被模型
编造的部分（日期、星級、影响全靠记忆）。本模块把事件拆成三类来源，
每个事件都标注它从哪来、可不可信：

1. `rule`   规律推算：有固定日历规律的（非农 = 每月第一个周五）。
            例外（ holiday shift 等）不保证，标注"规律推算，以官方为准"。
2. `table`  人工维护表：每年固定但无简单规律的（FOMC 议息日）。
            日期是公开 predetermined 的，不是"预测"；过期年份需人工更新。
3. `source` 数据源：解禁（东财汇总，单请求）。

每条事件带 `confidence`，渲染层按来源显示不同标记——读者能分辨
"这是数据源说的"还是"这是规律推的"。
"""

import logging
from datetime import date, timedelta
from typing import Optional

logger = logging.getLogger(__name__)

# ── 人工维护表：FOMC 决议日（会议第二天，美东 14:00 发布）──────────────
# 来源：美联储年度会议日历 https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
# （2026-11-29 查证：8 个日期与官方页面逐个核对一致）。
# 这是 predetermined 的会议安排，不是预测。
# ⚠️ 每年年初需按官方页面更新；查不到对应年份时该类事件不出现（不猜）。
# 第三个元素 = 本次会议是否带 SEP（经济预测摘要/点阵图）。
FOMC_DECISION_DATES: dict[int, list[tuple[str, bool]]] = {
    2026: [
        ("2026-01-28", False), ("2026-03-18", True), ("2026-04-29", False),
        ("2026-06-17", True), ("2026-07-29", False), ("2026-09-16", True),
        ("2026-10-28", False), ("2026-12-09", True),
    ],
}

# 非农发布时间：北京时间 20:30（夏令时 4~10 月）/ 21:30（冬令时 11~3 月）
NFP_BJ_TIMES = ("20:30", "21:30")


def _nfp_bj_time(d: date) -> str:
    """非农的北京时间：4~10 月夏令时 20:30，11~3 月冬令时 21:30"""
    return NFP_BJ_TIMES[0] if 4 <= d.month <= 10 else NFP_BJ_TIMES[1]


def first_friday(year: int, month: int) -> date:
    """某月第一个周五（非农的常规发布日）"""
    d = date(year, month, 1)
    return d + timedelta(days=(4 - d.weekday()) % 7)


def rule_events(start: date, end: date) -> list[dict]:
    """规律推算的事件：窗口内各月的非农（每月第一个周五）"""
    out: list[dict] = []
    y, m = start.year, start.month
    # 窗口最多跨 2 个月，循环 3 次足够
    for _ in range(3):
        d = first_friday(y, m)
        if start <= d <= end:
            out.append({
                "date": d.isoformat(),
                "title": "美国非农就业报告",
                "detail": f"北京时间 {_nfp_bj_time(d)} 发布；常规为每月第一个周五",
                "confidence": "rule",
                "impact": "high",
                "note": "规律推算——遇假日顺延等例外以美国劳工部公告为准",
            })
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return out


def table_events(start: date, end: date) -> list[dict]:
    """人工维护表的事件：FOMC 利率决议

    时区换算：决议在会议第二天的美东 14:00 发布。美东冬令时比北京慢 13 小时，
    14:00 ET = **同一天**的北京时间次日 03:00 —— 所以"北京时间的日期"
    = 决议日 + 1 天（12/9 14:00 ET → 北京时间 12/10 03:00）。
    """
    out: list[dict] = []
    for y in sorted({start.year, end.year}):
        for ds, has_sep in FOMC_DECISION_DATES.get(y, []):
            try:
                d = date.fromisoformat(ds)
            except ValueError:
                continue
            bj_date = d + timedelta(days=1)   # 美东 14:00 → 北京次日 03:00
            if start <= bj_date <= end:
                bj = bj_date.isoformat()
                extra = "与经济预测摘要（点阵图）" if has_sep else ""
                out.append({
                    "date": bj,
                    "title": "美联储 FOMC 利率决议",
                    "detail": f"北京时间 {bj} 03:00 发布决议{extra}，随后主席新闻发布会",
                    "confidence": "table",
                    "impact": "high",
                    "note": "来自美联储年度会议日历（人工维护表）；时刻以官方为准",
                })
    return out


async def release_events(start: date, end: date) -> dict:
    """解禁：东财汇总（单请求）→ 逐日解禁家数与市值"""
    import akshare as ak

    from backend.data_sources.akshare_adapter import AKShareAdapter

    try:
        df = await AKShareAdapter()._call(
            ak.stock_restricted_release_summary_em,
            symbol="全部股票", start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"), _max_attempts=1,
        )
    except Exception as e:
        logger.warning(f"解禁汇总取数失败: {type(e).__name__}: {str(e)[:80]}")
        return {"days": [], "total_count": None, "total_value": None,
                "note": "解禁数据不可用"}
    if df is None or df.empty:
        return {"days": [], "total_count": None, "total_value": None,
                "note": "该窗口无解禁记录（或数据源无数据）"}
    days: list[dict] = []
    total_count = 0
    total_value = 0.0
    for _, r in df.iterrows():
        try:
            cnt = int(float(r.get("当日解禁股票家数") or 0))
        except (TypeError, ValueError):
            cnt = 0
        try:
            val = float(r.get("实际解禁市值") or 0)
        except (TypeError, ValueError):
            val = 0.0
        if val != val:  # NaN
            val = 0.0
        d = str(r.get("解禁时间", ""))[:10]
        days.append({"date": d, "count": cnt, "value_yi": round(val / 1e8, 2)})
        total_count += cnt
        total_value += val
    return {
        "days": days,
        "total_count": total_count,
        "total_value": round(total_value / 1e8, 2),
        "note": "东方财富解禁汇总（实际解禁市值口径，亿元）",
    }


def build_calendar(
    week_end: date, release: Optional[dict] = None,
) -> dict:
    """下周（week_end 之后的周一~周日）事件日历

    纯编排：规则事件 + 表事件 + 解禁，按日期排序。三类来源混排但各自标注来源。
    """
    monday = week_end + timedelta(days=1)
    sunday = monday + timedelta(days=6)
    events = rule_events(monday, sunday) + table_events(monday, sunday)
    events.sort(key=lambda e: e["date"])
    return {
        "range": [monday.isoformat(), sunday.isoformat()],
        "events": events,
        "release": release,
        "note": (
            "事件来源分三类并各自标注：rule=规律推算 / table=人工维护表 / "
            "source=数据源。无稳定来源的事件（政策会议、企业财报等）不收录，"
            "不做任何预测性推断。"
        ),
    }
