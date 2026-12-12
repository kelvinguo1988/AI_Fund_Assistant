"""周度复盘 — 下周关注（事件日历）

设计原则：**不让 LLM 编日期**。外部周报的"下周关键事件"是最容易被模型
编造的部分。本模块每个事件都标注来源，读者能分辨"这是官方日程"还是
"这是规律推的"：

1. `table`  官方发布日程 / 人工维护表：FOMC、美国非农 / CPI / PPI / PCE
            （BLS、BEA 官方日程页逐年维护），以及少数无固定规律的重大会议。
2. `rule`   规律推算：国内月度数据（PMI 月末、LPR 20 日、经济数据 15 日
            前后、金融数据 9~15 日窗口）、表未覆盖年份的非农。
3. `cal`    日历推算：A 股休市（交易日历）、美股休市（纽交所休市规则）。
4. `source` 数据源：解禁（东财汇总，单请求）。

星级是**按事件类型固定的展示标签**（FOMC / 非农 5 星、CPI 4 星……），
用于一眼排序，不是对"这一次影响多大"的判断。

⚠️ 官方日程表每年年初需按各自官网更新；查不到对应月份时不出现（不猜）。
"""

import logging
from calendar import monthrange
from datetime import date, timedelta
from typing import Optional

logger = logging.getLogger(__name__)

# 星级：impact → 展示
IMPACT_STARS = {
    "high": "★★★★★",   # FOMC、非农
    "mh": "★★★★☆",     # CPI、G20 峰会
    "mid": "★★★☆☆",     # PPI / PCE、国内经济数据、PMI、LPR、金融数据
    "low": "★★☆☆☆",     # 休市提示
}
_IMPACT_ORDER = {"high": 0, "mh": 1, "mid": 2, "low": 3}

_US_FUND_HINT = "美股 / 海外 QDII 净值受影响"


def _bj_0830_us(d: date) -> str:
    """美东 08:30 的北京时间：夏令时 20:30，冬令时 21:30（日期不变）

    美国夏令时 = 3 月第二个周日 ~ 11 月第一个周日；北京比美东快 12/13 小时，
    08:30 ET 落在北京时间同一天。
    """
    def _sunday_on_or_after(y: int, m: int, first: int) -> date:
        d0 = date(y, m, first)
        return d0 + timedelta(days=(6 - d0.weekday()) % 7)

    if _sunday_on_or_after(d.year, 3, 8) <= d < _sunday_on_or_after(d.year, 11, 1):
        return "20:30"
    return "21:30"


def _nfp_bj_time(d: date) -> str:
    """非农的北京时间（兼容旧调用）"""
    return _bj_0830_us(d)


def first_friday(year: int, month: int) -> date:
    """某月第一个周五（非农的常规发布日）"""
    d = date(year, month, 1)
    return d + timedelta(days=(4 - d.weekday()) % 7)


# ── 人工维护表 ───────────────────────────────────────────────────────

# FOMC 决议日（会议第二天，美东 14:00 发布）
# 来源：https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
# （2026-12-12 查证，2026 / 2027 两年与官方页面逐个核对一致）
# 第三个元素 = 本次会议是否带 SEP（经济预测摘要 / 点阵图）。
FOMC_DECISION_DATES: dict[int, list[tuple[str, bool]]] = {
    2026: [
        ("2026-01-28", False), ("2026-03-18", True), ("2026-04-29", False),
        ("2026-06-17", True), ("2026-07-29", False), ("2026-09-16", True),
        ("2026-10-28", False), ("2026-12-09", True),
    ],
    2027: [
        ("2027-01-27", False), ("2027-03-17", True), ("2027-04-28", False),
        ("2027-06-09", True), ("2027-07-28", False), ("2027-09-15", True),
        ("2027-10-27", False), ("2027-11-17", True),
    ],
}

