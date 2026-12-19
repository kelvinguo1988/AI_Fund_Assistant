"""宽基 ETF 量能监控（交易日 14:00 推送飞书，2026-12-13）

监控「国家队常买」的宽基 ETF 今天是否放量。口径参考过外部周报
（本周日均成交额 ÷ 前 20 个交易日日均），放到 14:00 做了两处纠正：

1. **时点折算**：14:00 当天只走完约 3/4 的交易时间，拿「截至 14:00 的
   成交额」直接比「前 20 日全天均值」会系统性低估。所以
        折算全天成交额 = 截至时点成交额 ÷ share(时点)
        量能倍数     = 折算全天成交额 ÷ 近 20 个交易日全天均值
   share 取自 SHARE_CURVE（下面有测法），再按标的用 SHARE_14H_BY_CODE 微调。
2. **只陈述数字**：成交额分不出交易主体，所以卡片固定带一句声明，
   不做任何「资金意图」推断。

非交易时段（手动预览、补跑）：行情是上一交易日的全天数据，系数取 1.0，
卡片里注明「未折算」。

采集链（每次运行：NAS 上典型 13 个请求，其中雪球最多 13 个）：
- 实时行情：腾讯批量（1 个请求）→ 东财 fund_etf_spot_em → 雪球批量行情
- 日线基准：东财 fund_etf_hist_em（首次失败后本轮跳过东财并静默 1 小时）
  → 雪球日线 → 自存历史里的全天成交额；都没有时只列成交额、不出倍数
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import threading
import time
from datetime import date, datetime, timedelta
from typing import Optional

import requests

from backend.utils.timezone import now_beijing

logger = logging.getLogger(__name__)

# ── 口径 ──────────────────────────────────────────────────────────────
BASE_DAYS = 20            # 基准：近 N 个交易日全天成交额的均值
MIN_BASE_DAYS = 10        # 日线少于这么多天就不出倍数
KLINE_FETCH = BASE_DAYS + 5
HISTORY_DAYS = 120        # 自存历史保留的交易日数
A14_WINDOW = ((13, 55), (14, 15))   # 只有落在这个窗口里的盘中采样才记 a14
EM_KLINE_COOLDOWN = 3600.0          # 东财日线失败后的静默期

HISTORY_KEY = "etf_volume_history"
LATEST_KEY = "etf_volume_latest"
PREVIEW_COOLDOWN = 60.0             # 预览接口的最小间隔（防连点打行情源）
PUSH_REUSE_SECONDS = 300.0          # 刚算过且清单没变：直接推那一份，不重算
MAX_CARD_CHARS = 2900               # 飞书卡片正文上限 3000
DISCLAIMER = "量能只反映交易活跃度，不能区分交易主体，不代表任何机构动向。"

DEFAULT_HIGH_X = 1.5      # 折算倍数 ≥ → 放量
DEFAULT_LOW_X = 0.6       # 折算倍数 ≤ → 缩量
DEFAULT_SURGE_X = 3.0     # 折算倍数 ≥ → 第一档「关注」（2026-12-13）
# 三档分级（2026-12-13 用户需求：抓国家队进场 + 数倍到十倍的牛熊转折信号）
#   ≥ watch_x     → 🟡 关注（3x，温和放量）
#   ≥ notable_x   → 🟠 明显异动（5x，疑似国家队/大资金进场）
#   ≥ extreme_x   → 🔴 极端放量（8x+，可能开启一轮牛熊，最醒目）
DEFAULT_NOTABLE_X = 5.0
DEFAULT_EXTREME_X = 8.0
TIER_ORDER = {"": 0, "watch": 1, "notable": 2, "extreme": 3}
TIER_LABEL = {"watch": "关注", "notable": "明显异动", "extreme": "极端放量"}
TIER_EMOJI = {"watch": "🟡", "notable": "🟠", "extreme": "🔴"}
MAX_WATCHLIST = 40

CFG_WATCHLIST = "etf_volume_watchlist"
CFG_HIGH_X = "etf_volume_high_x"
CFG_LOW_X = "etf_volume_low_x"
CFG_SURGE_X = "etf_volume_surge_x"     # 关注阈值（原异常放量，2026-12-13）
CFG_NOTABLE_X = "etf_volume_notable_x"   # 明显异动阈值（5x）
CFG_EXTREME_X = "etf_volume_extreme_x"   # 极端放量阈值（8x）

GROUPS = ["沪深300", "中证500", "中证1000", "上证50", "创业板", "科创50"]
DEFAULT_WATCHLIST = [
    {"code": "510300", "name": "沪深300ETF华泰柏瑞", "group": "沪深300"},
    {"code": "510310", "name": "沪深300ETF易方达", "group": "沪深300"},
    {"code": "510330", "name": "沪深300ETF华夏", "group": "沪深300"},
    {"code": "159919", "name": "沪深300ETF嘉实", "group": "沪深300"},
    {"code": "510500", "name": "中证500ETF南方", "group": "中证500"},
    {"code": "512500", "name": "中证500ETF华夏", "group": "中证500"},
    {"code": "512100", "name": "中证1000ETF南方", "group": "中证1000"},
    {"code": "159845", "name": "中证1000ETF华夏", "group": "中证1000"},
    {"code": "510050", "name": "上证50ETF华夏", "group": "上证50"},
    {"code": "159915", "name": "创业板ETF易方达", "group": "创业板"},
    {"code": "588000", "name": "科创50ETF华夏", "group": "科创50"},
    {"code": "588080", "name": "科创50ETF易方达", "group": "科创50"},
]

# 各时点累计成交占全天的比例（bar 结束时刻 → 占比）。
# 测法：12 只标的 2026-11-27~12-11 共 11 个交易日的 5 分钟线，逐日算
# 「截至该时点的累计成交额 ÷ 当日全天成交额」，取 132 个样本的中位数。
SHARE_CURVE = [
    ("09:35", 0.052), ("09:40", 0.081), ("09:45", 0.115), ("09:50", 0.142),
    ("09:55", 0.171), ("10:00", 0.195), ("10:05", 0.235), ("10:10", 0.250),
    ("10:15", 0.274), ("10:20", 0.289), ("10:25", 0.301), ("10:30", 0.316),
    ("10:35", 0.348), ("10:40", 0.372), ("10:45", 0.387), ("10:50", 0.408),
    ("10:55", 0.425), ("11:00", 0.439), ("11:05", 0.461), ("11:10", 0.478),
    ("11:15", 0.492), ("11:20", 0.503), ("11:25", 0.522), ("11:30", 0.540),
    ("13:05", 0.568), ("13:10", 0.588), ("13:15", 0.608), ("13:20", 0.625),
    ("13:25", 0.640), ("13:30", 0.654), ("13:35", 0.684), ("13:40", 0.704),
    ("13:45", 0.721), ("13:50", 0.743), ("13:55", 0.760), ("14:00", 0.775),
    ("14:05", 0.791), ("14:10", 0.812), ("14:15", 0.831), ("14:20", 0.842),
    ("14:25", 0.855), ("14:30", 0.868), ("14:35", 0.885), ("14:40", 0.907),
    ("14:45", 0.930), ("14:50", 0.959), ("14:55", 0.983), ("15:00", 1.000),
]
# 14:00 这一点的按标的占比：组内中位数 0.775，但 P10 0.573、P90 0.855 ——
# 标的之间差得远（尾盘集合竞价占比不同），所以按标的用「自身 14 点占比 ÷ 组中位数」微调。
SHARE_14H_MID = 0.775
SHARE_14H_BY_CODE = {
    "510300": 0.701, "510310": 0.790, "510330": 0.777, "159919": 0.770,
    "510500": 0.813, "512500": 0.753, "512100": 0.736, "159845": 0.784,
    "510050": 0.726, "159915": 0.814, "588000": 0.815, "588080": 0.807,
}

_TX_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"


class BusyError(RuntimeError):
    """已有一轮量能计算在进行中"""


class CooldownError(RuntimeError):
    """预览太频繁：距上次不足 PREVIEW_COOLDOWN 秒（left = 还要等几秒）"""

    def __init__(self, left: float) -> None:
        super().__init__(left)
        self.left = left


# ── 时点折算 ──────────────────────────────────────────────────────────

_CURVE = [((int(t[:2]) * 60 + int(t[3:])), s) for t, s in SHARE_CURVE]
_BAR = 5                                          # 曲线是 5 分钟线
_OPEN, _NOON, _PM, _T14, _CLOSE = 9 * 60 + 30, 11 * 60 + 30, 13 * 60, 14 * 60, 15 * 60


def _share_at(mins: float) -> float:
    """组曲线上 mins 时刻的累计占比：相邻两个 bar 结束时刻之间线性插值"""
    if mins >= _CLOSE:
        return 1.0
    t1, s1 = _CURVE[0]
    if mins <= t1:
        return s1 * max(mins - _OPEN, 0.0) / (t1 - _OPEN)
    for (t0, s0), (t1, s1) in zip(_CURVE, _CURVE[1:]):
        if mins <= t1:
            # 13:05 这根 bar 是从 13:00 开始的：午休不是交易时间，不能拿 11:30 起来插值
            start = max(t0, t1 - _BAR)
            return s0 + (s1 - s0) * (mins - start) / (t1 - start)
    return _CURVE[-1][1]


def expected_share(code: str, when: datetime) -> Optional[float]:
    """截至 when 时刻，全天成交额已经走完的比例；开盘前返回 None

    午休按 11:30 算；15:00 起恒为 1.0（全天数据不做任何折算）。
    有实测值的标的在 14:00 精确等于自己的占比；其余时刻从组曲线过渡过去：
    13:00~14:00 把与组中位数的差值线性放进来，14:00 之后把组曲线剩余的
    爬坡按比例缩放（收盘时仍回到 1.0）。没有实测值的标的直接用组曲线。
    """
    mins = when.hour * 60 + when.minute + when.second / 60.0
    if mins < _OPEN:
        return None
    if mins >= _CLOSE:
        return 1.0
    if _NOON <= mins < _PM:
        return _share_at(_NOON)
    share = _share_at(mins)
    own = SHARE_14H_BY_CODE.get(code)
    if not own:
        return share
    if mins >= _T14:
        share = own + (share - SHARE_14H_MID) * (1 - own) / (1 - SHARE_14H_MID)
    elif mins >= _PM:
        # 午休不算交易时间：权重按 13:00 之后的分钟数放进来
        share += (own - SHARE_14H_MID) * (mins - _PM) / (_T14 - _PM)
    return min(share, 1.0)


# ── 配置 ──────────────────────────────────────────────────────────────

def _f(v) -> Optional[float]:
    if v in (None, "", "-", "--"):
        return None
    try:
        out = float(v)
    except (TypeError, ValueError):
        return None
    return None if out != out else out


_DEFAULT_GROUP = {w["code"]: w["group"] for w in DEFAULT_WATCHLIST}


def infer_group(name: str) -> str:
    """从 ETF 名称推断指数族（顺序有讲究：科创50 要先于 上证50 的「50」命中）"""
    for group, kw in (("沪深300", "300"), ("中证500", "500"), ("中证1000", "1000"),
                      ("创业板", "创业"), ("科创50", "科创"), ("上证50", "50")):
        if kw in (name or ""):
            return group
    return "其他"


def _group_of(code: str, name: str, group: str = "") -> str:
    """分组：显式给的 → 名称推断 → 默认清单里的 → 其他"""
    found = infer_group(name) if name else ""
    return (group or found or _DEFAULT_GROUP.get(code) or "其他")[:12]


def _norm_watch(raw) -> list:
    """清单归一化：6 位数字代码、去重；不合法直接 ValueError（接口转 400）"""
    if not isinstance(raw, list):
        raise ValueError("监控清单必须是数组")
    if len(raw) > MAX_WATCHLIST:
        raise ValueError(f"监控清单最多 {MAX_WATCHLIST} 只")
    out, seen = [], set()
    for i, item in enumerate(raw):
        code = str(item.get("code", "") if isinstance(item, dict) else item).strip()
        if len(code) != 6 or not code.isdigit():
            raise ValueError(f"第 {i + 1} 个代码不是 6 位数字：{code or '空'}")
        if code in seen:
            continue
        seen.add(code)
        name = str(item.get("name") or "").strip() if isinstance(item, dict) else ""
        group = str(item.get("group") or "").strip() if isinstance(item, dict) else ""
        out.append({"code": code, "name": name[:30], "group": _group_of(code, name, group)})
    if not out:
        raise ValueError("监控清单不能为空")
    return out


def _threshold(raw, default: float) -> float:
    v = _f(raw)
    return v if v is not None and 0 < v <= 10 else default


async def get_config(db) -> dict:
    from sqlalchemy import select

    from backend.models.system_config import SystemConfig

    rows = (await db.execute(select(SystemConfig).where(
        SystemConfig.config_key.in_([CFG_WATCHLIST, CFG_HIGH_X, CFG_LOW_X,
                                      CFG_SURGE_X, CFG_NOTABLE_X, CFG_EXTREME_X])
    ))).scalars().all()
    kv = {r.config_key: (r.config_value or "") for r in rows}
    watch = DEFAULT_WATCHLIST
    if kv.get(CFG_WATCHLIST):
        try:
            watch = _norm_watch(json.loads(kv[CFG_WATCHLIST]))
        except (ValueError, TypeError):
            logger.warning("etf_volume_watchlist 配置值不合法，回退默认清单")
    return {
        "watchlist": copy.deepcopy(watch),
        "high_x": _threshold(kv.get(CFG_HIGH_X), DEFAULT_HIGH_X),
        "low_x": _threshold(kv.get(CFG_LOW_X), DEFAULT_LOW_X),
        "surge_x": _threshold(kv.get(CFG_SURGE_X), DEFAULT_SURGE_X),
        "notable_x": _threshold(kv.get(CFG_NOTABLE_X), DEFAULT_NOTABLE_X),
        "extreme_x": _threshold(kv.get(CFG_EXTREME_X), DEFAULT_EXTREME_X),
        "default_watchlist": copy.deepcopy(DEFAULT_WATCHLIST),
        "max_watchlist": MAX_WATCHLIST,
    }


async def save_config(db, changes: dict) -> dict:
    """只写 changes 里出现的字段；不合法抛 ValueError，不会落下半截配置"""
    from sqlalchemy import select

    from backend.models.system_config import SystemConfig
    from backend.utils.timezone import now_beijing

    if not isinstance(changes, dict):
        raise ValueError("请求体必须是对象")
    updates: dict = {}
    if "watchlist" in changes:
        updates[CFG_WATCHLIST] = json.dumps(
            _norm_watch(changes["watchlist"]), ensure_ascii=False)
    for key, field in ((CFG_HIGH_X, "high_x"), (CFG_LOW_X, "low_x"),
                       (CFG_SURGE_X, "surge_x"), (CFG_NOTABLE_X, "notable_x"),
                       (CFG_EXTREME_X, "extreme_x")):
        if field in changes:
            v = changes[field]
            # high/low 是涨跌二分类阈值 0~10；三档量能阈值可以更大（极端 8~10x）0~20
            hi = 10 if field in ("high_x", "low_x") else 20
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= hi:
                raise ValueError(f"{field} 必须是 0~{hi} 之间的数字")
            updates[key] = f"{float(v):g}"
    if not updates:
        return await get_config(db)

    cur = await get_config(db)
    hx = float(updates[CFG_HIGH_X]) if CFG_HIGH_X in updates else cur["high_x"]
    lx = float(updates[CFG_LOW_X]) if CFG_LOW_X in updates else cur["low_x"]
    sq = float(updates[CFG_SURGE_X]) if CFG_SURGE_X in updates else cur["surge_x"]
    nb = float(updates[CFG_NOTABLE_X]) if CFG_NOTABLE_X in updates else cur["notable_x"]
    ex = float(updates[CFG_EXTREME_X]) if CFG_EXTREME_X in updates else cur["extreme_x"]
    if hx <= lx:
        raise ValueError("放量阈值必须大于缩量阈值")
    if not (sq <= nb <= ex):
        raise ValueError("阈值必须满足：关注 ≤ 明显异动 ≤ 极端放量")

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
            db.add(SystemConfig(config_key=key, config_value=value,
                                description="etf volume monitor", updated_at=now))
    await db.commit()
    return await get_config(db)


# ── 采集 ──────────────────────────────────────────────────────────────

def _parse_when(*cands) -> Optional[datetime]:
    """腾讯 14 位（20261211150003）或 'YYYY-MM-DD HH:MM[:SS]' → datetime"""
    for raw in cands:
        s = str(raw or "").strip()
        if len(s) == 14 and s.isdigit():
            fmt = "%Y%m%d%H%M%S"
        elif len(s) == 19:
            fmt = "%Y-%m-%d %H:%M:%S"
        elif len(s) == 16:
            fmt = "%Y-%m-%d %H:%M"
        else:
            continue
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _norm_row(kind: str, raw: dict, sampled_at: datetime) -> dict:
    """各来源的行情行 → {name, price, pct, amount(元), when, date}"""
    when = None
    if kind == "eastmoney":
        # 东财的「更新时间」可能只有时分秒，日期在「数据日期」里
        upd = str(raw.get("time") or "").strip()
        if len(upd) >= 16:
            when = _parse_when(upd)
        else:
            day = str(raw.get("date") or "").strip()[:10] or sampled_at.date().isoformat()
            when = _parse_when(f"{day} {upd or '15:00:00'}")
    else:
        when = _parse_when(raw.get("time"), raw.get("date"))
    return {
        "name": str(raw.get("name") or ""),
        "price": _f(raw.get("price")),
        "pct": _f(raw.get("pct")),
        "amount": _f(raw.get("amount")),
        "when": when,
        "date": when.date().isoformat() if when else str(raw.get("date") or "")[:10],
    }


def _tencent_batch(codes: list) -> dict:
    """[线程内] 腾讯批量行情 → {code: 行}（复用 ETF 快照链的解析器）"""
    from backend.services.etf_spot_tencent import (
        TX_TIMEOUT, parse_tencent_etf_batch, to_tencent_etf_code,
    )
    from backend.services.fund_realtime_service import TENCENT_URL

    resp = requests.get(
        TENCENT_URL.format(codes=",".join(to_tencent_etf_code(c) for c in codes)),
        headers={"User-Agent": _TX_UA}, timeout=TX_TIMEOUT,
    )
    resp.encoding = "gbk"
    return parse_tencent_etf_batch(resp.text)


async def _tencent_rows(codes: list) -> dict:
    """腾讯批量行情（50 只一个请求）；共享熔断器已跳闸时不再去撞"""
    from backend.services.etf_spot_tencent import TX_BATCH_GAP, TX_BATCH_SIZE
    from backend.services.fund_realtime_service import TENCENT_SOURCE, FundRealtimeService

    if not FundRealtimeService._source_available(TENCENT_SOURCE):
        return {}
    out: dict = {}
    for i in range(0, len(codes), TX_BATCH_SIZE):
        rows = await asyncio.to_thread(_tencent_batch, codes[i:i + TX_BATCH_SIZE])
        out.update(rows)
        if i + TX_BATCH_SIZE < len(codes):
            await asyncio.sleep(TX_BATCH_GAP)
    return out


async def _em_spot_rows(codes: list) -> dict:
    """东财全市场 ETF 快照里挑出所需代码；共享熔断器已跳闸时不再去撞"""
    import akshare as ak

    from backend.data_sources.akshare_adapter import AKShareAdapter
    from backend.services.fund_realtime_service import EM_SOURCE, FundRealtimeService

    if not FundRealtimeService._source_available(EM_SOURCE):
        return {}
    df = await AKShareAdapter()._call(ak.fund_etf_spot_em, _max_attempts=1)
    out: dict = {}
    if df is None or len(df) == 0:
        return out
    want = set(codes)
    for _, row in df.iterrows():
        code = str(row.get("代码", ""))
        if code in want:
            out[code] = {"name": row.get("名称"), "price": row.get("最新价"),
                         "pct": row.get("涨跌幅"), "amount": row.get("成交额"),
                         "time": row.get("更新时间", ""), "date": row.get("数据日期", "")}
    return out


async def _xq_quotes(codes: list) -> dict:
    from backend.data_sources import xueqiu_source

    return await xueqiu_source.get_quotes(codes)


async def _fetch_missing(codes: list, step) -> dict:
    """跑一级采集；失败只记日志返回空（降级链靠下一级兜）"""
    if not codes:
        return {}
    try:
        return await step(codes) or {}
    except Exception as e:
        logger.warning("量能监控行情采集失败 %s: %s: %s",
                       getattr(step, "__name__", step), type(e).__name__, str(e)[:120])
        return {}


async def fetch_quotes(codes: list, sampled_at: datetime) -> tuple:
    """实时行情：腾讯 → 东财 → 雪球（逐级只补缺失的代码）→ ({code: 行}, 来源名)"""
    want = set(codes)
    rows: dict = {}
    source = ""
    tx = {c: r for c, r in (await _fetch_missing(codes, _tencent_rows)).items() if c in want}
    if tx:
        rows.update({c: _norm_row("tencent", r, sampled_at) for c, r in tx.items()})
        source = "腾讯"
    missing = [c for c in codes if c not in rows]
    em = {c: r for c, r in (await _fetch_missing(missing, _em_spot_rows)).items() if c in want}
    if em:
        rows.update({c: _norm_row("eastmoney", r, sampled_at) for c, r in em.items()})
        source = "+".join(s for s in (source, "东财") if s)
    missing = [c for c in codes if c not in rows]
    xq = await _fetch_missing(missing, _xq_quotes)
    if xq:
        rows.update({c: _norm_row("xueqiu", r, sampled_at) for c, r in xq.items() if c in want})
        source = "+".join(s for s in (source, "雪球") if s)
    return rows, source


async def _em_kline(code: str, start: str, end: str) -> list:
    import akshare as ak

    from backend.data_sources.akshare_adapter import AKShareAdapter

    df = await AKShareAdapter()._call(
        ak.fund_etf_hist_em, symbol=code, period="daily", start_date=start,
        end_date=end, adjust="", _max_attempts=1,
    )
    out = []
    if df is None or len(df) == 0:
        return out
    for _, row in df.iterrows():
        day, amt = str(row.get("日期", ""))[:10], _f(row.get("成交额"))
        if len(day) == 10 and amt is not None:
            out.append((day, amt))
    return sorted(out)


async def _xq_kline(code: str) -> list:
    from backend.data_sources import xueqiu_source

    bars = await xueqiu_source.get_kline(code, count=KLINE_FETCH)
    return [(b["date"], b["amount"]) for b in bars if b.get("amount") is not None]


_em_kline_fail_until = 0.0


async def fetch_daily(codes: list, end: date) -> tuple:
    """日线基准：{code: [(日期, 全天成交额元)] 升序}, 来源名}

    东财日线 → 雪球日线。东财第一次失败后本轮不再打它，并静默 1 小时
    （NAS 上东财 K 线恒失败，不值得每次都去等它超时）。雪球失败由
    xueqiu_source 自己进冷却，后面的代码会立即跳过。
    """
    global _em_kline_fail_until
    series: dict = {}
    src_of: dict = {}
    em_ok = time.time() >= _em_kline_fail_until
    start = (end - timedelta(days=45)).strftime("%Y%m%d")
    end_s = end.strftime("%Y%m%d")
    for code in codes:
        bars = []
        if em_ok:
            try:
                bars = await _em_kline(code, start, end_s)
            except Exception as e:
                em_ok = False
                _em_kline_fail_until = time.time() + EM_KLINE_COOLDOWN
                logger.info("东财日线不可用，改用雪球日线: %s: %s", type(e).__name__, str(e)[:100])
        src = "东财日线"
        if not bars:
            src = "雪球日线"
            try:
                bars = await _xq_kline(code) or []
            except Exception as e:          # xueqiu_source 已记 error_logs 并进入冷却
                logger.warning("雪球日线失败 %s: %s: %s", code, type(e).__name__, str(e)[:100])
                bars = []
        if bars:
            series[code] = bars
            src_of[code] = src
    used = sorted(set(src_of.values()))
    return series, "+".join(used)


# ── 计算 ──────────────────────────────────────────────────────────────

def _hist_days(hist) -> dict:
    days = hist.get("days") if isinstance(hist, dict) else None
    return days if isinstance(days, dict) else {}


def _baseline(code: str, bars, hist_days: dict, quote_date: str) -> tuple:
    """(近 BASE_DAYS 个交易日全天成交额均值, 实际天数)。日线不足时用自存历史补；
    合计仍不足 MIN_BASE_DAYS 天 → (None, 天数)。只算严格早于 quote_date 的日子。"""
    mean, n, _gap, _end = _baseline_detail(code, bars, hist_days, quote_date)
    return mean, n


def _baseline_detail(code: str, bars, hist_days: dict, quote_date: str) -> tuple:
    """(均值, 天数, 缺口交易日数, 基准末点日期)

    2026-12-19（M6）：原实现只要求凑够 10 天，不看最近一根是哪天的 —— 日线源
    停摆两周后倍数照样算得出来，只是基准整体偏旧。这里同时返回基准末点与
    「末点到 quote_date 之间缺了几个交易日」，缺 1 天以上时页面在倍数后面注明。
    保留数字并标注，不拒绝计算（带标注的数字比没有数字有用）。
    """
    pts = [(d, a) for d, a in (bars or []) if d < quote_date]
    if len(pts) < BASE_DAYS and hist_days:
        have = {d for d, _ in pts}
        for d in sorted(hist_days, reverse=True):
            if d >= quote_date:
                continue
            full = (hist_days[d].get(code) or {}).get("full")
            if full is not None and d not in have:
                pts.append((d, full))
                have.add(d)
            if len(pts) >= BASE_DAYS:
                break
    pts.sort()
    pts = pts[-BASE_DAYS:]
    if len(pts) < MIN_BASE_DAYS:
        return None, len(pts), None, None
    end = pts[-1][0]
    gap = _trading_gap(end, quote_date)
    return sum(a for _, a in pts) / len(pts), len(pts), gap, end


def _trading_gap(end: str, quote_date: str) -> Optional[int]:
    """(end, quote_date) 之间缺了几个交易日（end 之后、quote_date 之前）"""
    from backend.data_sources.trading_calendar import is_trading_day

    try:
        d = date.fromisoformat(str(end)[:10])
        q = date.fromisoformat(str(quote_date)[:10])
    except (TypeError, ValueError):
        return None
    if d >= q:
        return 0
    gap, cur = 0, d + timedelta(days=1)
    while cur < q and gap < 60:
        if is_trading_day(cur):
            gap += 1
        cur += timedelta(days=1)
    return gap


def _flag(mult, high_x: float, low_x: float) -> str:
    if mult is None:
        return ""
    if mult >= high_x:
        return "high"
    return "low" if mult <= low_x else ""


def _tier(mult, watch_x: float, notable_x: float, extreme_x: float) -> str:
    """量能分级（2026-12-13）：由强到弱 extreme / notable / watch / ''。

    与 _flag 正交：_flag 只管放量/缩量的二分类（配色沿用），
    _tier 是三档强度分级，用于「国家队进场 / 牛熊转折」这种强信号提醒。
    """
    if mult is None:
        return ""
    if mult >= extreme_x:
        return "extreme"
    if mult >= notable_x:
        return "notable"
    if mult >= watch_x:
        return "watch"
    return ""


def _agg(items: list, high_x: float, low_x: float) -> Optional[dict]:
    """合计：成交额累加；倍数 = Σ折算全天 ÷ Σ基准（只计两者都有的标的）"""
    ok = [i for i in items if i["status"] == "ok" and i.get("amount") is not None]
    if not ok:
        return None
    both = [i for i in ok if i.get("proj") is not None and i.get("base") is not None]
    sum_proj = sum(i["proj"] for i in both)
    sum_base = sum(i["base"] for i in both)
    sum_amt = sum(i["amount"] for i in both)
    mult = sum_proj / sum_base if both and sum_base > 0 else None
    return {
        "count": len(ok),
        "amount": sum(i["amount"] for i in ok),
        "proj": sum_proj if both else None,
        "base": sum_base if both else None,
        "mult": mult,
        "raw": sum_amt / sum_base if both and sum_base > 0 else None,   # 未折算的倍数
        "flag": _flag(mult, high_x, low_x),
    }


def build_snapshot(watch: list, rows: dict, daily: dict, sampled_at: datetime,
                   high_x: float, low_x: float, quote_source: str, kline_source: str,
                   history=None, surge_x: float = DEFAULT_SURGE_X,
                   notable_x: float = DEFAULT_NOTABLE_X,
                   extreme_x: float = DEFAULT_EXTREME_X) -> dict:
    """纯函数：清单 + 行情 + 日线 → 一份量能快照（卡片和页面都从它渲染）"""
    sampled_date = sampled_at.date().isoformat()
    hist_days = _hist_days(history)
    items, dates = [], {}
    for w in watch:
        code = w["code"]
        row = rows.get(code)
        item = {"code": code, "name": w.get("name") or code, "group": w.get("group") or "其他"}
        if not row or row.get("amount") is None:
            item["status"] = "no_quote"
            items.append(item)
            continue
        quote_date = row.get("date") or sampled_date
        when = row.get("when") or sampled_at
        live = quote_date == sampled_date
        share = expected_share(code, when) if live else 1.0
        base, n, gap, base_end = _baseline_detail(
            code, daily.get(code), hist_days, quote_date)
        proj = row["amount"] / share if share else None
        mult = proj / base if proj is not None and base is not None else None
        item.update({
            "status": "ok", "live": live, "quote_date": quote_date,
            "quote_time": when.strftime("%H:%M"),
            "name": w.get("name") or row.get("name") or code,
            "price": row.get("price"), "pct": row.get("pct"), "amount": row["amount"],
            "share": share, "proj": proj, "base": base, "base_days": n,
            # 基准新鲜度（2026-12-19，M6）：缺 1 个交易日以上时页面要标注
            "base_end": base_end, "base_gap_days": gap,
            "mult": mult, "flag": _flag(mult, high_x, low_x),
            "tier": _tier(mult, surge_x, notable_x, extreme_x),
            "is_surge": mult is not None and mult >= surge_x,
        })
        items.append(item)
        dates[quote_date] = dates.get(quote_date, 0) + 1

    ok = [i for i in items if i["status"] == "ok"]
    quote_date = max(dates, key=dates.get) if dates else sampled_date
    live = bool(ok) and quote_date == sampled_date
    groups = []
    order = {g: i for i, g in enumerate(GROUPS)}
    for g in sorted({i["group"] for i in items}, key=lambda x: (order.get(x, 99), x)):
        agg = _agg([i for i in items if i["group"] == g], high_x, low_x)
        if agg:
            groups.append({"group": g, **agg})
    shares = [i["share"] for i in ok if i.get("share")]
    return {
        "sampled_at": sampled_at.strftime("%Y-%m-%d %H:%M:%S"),
        "quote_date": quote_date,
        "is_live": live,
        "label": sampled_at.strftime("%H:%M") if live else f"{quote_date[5:]} 全天",
        "high_x": high_x, "low_x": low_x,
        "surge_x": surge_x, "notable_x": notable_x, "extreme_x": extreme_x,
        # 分级清单（按倍数降序），卡片据此分档呈现；surge 保留兼容=watch 及以上
        "tiers": sorted(
            ({"code": i["code"], "name": i["name"], "mult": i["mult"], "tier": i["tier"]}
             for i in items if i.get("tier")),
            key=lambda x: (-(x["mult"] or 0)),
        ),
        "surge": sorted(
            ({"code": i["code"], "name": i["name"], "mult": i["mult"]}
             for i in items if i.get("is_surge")),
            key=lambda x: -(x["mult"] or 0),
        ),
        "quote_source": quote_source, "kline_source": kline_source,
        "share_range": [min(shares), max(shares)] if shares else None,
        "total": _agg(items, high_x, low_x),
        "groups": groups,
        "items": items,
        "missing": {
            "no_quote": [i["name"] for i in items if i["status"] == "no_quote"],
            "no_base": [i["name"] for i in ok if i.get("base") is None],
            "no_share": [i["name"] for i in ok if i.get("base") is not None and i.get("proj") is None],
            # 基准末点与缺口交易日（2026-12-19，M6）：页面据此在倍数后标注
            "stale_base": [
                {"code": i["code"], "name": i["name"],
                 "base_end": i.get("base_end"), "gap_days": i.get("base_gap_days")}
                for i in ok if (i.get("base_gap_days") or 0) >= 1
            ],
        },
        "watch_key": "|".join(w["code"] for w in watch),
    }


def update_history(history, daily: dict, snap: dict) -> dict:
    """自存历史：{names, days: {日期: {代码: {full, a14, pct}}}}

    full = 全天成交额（每次拿到的日线都回填）；a14 = 14 点窗口内的盘中成交额，
    留给日后按标的自校准折算系数（这次只用实测的组级系数）。保留最近 120 个交易日。

    2026-12-19（M6）：15:00 之前拿到的、日期等于采样日的 K 线**不入库** ——
    盘中日线接口通常会带上当日还没走完的一根，存成「全天成交额」只走了约
    四分之三（偏低约 23%）。平时 15:05 那次会用完整值覆盖，但若 15:05 失败、
    次日又恰好取不到这只，偏低的值就会进基准。
    """
    days = copy.deepcopy(_hist_days(history))
    at = datetime.strptime(snap["sampled_at"], "%Y-%m-%d %H:%M:%S")
    sampled_day = at.date().isoformat()
    before_close = (at.hour, at.minute) < (15, 0)
    for code, bars in (daily or {}).items():
        for d, amt in bars or []:
            if amt is None:
                continue
            if before_close and d == sampled_day:
                continue                     # 当日未走完的一根，不进历史
            days.setdefault(d, {}).setdefault(code, {})["full"] = amt
    in_a14 = A14_WINDOW[0] <= (at.hour, at.minute) <= A14_WINDOW[1]
    for it in snap["items"]:
        if it["status"] != "ok" or not it.get("live"):
            continue
        if in_a14:
            rec = days.setdefault(it["quote_date"], {}).setdefault(it["code"], {})
            rec["a14"] = it["amount"]
            rec["pct"] = it["pct"]
    for d in sorted(days)[:-HISTORY_DAYS]:
        days.pop(d)
    names = dict(history.get("names") or {}) if isinstance(history, dict) else {}
    names.update({i["code"]: i["name"] for i in snap["items"] if i["status"] == "ok"})
    return {"names": names, "days": days}


# ── 文本 ──────────────────────────────────────────────────────────────

def fmt_yi(v) -> str:
    if v is None:
        return "—"
    yi = v / 1e8
    return f"{yi / 10000:.2f} 万亿" if abs(yi) >= 10000 else f"{yi:,.1f} 亿"


def fmt_x(v) -> str:
    return "—" if v is None else f"{v:.2f}x"


def fmt_pct(v) -> str:
    return "—" if v is None else f"{v:+.2f}%"


def build_title(snap: dict) -> str:
    tiers = snap.get("tiers") or []
    if tiers:
        top = tiers[0]  # 已按倍数降序
        emoji = TIER_EMOJI.get(top["tier"], "🚨")
        label = TIER_LABEL.get(top["tier"], "放量")
        if top["tier"] == "extreme":
            # 极端放量最醒目：用「或开启牛熊」措辞
            return (f"🔴 宽基ETF极端放量 {top['name']} {fmt_x(top['mult'])}"
                    f" · {label} · {snap['label']}")
        return f"{emoji} 宽基ETF{label} · {top['name']} {fmt_x(top['mult'])} · {snap['label']}"
    return f"📊 宽基ETF量能 · {snap['label']}"


def build_card(snap: dict) -> str:
    """飞书 lark_md 正文：只加粗和列表，不用表格和标题；声明固定在最后一行"""
    items = [i for i in snap["items"] if i["status"] == "ok"]
    if not items:
        return ("本次没有取到任何监控标的的行情（腾讯 / 东财 / 雪球均未返回数据）。")
    total = snap["total"] or {}
    if snap["is_live"]:
        head = (f"**{len(items)} 只宽基 ETF 截至 {snap['label']} 成交 {fmt_yi(total['amount'])}，"
                f"折算全天 {fmt_yi(total.get('proj'))}")
    else:
        head = f"**{len(items)} 只宽基 ETF（{snap['quote_date'][5:]}）全天成交 {fmt_yi(total['amount'])}"
    if total.get("mult") is not None:
        head += f"，为近 {BASE_DAYS} 个交易日均值的 {fmt_x(total['mult'])}"
    top = [head + "**"]

    # 三档量能分级置顶（2026-12-13）：抓「国家队进场 / 数倍到十倍的牛熊转折」
    # 极端放量最醒目（红）；明显异动（橙）；关注（黄）。分档列出，达标标的全部置顶。
    tiers = snap.get("tiers") or []
    by_tier = {"extreme": [], "notable": [], "watch": []}
    for t in tiers:
        if t["tier"] in by_tier:
            by_tier[t["tier"]].append(t)
    tier_note = {
        "extreme": ("🔴 **极端放量（≥{x:g}x）**：{items} —— 成交数倍到十倍，可能是新一轮行情的起点，务必盯盘",
                    "red"),
        "notable": ("🟠 **明显异动（≥{x:g}x）**：{items} —— 疑似大资金/国家队进场，值得关注",
                    "#e08a00"),
        "watch":   ("🟡 **温和放量（≥{x:g}x）**：{items}", "#c9a000"),
    }
    xmap = {"extreme": snap.get("extreme_x", DEFAULT_EXTREME_X),
            "notable": snap.get("notable_x", DEFAULT_NOTABLE_X),
            "watch": snap.get("surge_x", DEFAULT_SURGE_X)}
    any_tier = False
    for tk in ("extreme", "notable", "watch"):
        lst = by_tier[tk]
        if not lst:
            continue
        any_tier = True
        tmpl, color = tier_note[tk]
        parts = "、".join(f"<font color='{color}'>**{i['name']} {fmt_x(i['mult'])}**</font>"
                         for i in lst[:6])
        more = f" 等 {len(lst)} 只" if len(lst) > 6 else ""
        top.append(tmpl.format(x=xmap[tk], items=parts) + more)

    high = sorted((i for i in items if i["flag"] == "high"),
                  key=lambda i: -(i["mult"] or 0))
    low = sorted((i for i in items if i["flag"] == "low"),
                 key=lambda i: i["mult"] if i["mult"] is not None else 9e9)
    if high:
        top.append("🔺 放量：" + "、".join(f"{i['name']} {fmt_x(i['mult'])}" for i in high))
    if low:
        top.append("🔻 缩量：" + "、".join(f"{i['name']} {fmt_x(i['mult'])}" for i in low))
    if not high and not low:
        top.append(f"没有标的触及放量（≥{snap['high_x']:g}x）/缩量（≤{snap['low_x']:g}x）或量能异动档（≥{snap.get('surge_x', DEFAULT_SURGE_X):g}x）。")
    top.append("**分组**：" + "｜".join(
        f"{g['group']} {fmt_yi(g['amount'])} {fmt_x(g.get('mult'))}" for g in snap["groups"]))

    body = [f"- {i['name']} {i['code']}：{fmt_yi(i['amount'])} · {fmt_x(i.get('mult'))} · {fmt_pct(i.get('pct'))}"
            for i in sorted(items, key=lambda i: -(i["amount"] or 0))]

    tail = []
    miss = snap.get("missing") or {}
    if miss.get("no_quote"):
        tail.append("未取到行情：" + "、".join(miss["no_quote"]))
    if miss.get("no_base") or miss.get("no_share"):
        names = (miss.get("no_base") or []) + (miss.get("no_share") or [])
        tail.append(f"基准不足（日线不到 {MIN_BASE_DAYS} 个交易日）或尚未开盘，不出倍数：" + "、".join(names))
    # 基准过期标注（2026-12-19，M6）：保留数字并注明，不拒绝计算
    stale = [i for i in items if (i.get("base_gap_days") or 0) >= 1]
    if stale:
        worst = max(stale, key=lambda i: i.get("base_gap_days") or 0)
        tail.append(f"基准截至 {str(worst.get('base_end') or '')[5:]}，"
                    f"缺 {worst.get('base_gap_days')} 个交易日（{len(stale)} 只受影响）")
    src = f"行情 {snap['quote_source'] or '无'} · 日线基准 {snap['kline_source'] or '自存历史'}"
    if snap["is_live"]:
        lo, hi = snap["share_range"]
        tail.append(f"数据来源：{src}；{snap['label']} 累计成交约占全天 {lo:.0%}~{hi:.0%}，"
                    f"已折算（折算前 {fmt_x(total.get('raw'))}）")
    else:
        tail.append(f"数据来源：{src}；非交易时段，为上一交易日全天数据，未折算")
    tail.append(DISCLAIMER)

    # 超长时只压缩逐只明细，合计 / 量能分级 / 来源 / 声明一律保留。
    # 注意省略行（"…其余 N 只"）也要计入预算，否则压缩后加它又超限。
    _head = "**逐只**（成交额 · 量能倍数 · 涨跌）"
    have = list(body)
    def _omit_line(n):
        return f"…其余 {n} 只见页面「ETF 量能」" if n > 0 else ""
    while have and len("\n".join(
            top + [_head] + have + ([_omit_line(len(body) - len(have))] if len(have) < len(body) else []) + tail
    )) > MAX_CARD_CHARS:
        have.pop()
    mid = [_head] + have
    if len(have) < len(body):
        mid.append(_omit_line(len(body) - len(have)))
    return "\n".join(top + mid + tail)


# ── 运行 ──────────────────────────────────────────────────────────────

_run_lock = threading.Lock()
_last_preview_at = 0.0


def preview_cooldown_left() -> float:
    """距可以再次预览还有几秒（给页面按钮用）"""
    return max(0.0, _last_preview_at + PREVIEW_COOLDOWN - time.time())


async def get_latest(db) -> tuple:
    from backend.services.fund_cache_service import get_cached_json

    return await get_cached_json(db, LATEST_KEY)


async def _resolve_channel(db, channel_id, allow_default: bool = True):
    """指定了渠道 → 该渠道；没指定 → 第一个启用的飞书渠道（allow_default=False 时返回 None）"""
    from sqlalchemy import select

    from backend.models.push_channel import PushChannel

    stmt = select(PushChannel).where(
        PushChannel.channel_type == "feishu", PushChannel.enabled.is_(True),
        PushChannel.webhook_url.isnot(None), PushChannel.webhook_url != "",
    )
    if channel_id:
        stmt = stmt.where(PushChannel.id == int(channel_id))
    elif not allow_default:
        return None
    return (await db.execute(stmt.order_by(PushChannel.id))).scalars().first()


async def run_snapshot(db, *, push: bool = False, channel_id=None,
                       now: Optional[datetime] = None, preview: bool = False,
                       allow_default_channel: bool = True) -> dict:
    """算一次量能快照并落库；push=True 时推飞书。

    - channel_id 为空时推给第一个启用的飞书渠道（定时任务传 allow_default_channel=False：
      只推给任务自己配置的渠道）
    - preview=True 受 60s 冷却（CooldownError）；同一时刻只允许一轮计算（BusyError）
    - push=True 且 5 分钟内刚算过、清单没变：直接推那一份，不重算、不再打行情源
    - 一只行情都没取到：不推送（不每天推一张空卡片），原因写在 push_skipped
    """
    global _last_preview_at
    at = now or now_beijing()
    if preview and preview_cooldown_left() > 0:
        raise CooldownError(preview_cooldown_left())
    if not _run_lock.acquire(blocking=False):
        raise BusyError("已有一轮量能计算在进行中，请稍候")
    try:
        if preview:
            _last_preview_at = time.time()      # 失败也算一次，连点不会反复打行情源
        cfg = await get_config(db)
        watch = cfg["watchlist"]
        key = "|".join(w["code"] for w in watch)
        snap = None
        reused = False
        if push and not preview:
            # 刚算过且清单没变：推那一份（页面上预览到什么就推什么）
            latest, _at = await get_latest(db)
            if latest and latest.get("watch_key") == key:
                try:
                    age = (at - datetime.strptime(
                        latest["sampled_at"], "%Y-%m-%d %H:%M:%S")).total_seconds()
                except (TypeError, KeyError, ValueError):
                    age = None
                if age is not None and 0 <= age < PUSH_REUSE_SECONDS:
                    snap = latest
                    reused = True

        if snap is None:
            codes = [w["code"] for w in watch]
            from backend.services.fund_cache_service import (
                get_cached_json, set_cached_json,
            )

            history, _at = await get_cached_json(db, HISTORY_KEY)
            rows, quote_source = await fetch_quotes(codes, at)
            daily, kline_source = await fetch_daily([c for c in codes if c in rows], at.date())
            snap = build_snapshot(watch, rows, daily, at, cfg["high_x"], cfg["low_x"],
                                  quote_source, kline_source, history,
                                  cfg["surge_x"], cfg["notable_x"], cfg["extreme_x"])
            snap["card"] = build_card(snap)
            snap["title"] = build_title(snap)
            if not any(i["status"] == "ok" for i in snap["items"]):
                from backend.services.error_log_service import log_source_failure
                log_source_failure(module="etf_volume", message="量能监控没有取到任何行情",
                                   category="network", detail=f"codes={len(codes)}")
            await set_cached_json(db, HISTORY_KEY, update_history(history, daily, snap))
            await set_cached_json(db, LATEST_KEY, snap)

        out = dict(snap)
        out["reused"] = reused
        out["pushed"] = None
        out["push_skipped"] = ""
        if push:
            if not any(i["status"] == "ok" for i in out["items"]):
                out["push_skipped"] = "没有取到行情，未推送"
            else:
                from backend.push.feishu import FeishuPush

                channel = await _resolve_channel(db, channel_id, allow_default_channel)
                if channel is None:
                    raise ValueError("没有可用的飞书渠道，请先在「推送渠道」里配置一个启用的飞书机器人")
                pusher = FeishuPush(webhook_url=channel.webhook_url or "", secret=channel.token)
                out["push_channel"] = channel.name
                out["pushed"] = bool(await pusher.send(content=out["card"], title=out["title"]))
                if not out["pushed"]:
                    out["push_skipped"] = "飞书推送失败（详见错误日志）"
        return out
    finally:
        _run_lock.release()


async def _xq_detail(code: str) -> dict:
    """雪球单只详情（带基金公司的全名 / 份额）；拿不到返回空 dict"""
    from backend.data_sources import xueqiu_source

    try:
        return await xueqiu_source.get_quote_detail(code) or {}
    except Exception:
        return {}      # xueqiu_source 已记 error_logs 并进入冷却


async def resolve_code(code: str) -> dict:
    """页面上添加标的时用：校验代码并取名称、推断分组

    腾讯 1 个请求确认代码存在；名称优先用雪球的（带基金公司的全称，如
    「沪深300ETF华泰柏瑞」），雪球拿不到就用腾讯的。合计最多 2 个请求。
    """
    code = str(code or "").strip()
    if len(code) != 6 or not code.isdigit():
        raise ValueError("代码必须是 6 位数字")
    row = (await _fetch_missing([code], _tencent_rows)).get(code)
    detail = await _xq_detail(code)
    if row is None and not detail:
        raise ValueError(f"行情源里查不到 {code}，请确认是场内 ETF / LOF 代码")
    name = detail.get("name") or (row or {}).get("name") or ""
    if row is None:
        return {"code": code, "name": name, "group": infer_group(name),
                "price": detail.get("price"), "pct": detail.get("pct"),
                "amount": detail.get("amount"), "is_etf": None, "source": "雪球"}
    return {
        "code": code,
        "name": name,
        "group": infer_group(name),
        "price": _f(row.get("price")),
        "pct": _f(row.get("pct")),
        "amount": _f(row.get("amount")),
        "is_etf": row.get("fund_type") == "etf",
        "source": "雪球" if detail.get("name") else "腾讯",
    }
