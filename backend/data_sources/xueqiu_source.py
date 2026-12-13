"""雪球行情客户端（降级源，2026-12-13）

只做两件事，不参与基金池分析的数据链：
1. ETF 快照链的末级降级 —— 东财、腾讯都不通时，按代码补实时行情；
2. 宽基 ETF 量能推送的日线成交额 —— NAS 上东财 K 线 100% 断连、腾讯 K 线
   被 WAF 挡，日线成交额目前只有雪球拿得到。

接口（2026-12-13 Mac 与 NAS 后端容器内各实测一轮）：
- 批量行情  stock.xueqiu.com/v5/stock/realtime/quotec.json?symbol=SH510300,SZ159915
            data 是 list；ETF 没有换手率、份额、量比
- 单只详情  stock.xueqiu.com/v5/stock/quote.json?symbol=SH510300&extend=detail
            data.quote；多代码逗号拼接会回 quote: null，所以只能单只调
- 日线      stock.xueqiu.com/v5/stock/chart/kline.json?symbol=…&period=day&type=before&count=-30
            data = {column: [...], item: [[...], ...]}，必须按 column 名取值

凭证是匿名 token：GET https://xueqiu.com/ 由首页下发 cookie（xq_a_token 等），
内存保存；接口回 error_code=400016 表示 token 失效，重新引导一次、重试一次。
要自带 token 时用环境变量 XUEQIU_A_TOKEN 覆盖（只读，不改 .env）。

防封：
- 请求串行（线程锁，一次只放一个在途），相邻两次之间隔 0.3~0.8s；
- 任一请求失败后冷却 600s，期间所有雪球调用直接抛 XueqiuError，不发请求；
- 每次失败记一条 error_logs（module=xueqiu.quote / xueqiu.kline）。
"""

from __future__ import annotations

import logging
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests

from backend.services.error_log_service import classify_source_error, log_source_failure
from backend.utils.concurrency import run_with_timeout

logger = logging.getLogger(__name__)

XQ_HOME = "https://xueqiu.com/"
XQ_QUOTE = "https://stock.xueqiu.com/v5/stock/quote.json"
XQ_QUOTEC = "https://stock.xueqiu.com/v5/stock/realtime/quotec.json"
XQ_KLINE = "https://stock.xueqiu.com/v5/stock/chart/kline.json"

_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_HEADERS = {
    "User-Agent": _UA,
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://xueqiu.com/",
}
_BJ = timezone(timedelta(hours=8))

HTTP_TIMEOUT = 15.0       # 单个请求超时（秒）
QUOTE_CHUNK = 30          # 批量行情单次请求最多带多少个代码
FAIL_COOLDOWN = 600.0     # 失败后的静默期（秒）
MIN_GAP = 0.3             # 相邻两次雪球请求的最小间隔（秒）
GAP_JITTER = 0.5          # 在此基础上再随机等待 0~0.5s
_TOKEN_INVALID = "400016"


class XueqiuError(RuntimeError):
    """雪球接口不可用（网络、风控、响应异常）—— 调用方按「拿不到数据」处理"""


class XueqiuTokenInvalid(XueqiuError):
    """token 失效（error_code=400016 或 401/403）：重新引导后可重试一次"""


# 进程内状态。锁用 threading 而不是 asyncio：请求本身跑在线程池里，
# 串行化放在线程侧对任何事件循环都成立。
_state_lock = threading.Lock()
_request_lock = threading.Lock()
_cookie: dict = {}
_fail_until = 0.0         # time.monotonic() 口径
_fail_note = ""
_next_allowed = 0.0       # 下一次允许发请求的时刻（monotonic）


def to_xq_symbol(code) -> str:
    """'510300' → 'SH510300'，'159915' → 'SZ159915'（已带前缀的原样返回）"""
    c = str(code).strip().upper()
    if not c or c[:2].isalpha():
        return c
    head = c[0]
    if head in "569":
        return f"SH{c}"
    if head in "0123":
        return f"SZ{c}"
    if head in "48":
        return f"BJ{c}"
    return c


def ms_to_bj(ms) -> str:
    """毫秒时间戳 → 北京时间 'YYYY-MM-DD HH:MM:SS'（容器无 tzdata，不能用本地时区）"""
    try:
        ts = float(ms) / 1000
    except (TypeError, ValueError):
        return ""
    return datetime.fromtimestamp(ts, _BJ).strftime("%Y-%m-%d %H:%M:%S")