# 美国劳工统计局（BLS）发布日程：参考月份 → 美东发布日（均为 08:30 ET）
# 来源：https://www.bls.gov/schedule/news_release/{cpi,ppi,empsit}.htm
# （2026-12-12 查证）。非农**不是**"每月第一个周五"：2027-01 因元旦顺延到
# 01-08、2026-10 与 2027-09 也都推到第二个周五——所以有表的年份一律查表。
BLS_CPI_DATES: dict[str, str] = {
    "2026-11": "2026-12-10", "2026-12": "2027-01-13", "2027-01": "2027-02-11",
    "2027-02": "2027-03-10", "2027-03": "2027-04-13", "2027-04": "2027-05-12",
    "2027-05": "2027-06-10", "2027-06": "2027-07-14", "2027-07": "2027-08-11",
    "2027-08": "2027-09-14", "2027-09": "2027-10-14", "2027-10": "2027-11-10",
    "2027-11": "2027-12-10",
}
BLS_PPI_DATES: dict[str, str] = {
    "2026-10": "2026-11-13", "2026-11": "2026-12-15", "2026-12": "2027-01-14",
    "2027-01": "2027-02-12", "2027-02": "2027-03-12", "2027-03": "2027-04-14",
    "2027-04": "2027-05-13", "2027-05": "2027-06-11", "2027-06": "2027-07-15",
    "2027-07": "2027-08-10", "2027-08": "2027-09-10", "2027-09": "2027-10-15",
    "2027-10": "2027-11-12", "2027-11": "2027-12-15",
}
BLS_NFP_DATES: dict[str, str] = {
    "2026-10": "2026-11-06", "2026-11": "2026-12-04", "2026-12": "2027-01-08",
    "2027-01": "2027-02-05", "2027-02": "2027-03-05", "2027-03": "2027-04-02",
    "2027-04": "2027-05-07", "2027-05": "2027-06-04", "2027-06": "2027-07-02",
    "2027-07": "2027-08-06", "2027-08": "2027-09-03", "2027-09": "2027-10-08",
    "2027-10": "2027-11-05", "2027-11": "2027-12-03",
}

# 美国经济分析局（BEA）Personal Income and Outlays（含 PCE 物价指数），08:30 ET
# 来源：https://www.bea.gov/news/schedule（2026-12-12 查证）。该页只列尚未发布
# 的日程，后续月份需过段时间回页面补表——查不到就不出，不按"月末后四周"猜。
BEA_PCE_DATES: dict[str, str] = {
    "2026-11": "2026-12-23",
}

# 无固定规律、但有官方来源的重大会议（过期自动不再出现）
MANUAL_EVENTS: list[dict] = [
    {"date": "2026-12-14", "date_end": "2026-12-15",
     "title": "G20 领导人峰会（美国迈阿密）", "impact": "mh",
     "note": "来源：g20.org/events、欧盟理事会会议日程（2026-12-12 查证）"},
]


def _ev(d, title: str, detail: str, confidence: str, impact: str,
        note: str = "", related_us: bool = False, date_end=None) -> dict:
    out = {
        "date": d.isoformat(), "title": title, "detail": detail,
        "confidence": confidence, "impact": impact, "note": note,
        "related_us": related_us,
    }
    if date_end is not None:
        out["date_end"] = date_end.isoformat()
    return out


def _months_touching(start: date, end: date) -> list[tuple[int, int]]:
    """窗口涉及的 (年, 月)，按时间升序（窗口最多跨两个月）"""
    out: list[tuple[int, int]] = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append((y, m))
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def _next_trading(d: date, trade_dates: Optional[list[str]]) -> date:
    """d 不是交易日则顺延到下一个交易日；没有日历（或日历没覆盖到）时至少跳过周末"""
    def _skip_weekend(x: date) -> date:
        return x + timedelta(days={5: 2, 6: 1}.get(x.weekday(), 0))

    if not trade_dates:
        return _skip_weekend(d)
    s = set(trade_dates)
    cur = d
    for _ in range(10):
        if cur.isoformat() in s:
            return cur
        cur += timedelta(days=1)
    return _skip_weekend(d)


# ── 规律推算（国内月度数据）──────────────────────────────────────────

