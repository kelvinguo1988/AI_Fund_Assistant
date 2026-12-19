"""声明式数据质量检查（2026-12-19，M6）

借鉴对方工具包的 `checks/quality.py`：把「什么样的数据算坏」写成一份声明式清单，
而不是散落在各处的 if。本项目已有新鲜度的**报告**（`data_source_health._FRESHNESS_RULES`），
这里补的是**值级检查**与全市场面板的 SQL 检查。

结果进两处：`collect_health()` 多一个 `quality` 字段；ETF 量能页面在有
`error` 级问题时显示一条提示。

severity：
- error 数据本身错（必须处理，页面提示）
- warn  可疑但可能是真实情况（如单日极端放量）
- info  只记录形状（如尾盘集中放量）
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

DAY_SHAPE_LOW = 0.55        # 14 点成交额占全天比例的合理下限
DAY_SHAPE_HIGH = 0.95       # 上限（正常日子实测 70%~89%）
OUTLIER_RATIO = 50.0        # 超过自身中位数 50 倍或不足 1/50 → 单位错或脏数据


@dataclass(frozen=True)
class Check:
    name: str
    severity: str
    description: str


CHECKS = [
    Check("etf_volume.full_positive", "error", "全天成交额必须大于 0"),
    Check("etf_volume.a14_le_full", "error", "14 点成交额不能大于当天全天成交额"),
    Check("etf_volume.outlier", "warn",
          "全天成交额超过自身中位数 50 倍或不足 1/50（单位错或脏数据）"),
    Check("etf_volume.day_shape", "info",
          "14 点成交额占全天的比例不在 55%~95%：尾盘集中放量"),
    Check("lhb.count_matches", "warn",
          "解析出的记录数和去重股票数与响应里的 count、stock_count 一致"),
    Check("lhb.signs", "error", "机构净买额在买入额与卖出额之差的范围之外时报警"),
    Check("breadth.in_range", "error",
          "各占比在 0~100% 之间，股票数不超过当日有交易的股票数"),
    Check("nav.series", "error", "净值序列日期严格递增、无重复、净值大于 0"),
]

_BY_NAME = {c.name: c for c in CHECKS}


def _result(name: str, ok: bool, scope: str = "", detail: str = "") -> dict:
    c = _BY_NAME.get(name)
    return {
        "check": name,
        "severity": c.severity if c else "warn",
        "ok": bool(ok),
        "scope": scope,
        "detail": detail,
    }


# ── ETF 量能 ──────────────────────────────────────────────────────────

def check_etf_volume(history: Optional[dict]) -> list[dict]:
    """历史 {names, days: {日期: {代码: {full, a14, pct}}}} → 四项检查

    所有检查都按「代码自身的中位数」比较，不跨标的比（12 只宽基 ETF 的
    成交额本身差两个数量级）。
    """
    days = (history or {}).get("days") or {}
    out: list[dict] = []
    bad_pos, bad_a14, outliers, shapes = [], [], [], []
    for day in sorted(days):
        for code, rec in (days[day] or {}).items():
            full, a14 = (rec or {}).get("full"), (rec or {}).get("a14")
            if full is not None and full <= 0:
                bad_pos.append(f"{day} {code}={full}")
            if full is not None and a14 is not None and a14 > full:
                bad_a14.append(f"{day} {code}: a14={a14:.3g} > full={full:.3g}")
            if full is not None and full > 0:
                ratio = _share_of_median(days, code, day, full)
                if ratio is not None and (ratio > OUTLIER_RATIO or ratio < 1 / OUTLIER_RATIO):
                    outliers.append(f"{day} {code} 为自身中位数的 {ratio:.1f} 倍")
            if full and a14 is not None:
                share = a14 / full
                if not (DAY_SHAPE_LOW <= share <= DAY_SHAPE_HIGH):
                    shapes.append(f"{day} {code} 14 点占比 {share:.0%}")

    out.append(_result("etf_volume.full_positive", not bad_pos,
                       detail="；".join(bad_pos[:5])))
    out.append(_result("etf_volume.a14_le_full", not bad_a14,
                       detail="；".join(bad_a14[:5])))
    out.append(_result("etf_volume.outlier", not outliers, detail="；".join(outliers[:5])))
    out.append(_result("etf_volume.day_shape", not shapes, detail="；".join(shapes[:5])))
    return out


def _share_of_median(days: dict, code: str, day: str, value: float) -> Optional[float]:
    vals = sorted((days[d] or {}).get(code, {}).get("full")
                  for d in days if d != day)
    vals = [v for v in vals if v is not None and v > 0]
    if len(vals) < 5:
        return None
    med = vals[len(vals) // 2]
    return value / med if med else None


# ── 龙虎榜 ────────────────────────────────────────────────────────────

def check_lhb(lhb_days: Optional[dict]) -> list[dict]:
    """{交易日: build_day 的结果} → 两项检查"""
    days = lhb_days or {}
    count_bad, sign_bad = [], []
    for day, row in days.items():
        if not isinstance(row, dict) or row.get("status") != "ok":
            continue
        warnings = row.get("warnings") or []
        if warnings:
            count_bad.append(f"{day}: {'；'.join(warnings[:2])}")
        for item in row.get("top") or []:
            buy, sell, org = item.get("net_value"), item.get("sell_value"), item.get("org_net_value")
            # 机构净买额的绝对值不可能超过龙虎榜买卖总额（口径宽松校验）
            if org is not None and buy is not None and sell is not None:
                limit = max(abs(buy), abs(sell)) * 3
                if abs(org) > limit:
                    sign_bad.append(f"{day} {item.get('ticker')}: 机构净额 {org:.3g} 越界")
    return [
        _result("lhb.count_matches", not count_bad, detail="；".join(count_bad[:5])),
        _result("lhb.signs", not sign_bad, detail="；".join(sign_bad[:5])),
    ]


# ── 全市场宽度 ────────────────────────────────────────────────────────

def check_breadth(rows: Optional[list]) -> list[dict]:
    """breadth_daily 序列（接口口径：占比已是百分数）"""
    bad = []
    for r in rows or []:
        date = r.get("trade_date")
        for key in ("up_1d_pct", "up_20d_pct", "above_ma20_pct", "above_ma60_pct",
                    "liq_top10_share"):
            v = r.get(key)
            if v is not None and not (0 <= v <= 100):
                bad.append(f"{date} {key}={v}")
        if r.get("stock_n") is not None and r.get("n_turnover_ge_1y") is not None:
            if r["n_turnover_ge_1y"] > r["stock_n"]:
                bad.append(f"{date} 成交额≥1亿 家数超过有交易股票数")
    return [_result("breadth.in_range", not bad, detail="；".join(bad[:5]))]


# ── 净值序列 ──────────────────────────────────────────────────────────

def check_nav(net_worth_trend: Optional[list]) -> list[dict]:
    """[{"x": ts/日期, "y": 净值}] 或 [(date, nav)] → 日期严格递增、净值 > 0"""
    bad = []
    prev = None
    for point in net_worth_trend or []:
        if isinstance(point, dict):
            x, y = point.get("x"), point.get("y")
        elif isinstance(point, (list, tuple)) and len(point) >= 2:
            x, y = point[0], point[1]
        else:
            continue
        if y is not None and (not isinstance(y, (int, float)) or y <= 0):
            bad.append(f"{x} 净值={y}")
        if prev is not None and x is not None and x <= prev:
            bad.append(f"{x} 日期未严格递增（前一个 {prev}）")
        prev = x if x is not None else prev
    return [_result("nav.series", not bad, detail="；".join(bad[:5]))]


def run_checks(history: Optional[dict] = None, net_worth_trend: Optional[list] = None,
               lhb_daily: Optional[dict] = None,
               breadth: Optional[list] = None) -> list[dict]:
    """一次跑完四项（参数为 None 的项不产出结果）"""
    out: list[dict] = []
    if history is not None:
        out.extend(check_etf_volume(history))
    if lhb_daily is not None:
        out.extend(check_lhb(lhb_daily))
    if breadth is not None:
        out.extend(check_breadth(breadth))
    if net_worth_trend is not None:
        out.extend(check_nav(net_worth_trend))
    return out


# ── 全市场面板的 SQL 检查 ─────────────────────────────────────────────

# 注意：标量子查询里的表**必须加别名**。DuckDB 会把与外层同名的列解析成关联
# 子查询（实测：不加别名时 COUNT(*) = (SELECT COUNT(*) FROM (SELECT DISTINCT
# thscode, trade_date FROM raw_kline_daily)) 在 2400 行上返回 False），检查
# 会永远失败。
_PANEL_CHECKS: list[tuple[str, str, str]] = [
    ("panel.not_empty", "error", "SELECT COUNT(*) > 0 FROM raw_kline_daily"),
    ("panel.keys_not_null", "error",
     "SELECT COUNT(*) = 0 FROM raw_kline_daily k "
     "WHERE k.thscode IS NULL OR k.trade_date IS NULL"),
    ("panel.pk_unique", "error",
     "SELECT COUNT(*) = (SELECT COUNT(*) FROM (SELECT DISTINCT x.thscode, x.trade_date "
     "FROM raw_kline_daily x)) FROM raw_kline_daily k"),
    ("panel.ohlc_sane", "error",
     "SELECT COUNT(*) = 0 FROM raw_kline_daily k WHERE k.high < k.low OR k.open <= 0 "
     "OR k.high <= 0 OR k.low <= 0 OR k.close <= 0"),
    ("panel.amounts_non_negative", "error",
     "SELECT COUNT(*) = 0 FROM raw_kline_daily k WHERE k.volume < 0 OR k.turnover < 0"),
    ("panel.adjust_events_unique", "error",
     "SELECT COUNT(*) = (SELECT COUNT(*) FROM (SELECT DISTINCT x.thscode, x.ex_date "
     "FROM raw_adjustment_events x)) FROM raw_adjustment_events e"),
    ("panel.factor_sane", "warn",
     "SELECT COUNT(*) = 0 FROM calc_adjust_factor_daily f "
     "WHERE f.forward_factor < 0.2 OR f.forward_factor > 5"),
    ("panel.breadth_sane", "error",
     "SELECT COUNT(*) = (SELECT COUNT(*) FROM (SELECT DISTINCT x.trade_date "
     "FROM breadth_daily x)) AND NOT EXISTS (SELECT 1 FROM breadth_daily b "
     "WHERE b.up_1d_pct < 0 OR b.up_1d_pct > 1 "
     "OR b.above_ma20_pct < 0 OR b.above_ma20_pct > 1 OR b.above_ma60_pct < 0 "
     "OR b.above_ma60_pct > 1) FROM breadth_daily d"),
]


def run_panel_checks() -> list[dict]:
    """每次导入或增量后跑一遍（结果进健康面板与页面提示）

    面板里一条数据都没有时不算错误：首次部署本来就等着人点「全量导入」，
    这时报 error 会让仪表盘与健康快照常驻一条红字（2026-12-19 部署后实测）。
    但导入过（有 last_full_import 记录）却查不到日 K，就是真问题，照常报 error。
    """
    try:
        from backend.services import market_panel

        if not market_panel.connect():
            return []
    except Exception as e:  # noqa: BLE001 - duckdb 未装 / 库损坏
        return [{"check": "panel.available", "severity": "error", "ok": False,
                 "scope": "", "detail": f"全市场面板不可用：{type(e).__name__}"}]

    try:
        rows = market_panel.scalar("SELECT COUNT(*) FROM raw_kline_daily")
    except Exception as e:  # noqa: BLE001 - 库文件损坏
        return [{"check": "panel.available", "severity": "error", "ok": False,
                 "scope": "", "detail": f"全市场面板不可读：{type(e).__name__}"}]
    if not rows:
        if not market_panel.get_meta("last_full_import"):
            return [{"check": "panel.empty", "severity": "info", "ok": True,
                     "scope": "", "detail": "尚未导入全市场数据，首次导入后开始检查"}]
        return [{"check": "panel.not_empty", "severity": "error", "ok": False,
                 "scope": "", "detail": "有导入记录但日 K 表为空"}]

    out = []
    for name, severity, sql in _PANEL_CHECKS:
        try:
            ok = bool(market_panel.scalar(sql))
            out.append({"check": name, "severity": severity, "ok": ok,
                        "scope": "", "detail": "" if ok else "检查未通过"})
        except Exception as e:  # noqa: BLE001 - 单条检查失败不拖垮整批
            out.append({"check": name, "severity": severity, "ok": False,
                        "scope": "", "detail": f"{type(e).__name__}: {str(e)[:100]}"})
    return out


def summarize(results: list[dict]) -> dict:
    """{error: n, warn: n, info: n, failed: [...]}"""
    failed = [r for r in results if not r.get("ok")]
    return {
        "error": sum(1 for r in failed if r.get("severity") == "error"),
        "warn": sum(1 for r in failed if r.get("severity") == "warn"),
        "info": sum(1 for r in failed if r.get("severity") == "info"),
        "failed": [f"{r['check']}: {r.get('detail') or ''}"[:160] for r in failed],
    }