def _f(v) -> Optional[float]:
    """数值字段：None / NaN / 非数字 → None"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def _code_of(symbol) -> str:
    sym = str(symbol or "")
    code = sym[2:] if sym[:2].isalpha() else sym
    return code if len(code) == 6 and code.isdigit() else ""


def parse_quotec(items) -> dict:
    """批量行情的 data（list）→ {代码: 行}。非 6 位数字代码的标的跳过。

    金额单位是元，成交量单位是份；ETF 的 turnover_rate 雪球给 null。
    """
    out = {}
    for q in items or []:
        if not isinstance(q, dict):
            continue
        code = _code_of(q.get("symbol"))
        if not code:
            continue
        when = ms_to_bj(q.get("timestamp"))
        out[code] = {
            "name": str(q.get("name") or ""),
            "price": _f(q.get("current")),
            "pct": _f(q.get("percent")),
            "amount": _f(q.get("amount")),
            "volume": _f(q.get("volume")),
            "turnover_rate": _f(q.get("turnover_rate")) or None,   # 0 / null 都算没有
            "time": when,
            "date": when[:10],
        }
    return out


def parse_quote_detail(quote) -> dict:
    """单只详情的 data.quote → 行（空 dict = 没拿到）。

    比批量多三项：total_shares（份）、volume_ratio（量比）、iopv（实时参考净值）。
    """
    if not isinstance(quote, dict):
        return {}
    code = _code_of(quote.get("symbol"))
    if not code:
        return {}
    row = parse_quotec([quote])[code]
    row["total_shares"] = _f(quote.get("total_shares"))
    row["volume_ratio"] = _f(quote.get("volume_ratio"))
    row["iopv"] = _f(quote.get("iopv"))
    return row


def parse_kline(data) -> list:
    """日线的 data（{column, item}）→ 升序的 bar 列表。

    必须按 column 名取值：雪球的列序是 timestamp, volume, open, high, low, close,
    chg, percent, turnoverrate, amount…，写死下标会把换手率当成成交额。
    ETF 的换手率雪球给 0（不可用），所以不取。
    """
    if not isinstance(data, dict):
        return []
    col = data.get("column") or []
    out = []
    for row in data.get("item") or []:
        if not isinstance(row, (list, tuple)) or len(row) < len(col):
            continue
        rec = dict(zip(col, row))
        ts = rec.get("timestamp")
        if not ts:
            continue
        when = ms_to_bj(ts)
        if not when:
            continue
        out.append({
            "ts": int(ts),
            "date": when[:10],
            "open": _f(rec.get("open")),
            "high": _f(rec.get("high")),
            "low": _f(rec.get("low")),
            "close": _f(rec.get("close")),
            "volume": _f(rec.get("volume")),      # 份
            "amount": _f(rec.get("amount")),      # 元
            "pct": _f(rec.get("percent")),
        })
    out.sort(key=lambda r: r["ts"])
    return out


# ── 请求 ──────────────────────────────────────────────────────────────

def _configured_token() -> str:
    """环境变量 XUEQIU_A_TOKEN：匿名 token 被风控时由使用者在部署侧自带"""
    try:
        from backend.config import settings
        return str(getattr(settings, "XUEQIU_A_TOKEN", "") or "").strip()
    except Exception:
        return ""


def _cookie_jar(resp) -> dict:
    jar = getattr(resp, "cookies", None)
    if isinstance(jar, dict):
        return dict(jar)
    return {c.name: c.value for c in (jar or [])}


def _bootstrap_cookie() -> dict:
    """访问首页拿匿名 cookie；配置了 XUEQIU_A_TOKEN 就用它覆盖 xq_a_token"""
    resp = requests.get(XQ_HOME, headers=_HEADERS, timeout=HTTP_TIMEOUT)
    fresh = _cookie_jar(resp)
    override = _configured_token()
    if override:
        fresh["xq_a_token"] = override
    if not fresh.get("xq_a_token"):
        raise XueqiuError(f"雪球首页未下发 xq_a_token（HTTP {getattr(resp, 'status_code', '?')}）")
    return fresh


def _ensure_cookie(force: bool) -> dict:
    """取可用 cookie；没有或 force 时重新引导"""
    with _state_lock:
        if not force and _cookie:
            return dict(_cookie)
        fresh = _bootstrap_cookie()
        _cookie.clear()
        _cookie.update(fresh)
        return dict(_cookie)


def _request_json(url: str, params: dict, force_refresh: bool) -> dict:
    """发一个请求并做统一校验（不带串行和间隔，由 _get_json 负责）"""
    resp = requests.get(url, params=params, cookies=_ensure_cookie(force_refresh),
                        headers=_HEADERS, timeout=HTTP_TIMEOUT)
    if resp.status_code in (401, 403):
        raise XueqiuTokenInvalid(f"HTTP {resp.status_code}")
    if resp.status_code != 200:
        raise XueqiuError(f"HTTP {resp.status_code}")
    text = (resp.text or "").strip()
    if not text:
        # 2026-12-13 NAS 实测：偶发 200 + 空正文，按「没数据」处理，不算故障
        return {}
    try:
        payload = resp.json()
    except ValueError:
        raise XueqiuError(f"非 JSON 响应: {text[:60]!r}") from None
    if not isinstance(payload, dict):
        raise XueqiuError("响应不是 JSON 对象")
    code = str(payload.get("error_code") or "0")
    if code == _TOKEN_INVALID:
        raise XueqiuTokenInvalid(f"error_code={code}")
    if code != "0":
        raise XueqiuError(f"error_code={code} {str(payload.get('error_description'))[:60]}")
    return payload


def _get_json(url: str, params: dict, force_refresh: bool = False) -> dict:
    """线程池里执行：雪球请求串行 + 相邻间隔（首页引导也算一次雪球请求）"""
    global _next_allowed
    with _request_lock:
        wait = _next_allowed - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            return _request_json(url, params, force_refresh)
        finally:
            _next_allowed = time.monotonic() + MIN_GAP + random.uniform(0, GAP_JITTER)


def _mark_fail(label: str, exc: Exception) -> None:
    """进入冷却并记一条 error_logs（消息固定，可变部分放 detail —— 埋点按消息去重）"""
    global _fail_until, _fail_note
    _fail_until = time.monotonic() + FAIL_COOLDOWN
    _fail_note = f"{type(exc).__name__}: {str(exc)[:80]}"
    text = f"{type(exc).__name__}: {exc}"
    logger.warning("雪球 %s 失败，冷却 %.0fs: %s", label, FAIL_COOLDOWN, text[:160])
    log_source_failure(module=f"xueqiu.{label}", message=f"雪球 {label} 接口失败",
                       category=classify_source_error(text), detail=text[:200])


async def _get(label: str, url: str, params: dict) -> dict:
    if time.monotonic() < _fail_until:
        raise XueqiuError(f"雪球接口冷却中（{_fail_note}）")
    try:
        try:
            return await run_with_timeout(_get_json, url, params, timeout=HTTP_TIMEOUT + 5)
        except XueqiuTokenInvalid:
            # token 失效：重新引导一次，再重试一次
            return await run_with_timeout(_get_json, url, params, True, timeout=HTTP_TIMEOUT + 5)
    except Exception as e:
        _mark_fail(label, e)
        if type(e) is XueqiuError:
            raise
        # 对外只暴露基类：调用方只认 XueqiuError，不用区分 token / 网络 / 超时
        raise XueqiuError(f"{type(e).__name__}: {str(e)[:120]}") from e


# ── 对外 ──────────────────────────────────────────────────────────────

def available() -> bool:
    """冷却期外即为可用（纯内存判断，不发请求）"""
    return time.monotonic() >= _fail_until


def cooldown() -> tuple:
    """(剩余冷却秒数, 原因)；不在冷却中返回 (0.0, '')。给健康面板用。"""
    left = max(0.0, _fail_until - time.monotonic())
    return left, (_fail_note if left > 0 else "")


async def get_quotes(codes) -> dict:
    """批量实时行情 → {代码: 行}；拿不到的代码不出现在结果里（不抛错）"""
    uniq = [c for c in dict.fromkeys(str(c).strip() for c in codes) if c]
    out: dict = {}
    for i in range(0, len(uniq), QUOTE_CHUNK):
        chunk = uniq[i:i + QUOTE_CHUNK]
        payload = await _get("quote", XQ_QUOTEC,
                             {"symbol": ",".join(to_xq_symbol(c) for c in chunk)})
        items = payload.get("data") or []
        out.update(parse_quotec([items] if isinstance(items, dict) else items))
    return out


async def get_quote_detail(code) -> dict:
    """单只详情（名称 / 份额 / 量比 / 实时净值）；空 dict = 没拿到"""
    payload = await _get("quote", XQ_QUOTE,
                         {"symbol": to_xq_symbol(code), "extend": "detail"})
    data = payload.get("data")
    quote = data.get("quote") if isinstance(data, dict) else None
    return parse_quote_detail(quote)


async def get_kline(code, count: int = 30, period: str = "day") -> list:
    """K 线（默认日线），升序，最多 count 根；空列表 = 没拿到"""
    payload = await _get("kline", XQ_KLINE, {
        "symbol": to_xq_symbol(code),
        "begin": int(time.time() * 1000),
        "period": period,
        "type": "before",
        "count": -abs(int(count)),
        "indicator": "kline",
    })
    data = payload.get("data")
    return parse_kline(data if isinstance(data, dict) else {})


def reset_state() -> None:
    """清空进程内状态（测试用）"""
    global _fail_until, _fail_note, _next_allowed
    with _request_lock, _state_lock:       # 与 _get_json 同序，避免和进行中的请求互等
        _cookie.clear()
        _fail_until = 0.0
        _fail_note = ""
        _next_allowed = 0.0