def cn_rule_events(start: date, end: date,
                   trade_dates: Optional[list[str]] = None) -> list[dict]:
    """国内有固定发布规律的月度事件

    - 官方制造业 PMI：月末最后一天 09:30
    - LPR：每月 20 日 09:00（非交易日顺延）
    - 月度经济数据：每月 15 日前后 10:00（非交易日顺延；1~2 月数据合并，
      3 月那次不推算）
    - 金融数据（社融 / 新增贷款）：每月 9~15 日之间，日期不固定 → 给窗口
    全部是"规律推算"，detail / note 里写明以官方为准。
    """
    out: list[dict] = []
    for y, m in _months_touching(start, end):
        # PMI：本月最后一天
        last = date(y, m, monthrange(y, m)[1])
        if start <= last <= end:
            out.append(_ev(
                last, f"官方制造业 PMI（{m} 月）", "北京时间 09:30 发布",
                "rule", "mid", "规律推算——国家统计局固定在月末最后一天发布，以官方为准"))
        # LPR：20 日
        lpr = _next_trading(date(y, m, 20), trade_dates)
        if start <= lpr <= end:
            out.append(_ev(
                lpr, "LPR 报价", "北京时间 09:00；每月 20 日（遇非交易日顺延）",
                "rule", "mid", "规律推算——遇节假日顺延，以全国银行间同业拆借中心公告为准"))
        # 月度经济数据：15 日前后（发布上月数据）
        if m != 3:      # 1~2 月数据合并在 3 月中下旬发布，日期不固定，不推算
            nbs = _next_trading(date(y, m, 15), trade_dates)
            if start <= nbs <= end:
                out.append(_ev(
                    nbs, f"月度经济数据（{m - 1 if m > 1 else 12} 月：工业增加值 / 社零 / 固定资产投资）",
                    "北京时间 10:00 国新办发布会",
                    "rule", "mh",
                    "规律推算——通常在每月 15 日前后，以国家统计局发布日程为准"))
        # 金融数据：9~15 日窗口
        w0, w1 = date(y, m, 9), date(y, m, 15)
        lo, hi = max(w0, start), min(w1, end)
        if lo <= hi:
            out.append(_ev(
                lo, f"金融数据（{m - 1 if m > 1 else 12} 月社融 / 新增贷款）",
                "每月 9~15 日之间发布，日期不固定", "rule", "mid",
                "规律推算——以中国人民银行公告为准",
                date_end=hi if hi > lo else None))
    return out


# ── 官方日程表 ───────────────────────────────────────────────────────

def _ref_month_label(key: str) -> str:
    return f"{int(key[5:])} 月"


def nfp_events(start: date, end: date) -> list[dict]:
    """美国非农：有官方表的月份查表；表未覆盖的月份才退回"第一个周五"规律"""
    out: list[dict] = []
    for ref, ds in BLS_NFP_DATES.items():
        try:
            d = date.fromisoformat(ds)
        except ValueError:
            continue
        if start <= d <= end:
            out.append(_ev(
                d, f"美国非农就业报告（{_ref_month_label(ref)}）",
                f"北京时间 {_bj_0830_us(d)} 发布", "table", "high",
                "来源：美国劳工统计局发布日程（bls.gov/schedule）", related_us=True))
    for y, m in _months_touching(start, end):
        # 窗口所在月 m 发布的是上月数据。只要上月在官方表里就一律以表为准
        # （哪怕表里的日期不在本窗口内）——否则 2027 年元旦那周会按"第一个
        # 周五"推出一个 01-01 的假非农，而官方日期是 01-08。
        py, pm = (y, m - 1) if m > 1 else (y - 1, 12)
        if f"{py:04d}-{pm:02d}" in BLS_NFP_DATES:
            continue
        d = first_friday(y, m)
        if start <= d <= end:
            out.append(_ev(
                d, "美国非农就业报告", f"北京时间 {_bj_0830_us(d)} 发布；常规为每月第一个周五",
                "rule", "high",
                "规律推算——该月不在官方日程表内；遇假日顺延等例外以美国劳工部公告为准",
                related_us=True))
    return out


def us_data_events(start: date, end: date) -> list[dict]:
    """美国 CPI / PPI / PCE：BLS、BEA 官方发布日程"""
    out: list[dict] = []
    for table, name, impact in (
        (BLS_CPI_DATES, "CPI", "mh"), (BLS_PPI_DATES, "PPI", "mid"),
        (BEA_PCE_DATES, "PCE 物价指数", "mid"),
    ):
        for ref, ds in table.items():
            try:
                d = date.fromisoformat(ds)
            except ValueError:
                continue
            if start <= d <= end:
                out.append(_ev(
                    d, f"美国 {name}（{_ref_month_label(ref)}）",
                    f"北京时间 {_bj_0830_us(d)} 发布", "table", impact,
                    "来源：BLS / BEA 官方发布日程", related_us=True))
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
                out.append(_ev(
                    bj_date, "美联储 FOMC 利率决议",
                    f"北京时间 {bj} 03:00 发布决议{extra}，随后主席新闻发布会",
                    "table", "high",
                    "来自美联储年度会议日历（人工维护表）；时刻以官方为准",
                    related_us=True))
    return out


def manual_events(start: date, end: date) -> list[dict]:
    """人工维护的重大会议：与窗口有交集即出现"""
    out: list[dict] = []
    for e in MANUAL_EVENTS:
        try:
            d0 = date.fromisoformat(e["date"])
            d1 = date.fromisoformat(e.get("date_end") or e["date"])
        except (KeyError, ValueError):
            continue
        if d1 < start or d0 > end:
            continue
        out.append(_ev(
            d0, e["title"], e.get("detail", ""), "table",
            e.get("impact", "mh"), e.get("note", ""),
            date_end=d1 if d1 > d0 else None))
    return out


# ── 休市提示 ─────────────────────────────────────────────────────────

def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """某月第 n 个周几（weekday: 0=周一）"""
    d = date(year, month, 1)
    first = d + timedelta(days=(weekday - d.weekday()) % 7)
    return first + timedelta(days=7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last = date(year, month, monthrange(year, month)[1])
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter(year: int) -> date:
    """格里高利历复活节（anonymous Gregorian algorithm）"""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _observed(d: date, friday_if_saturday: bool) -> list[date]:
    """固定日期的休市归属：周日 → 周一休市；周六 → 视规则（多数不补休）"""
    if d.weekday() == 6:                       # 周日
        return [d + timedelta(days=1)]
    if d.weekday() == 5 and friday_if_saturday:  # 周六 → 周五休市
        return [d - timedelta(days=1)]
    return [d]


def us_market_holidays(year: int) -> list[tuple[date, str]]:
    """纽交所全年休市日（规则推算；不含提前收市日）"""
    out: list[tuple[date, str]] = []
    for d in _observed(date(year, 1, 1), False):
        out.append((d, "元旦"))
    out.append((_nth_weekday(year, 1, 0, 3), "马丁·路德·金纪念日"))
    out.append((_nth_weekday(year, 2, 0, 3), "华盛顿诞辰日"))
    out.append((_easter(year) - timedelta(days=2), "耶稣受难日"))
    out.append((_last_weekday(year, 5, 0), "阵亡将士纪念日"))
    for d in _observed(date(year, 6, 19), True):
        out.append((d, "六月节"))
    for d in _observed(date(year, 7, 4), True):
        out.append((d, "独立日"))
    out.append((_nth_weekday(year, 9, 0, 1), "劳工节"))
    out.append((_nth_weekday(year, 11, 3, 4), "感恩节"))
    for d in _observed(date(year, 12, 25), False):
        out.append((d, "圣诞节"))
    return sorted(out)


def holiday_events(start: date, end: date,
                   trade_dates: Optional[list[str]] = None) -> list[dict]:
    """A 股 / 美股休市提示——影响的是"净值哪天不更新"，不是行情判断

    A 股休市靠交易日历反推：窗口内的工作日不在交易日历里即休市（含法定
    调休）。只对日历覆盖到的日期判断，超出日历范围的不猜。
    """
    out: list[dict] = []
    if trade_dates:
        trading = set(trade_dates)
        covered_until = max(trade_dates)
        run_start: Optional[date] = None
        d = start
        while d <= end and d.isoformat() <= covered_until:
            closed = d.weekday() < 5 and d.isoformat() not in trading
            if closed and run_start is None:
                run_start = d
            if (not closed or d == end) and run_start is not None:
                run_end = d if closed else d - timedelta(days=1)
                out.append(_ev(
                    run_start, "A 股休市", "场外基金当日不更新净值；节后首个交易日合并反映",
                    "cal", "low", "由交易日历推算（含法定调休）",
                    date_end=run_end if run_end > run_start else None))
                run_start = None
            d += timedelta(days=1)
    for y in sorted({start.year, end.year}):
        for d, name in us_market_holidays(y):
            if start <= d <= end:
                out.append(_ev(
                    d, f"美股休市（{name}）", _US_FUND_HINT,
                    "cal", "low", "由纽交所休市规则推算", related_us=True))
    return out


# ── 数据源 ───────────────────────────────────────────────────────────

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
    trade_dates: Optional[list[str]] = None, overseas_funds: Optional[list[str]] = None,
) -> dict:
    """下周（week_end 之后的周一~周日）事件

    纯编排：官方表 + 规律推算 + 休市 + 人工表 + 解禁，按日期排序
    （同日按影响力星级排）。各类来源混排但各自标注。
    """
    monday = week_end + timedelta(days=1)
    sunday = monday + timedelta(days=6)
    events = (
        table_events(monday, sunday) + nfp_events(monday, sunday)
        + us_data_events(monday, sunday) + cn_rule_events(monday, sunday, trade_dates)
        + manual_events(monday, sunday)
        + holiday_events(monday, sunday, trade_dates)
    )
    events.sort(key=lambda e: (e["date"], _IMPACT_ORDER.get(e["impact"], 9)))
    return {
        "range": [monday.isoformat(), sunday.isoformat()],
        "events": events,
        "release": release,
        "overseas_funds": overseas_funds or [],
        "note": "星级按事件类型固定，仅用于排序；标「规律推算」的日期以官方发布为准。",
    }
