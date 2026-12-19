"""同花顺金融数据接口客户端（2026-12-19）

对应 `docs/HITHINK_BORROW_PLAN.md` 的 M3：一段薄的 HTTP 调用代码，不做业务计算。
接口形状照 `xueqiu_source.py`：`available` / `cooldown` / `reset_state` 的语义一致，
调用方按「拿不到数据」处理。

契约要点（以同花顺官方文档为准）：
- 成功当且仅当 **HTTP 200 且响应体 `code == 0`**。缺 Key 时线上返回 HTTP 200 +
  `code=2003`（文档写 2001），所以 HTTP 状态不能单独当成功判据。
- 业务错误码按类别处理，核心原则是「调用方能修的错不重试」：
  1001–1004 我方参数 bug；2001/2003/2004 鉴权；3001/3004 标的缺失；
  3002 数据未就绪；4001 限流（秒级 / 日限额）。
- 全市场数据导出的预签名地址是一把短期钥匙：只在内存变量里传递，
  不写日志、不进接口返回、不存夹具；下载时不带 API Key（发往另一台主机）。

防限流：
- 请求串行（asyncio.Lock，按需创建以避开 Python 3.9 的 loop 绑定），
  相邻间隔至少 `MIN_GAP` + 0–150ms 抖动；触发秒级限流后间隔翻倍，封顶 2s。
- 任何 4xx 业务错误码都不重试；5xxx / 网络错误 / 非 JSON 退避重试 2 次后冷却 600s。
- 进程内日计数，超过 `MAX_DAILY_REQUESTS` 自己停。
- 日限额熔断到次日 00:05（北京时间），写入 `system_config.hithink_daily_quota_until`，
  容器重启不清零。

Key 的存放沿用 `ai_api_key` 模式：系统设置页填写 → `system_config.hithink_api_key`；
`Settings.HITHINK_FINANCE_API_KEY` 只作为只读的环境变量覆盖（配置为空时才用）。
日志与异常文本里只出现 `code` 与 `request_id`，不出现 Key。
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx

from backend.utils.timezone import now_beijing

logger = logging.getLogger(__name__)

# Key 只发往这一个域名，所以 Base URL 不做成配置项（配置项会被误改成别的主机，
# 把 Key 带到第三方）。
BASE = "https://fuyao.aicubes.cn"

MIN_GAP = 0.25            # 相邻请求最小间隔（秒），约 4 次/秒以内
GAP_JITTER = 0.15         # 在此基础上再随机等待 0~0.15s
MAX_GAP = 2.0             # 触发秒级限流后间隔翻倍的封顶
HTTP_TIMEOUT = 15.0
RETRY_5XX = 2             # 5xxx / 网络错误最多重试 2 次
FAIL_COOLDOWN = 600.0     # 重试用尽后的静默期
AUTH_COOLDOWN = 3600.0    # 鉴权类错误的冷却
RATE_COOLDOWN = 30.0      # 秒级限流的冷却
MAX_DAILY_REQUESTS = 200  # 自设日上限，远低于任何可能的配额

CFG_KEY = "hithink_api_key"
DAILY_QUOTA_KEY = "hithink_daily_quota_until"

_BJ = timezone(timedelta(hours=8))

DUMP_KINDS = {
    "daily-k": "/api/dump/market-dumps/daily-k/download-url",
    "daily-k-10d": "/api/dump/market-dumps/daily-k-10d/download-url",
    "adjustment-factors": "/api/dump/market-dumps/adjustment-factors/download-url",
}
BOARD_TYPES = ("all", "org", "hot_money")


# ── 异常 ──────────────────────────────────────────────────────────────

class HithinkError(RuntimeError):
    """同花顺接口不可用（网络、限流、响应异常）—— 调用方按「拿不到数据」处理"""


class HithinkBadRequest(HithinkError):
    """1001–1004：缺参 / 格式 / 范围 / 冲突。是我方 bug，不重试、不冷却。"""


class HithinkAuthError(HithinkError):
    """2001/2003/2004：未认证、Key 无效、能力未授权。冷却 1 小时。"""


class HithinkTargetMissing(HithinkError):
    """3001/3004：标的不存在或类型不支持。按该标的缺失处理。"""


class HithinkNotReady(HithinkError):
    """3002/4040：数据未就绪。不补零、不造数。"""


class HithinkRateLimited(HithinkError):
    """4001 rate_limited：秒级限流。"""


class HithinkDailyQuota(HithinkError):
    """4001 daily_limited：日限额，熔断到次日。"""


class HithinkUnavailable(HithinkError):
    """5xxx / 网络 / 非 JSON / 重定向：不可用。"""


# ── 进程内状态 ────────────────────────────────────────────────────────

def _get_lock() -> asyncio.Lock:
    """按需创建请求锁。

    Python 3.9 的 asyncio.Lock() 在构造时会取当前事件循环；模块导入期创建会
    绑定到错误/不存在的 loop（与 backend/utils/concurrency 里 Semaphore 的
    处理一致）。这里在首次 await 前创建，reset_state 时置空。
    """
    global _request_lock
    if _request_lock is None:
        _request_lock = asyncio.Lock()
    return _request_lock


_request_lock: Optional[asyncio.Lock] = None
_next_allowed = 0.0          # monotonic
_min_gap = MIN_GAP
_fail_until = 0.0            # epoch（便于与持久化状态对齐）
_fail_note = ""
_auth_until = 0.0            # epoch
_auth_note = ""
_daily_until = 0.0           # epoch
_daily_note = ""
_daily_loaded = False
_request_count = 0
_count_day = ""
_last_code: Optional[int] = None
_last_request_id = ""


def _reset_clock() -> None:
    global _next_allowed, _min_gap
    _next_allowed = 0.0
    _min_gap = MIN_GAP


def reset_state() -> None:
    """清空进程内状态（测试用；鉴权冷却按需保留给「保存 Key」的入口清理）"""
    global _request_lock, _fail_until, _fail_note, _auth_until, _auth_note
    global _daily_until, _daily_note, _daily_loaded, _request_count, _count_day
    global _last_code, _last_request_id
    _request_lock = None
    _fail_until = 0.0
    _fail_note = ""
    _auth_until = 0.0
    _auth_note = ""
    _daily_until = 0.0
    _daily_note = ""
    _daily_loaded = False
    _request_count = 0
    _count_day = ""
    _last_code = None
    _last_request_id = ""
    _reset_clock()


def clear_auth_cooldown() -> None:
    """保存新 Key 时调用：改对 Key 之后不应该还卡在 1 小时冷却里"""
    global _auth_until, _auth_note
    _auth_until = 0.0
    _auth_note = ""


def _db_path() -> Path:
    from backend.config import settings

    return Path(settings.DATABASE_DIR) / settings.DATABASE_NAME


def _load_daily_quota() -> None:
    """从 system_config 读取日限额熔断（容器重启不清零）。

    读失败（库不存在 / 表未建 / 并发锁）一律忽略：熔断只是「别再多打」，
    读不到最坏是多打一次，不影响正确性。
    """
    global _daily_until, _daily_note, _daily_loaded
    _daily_loaded = True
    try:
        con = sqlite3.connect(str(_db_path()), timeout=2)
        try:
            row = con.execute(
                "select config_value from system_config where config_key=?",
                (DAILY_QUOTA_KEY,),
            ).fetchone()
        finally:
            con.close()
        if row and row[0]:
            until = datetime.fromisoformat(str(row[0])[:19])
            epoch = until.replace(tzinfo=_BJ).timestamp()
            if epoch > time.time():
                _daily_until = epoch
                _daily_note = f"同花顺日限额熔断至 {until.strftime('%m-%d %H:%M')}"
    except Exception:  # noqa: BLE001 - 状态恢复失败不影响主流程
        pass


def _save_daily_quota(until_epoch: float) -> None:
    global _daily_until, _daily_note
    _daily_until = until_epoch
    when = datetime.fromtimestamp(until_epoch, _BJ)
    _daily_note = f"同花顺日限额熔断至 {when.strftime('%m-%d %H:%M')}"
    try:
        con = sqlite3.connect(str(_db_path()), timeout=2)
        try:
            con.execute(
                "insert into system_config(config_key, config_value, description, updated_at) "
                "values(?,?,?,?) on conflict(config_key) do update set "
                "config_value=excluded.config_value, updated_at=excluded.updated_at",
                (DAILY_QUOTA_KEY, when.strftime("%Y-%m-%d %H:%M:%S"),
                 "hithink daily quota circuit breaker", now_beijing().strftime("%Y-%m-%d %H:%M:%S")),
            )
            con.commit()
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - 持久化失败时仅进程内熔断
        pass


def _next_daily_reset(now_epoch: float) -> float:
    """下一次北京时间 00:05 的 epoch 秒（纯算术，不依赖 tzdata）"""
    bj = datetime.fromtimestamp(now_epoch, _BJ)
    target = datetime(bj.year, bj.month, bj.day, 0, 5, tzinfo=_BJ)
    if target.timestamp() <= now_epoch:
        target = datetime(bj.year, bj.month, bj.day, 0, 5, tzinfo=_BJ) + timedelta(days=1)
    return target.timestamp()


# ── Key ───────────────────────────────────────────────────────────────

def env_key() -> str:
    """只读环境变量覆盖（配置为空时才用；不改 .env）"""
    try:
        from backend.config import settings

        return str(getattr(settings, "HITHINK_FINANCE_API_KEY", "") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


async def get_key(db) -> str:
    """配置值优先，环境变量兜底；都没有返回空串"""
    if db is not None:
        try:
            from sqlalchemy import select

            from backend.models.system_config import SystemConfig

            row = (await db.execute(
                select(SystemConfig).where(SystemConfig.config_key == CFG_KEY)
            )).scalars().first()
            value = (row.config_value or "").strip() if row else ""
            if value:
                return value
        except Exception as e:  # noqa: BLE001 - 读配置失败时退回环境变量
            logger.debug("读取同花顺 Key 失败: %s", type(e).__name__)
    return env_key()


# 写入 Key 只走 `PUT /api/system`（与其它配置同一个事务、同一次 commit），
# 这里不再提供第二套写库实现 —— 两处各写一遍容易在「空串 = 清除」上走岔。


# ── 状态 ──────────────────────────────────────────────────────────────

def status(key: str) -> tuple[bool, str]:
    """(现在能不能用, 不能用的原因)。纯内存判断，不发请求。"""
    global _daily_loaded, _count_day, _request_count
    if not key:
        return False, "未配置同花顺 API Key"
    if not _daily_loaded:
        _load_daily_quota()
    now = time.time()
    if _daily_until > now:
        return False, _daily_note or "同花顺日限额熔断中"
    if _auth_until > now:
        left = int(_auth_until - now)
        return False, f"{_auth_note or '鉴权失败'}（剩余 {left // 60} 分钟）"
    if _fail_until > now:
        left = int(_fail_until - now)
        return False, f"{_fail_note or '接口不可用'}（剩余 {left} 秒）"
    today = now_beijing().strftime("%Y-%m-%d")
    if _count_day != today:
        _count_day = today
        _request_count = 0
    if _request_count >= MAX_DAILY_REQUESTS:
        return False, f"今日请求已达自设上限 {MAX_DAILY_REQUESTS} 个"
    return True, ""


def cooldown() -> tuple[float, str]:
    """(剩余冷却秒数, 原因)；不在冷却中返回 (0.0, '')。给健康面板用。"""
    if not _daily_loaded:
        _load_daily_quota()
    now = time.time()
    for until, note in ((_daily_until, _daily_note), (_auth_until, _auth_note),
                        (_fail_until, _fail_note)):
        if until > now:
            return until - now, note
    return 0.0, ""


def last_error() -> dict:
    """最近一次失败的 code / request_id（不含 Key），给页面显示原因"""
    return {"code": _last_code, "request_id": _last_request_id}


def _mark_fail(note: str, cooldown_seconds: float, module: str) -> None:
    global _fail_until, _fail_note
    _fail_until = time.time() + cooldown_seconds
    _fail_note = note
    logger.warning("同花顺 %s 失败，冷却 %.0fs：%s", module, cooldown_seconds, note[:160])


# ── 请求 ──────────────────────────────────────────────────────────────

def _envelope_code(body: Any) -> Optional[int]:
    """信封 code。2026-12-19 实测是数字；按 int 归一只是防御（网关换版本可能变字符串）"""
    if not isinstance(body, dict):
        return None
    try:
        return int(body.get("code"))
    except (TypeError, ValueError):
        return None


def _classify_message(message: str) -> str:
    """4001 的 message 分类：daily / rate / other（容忍本地化后缀）"""
    text = str(message or "")
    if "daily_limited" in text or text.split(";", 1)[0].strip().startswith("User quota exceeded"):
        return "daily"
    if "rate_limited" in text:
        return "rate"
    return "other"


async def _pause(seconds: float) -> None:
    """等待（单独抽出来，测试里可以打桩掉，不必真的等重试退避）"""
    if seconds > 0:
        await asyncio.sleep(seconds)


async def _request_json(path: str, params: dict, key: str) -> tuple[int, Any, float]:
    """发一个请求（不含串行与重试）。测试通过 monkeypatch 本函数打桩。"""
    headers = {"Accept": "application/json", "User-Agent": "aifa-hithink/1.0",
               "X-api-key": key}
    started = time.monotonic()
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=False) as client:
        resp = await client.get(f"{BASE}{path}", params=params, headers=headers)
        raw = resp.content
        status_code = resp.status_code
    latency_ms = (time.monotonic() - started) * 1000
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        body = None
    return status_code, body, latency_ms


def _raise_for_envelope(status_code: int, body: Any, path: str) -> dict:
    """成功返回 body；其余按类别抛异常并更新冷却状态"""
    global _last_code, _last_request_id, _min_gap, _auth_until, _auth_note
    global _fail_until, _fail_note
    code = _envelope_code(body)
    _last_code = code
    rid = str((body or {}).get("request_id") or "") if isinstance(body, dict) else ""
    _last_request_id = rid
    message = str((body or {}).get("message") or "") if isinstance(body, dict) else ""

    if 300 <= status_code < 400:
        raise HithinkUnavailable(f"HTTP {status_code} 重定向（不跟随）：{path}")
    if status_code >= 500:
        raise HithinkUnavailable(f"HTTP {status_code}（code={code}）")
    if body is None:
        raise HithinkUnavailable(f"非 JSON 响应（HTTP {status_code}）")
    if status_code == 200 and code == 0:
        return body

    if code in (1001, 1002, 1003, 1004):
        raise HithinkBadRequest(f"参数错误 code={code} {message[:80]} request_id={rid}")
    if code in (2001, 2003, 2004):
        _auth_until = time.time() + AUTH_COOLDOWN
        _auth_note = {2001: "同花顺鉴权失败", 2003: "同花顺 Key 无效或已撤销",
                      2004: "同花顺接口未授权"}[code]
        raise HithinkAuthError(f"{_auth_note}（code={code} request_id={rid}）")
    if code in (3001, 3004):
        raise HithinkTargetMissing(f"标的缺失 code={code} {message[:80]} request_id={rid}")
    if code in (3002, 4040):
        raise HithinkNotReady(f"数据未就绪 code={code} {message[:80]} request_id={rid}")
    if code == 4001:
        kind = _classify_message(message)
        if kind == "daily":
            _save_daily_quota(_next_daily_reset(time.time()))
            raise HithinkDailyQuota(f"日限额 code=4001 request_id={rid}")
        if kind == "rate":
            wait = RATE_COOLDOWN * random.uniform(0.8, 1.2)
            _fail_until = time.time() + wait
            _fail_note = "同花顺秒级限流"
            _min_gap = min(MAX_GAP, max(MIN_GAP, _min_gap * 2))
            raise HithinkRateLimited(f"秒级限流 code=4001 request_id={rid}")
        raise HithinkUnavailable(f"限流 code=4001 {message[:80]} request_id={rid}")
    raise HithinkUnavailable(f"业务错误 code={code} {message[:80]} request_id={rid}")


async def _call(path: str, params: dict, key: str, *, module: str,
                allow_retry: bool = True) -> dict:
    """串行 + 间隔 + 重试 + 分类。成功返回响应体，失败抛 Hithink* 异常。"""
    global _next_allowed, _request_count, _count_day
    ok, why = status(key)
    if not ok:
        # 冷却中不再出网；按具体原因给异常类型，调用方可以区分「今天没额度」
        if _daily_until > time.time():
            raise HithinkDailyQuota(why)
        if _auth_until > time.time():
            raise HithinkAuthError(why)
        raise HithinkUnavailable(why)

    lock = _get_lock()
    async with lock:
        # 等锁期间状态可能变了（另一条请求刚被限流）：进锁后再判一次
        ok, why = status(key)
        if not ok:
            if _daily_until > time.time():
                raise HithinkDailyQuota(why)
            if _auth_until > time.time():
                raise HithinkAuthError(why)
            raise HithinkUnavailable(why)
        wait = _next_allowed - time.monotonic()
        if wait > 0:
            await _pause(wait)
        attempts = RETRY_5XX + 1 if allow_retry else 1
        last_exc: Optional[Exception] = None
        for attempt in range(attempts):
            if attempt:
                await _pause(attempt + random.uniform(0, 0.3))
            today = now_beijing().strftime("%Y-%m-%d")
            if _count_day != today:
                _count_day = today
                _request_count = 0
            if _request_count >= MAX_DAILY_REQUESTS:
                raise HithinkUnavailable(f"今日请求已达自设上限 {MAX_DAILY_REQUESTS} 个")
            _request_count += 1
            try:
                status_code, body, _latency = await _request_json(path, params, key)
                return _raise_for_envelope(status_code, body, path)
            except HithinkUnavailable as e:
                last_exc = e
                if "重定向" in str(e):
                    break        # 重定向重试没有意义，省一次配额
                continue
            except HithinkError:
                raise
            except Exception as e:  # 网络 / 超时 / DNS
                last_exc = e
                continue
            finally:
                _next_allowed = (time.monotonic() + _min_gap
                                 + random.uniform(0, GAP_JITTER))
        note = f"{type(last_exc).__name__}: {str(last_exc)[:100]}"
        _mark_fail(note, FAIL_COOLDOWN, module)
        from backend.services.error_log_service import classify_source_error, log_source_failure

        log_source_failure(module=f"hithink.{module}", message=f"同花顺 {module} 接口失败",
                           category=classify_source_error(note), detail=note[:200])
        raise HithinkUnavailable(note) from last_exc


async def _data_or_none(coro, module: str) -> Optional[Any]:
    """公共 getter 的统一出口：参数错误（我方 bug）上抛，其余按缺失返回 None"""
    try:
        return await coro
    except HithinkBadRequest:
        raise
    except HithinkError as e:
        logger.info("同花顺 %s 未取到：%s", module, str(e)[:120])
        return None


# ── 解析工具 ──────────────────────────────────────────────────────────

def ms_to_date(ms) -> Optional[str]:
    """毫秒时间戳 → 北京时间 YYYY-MM-DD（纯算术，镜像无 tzdata）"""
    try:
        return datetime.fromtimestamp(float(ms) / 1000 + 8 * 3600,
                                      timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return None


def ms_to_datetime(ms) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(float(ms) / 1000 + 8 * 3600, timezone.utc)\
            .replace(tzinfo=None)
    except (TypeError, ValueError, OSError):
        return None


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


def to_thscode(code: str) -> Optional[str]:
    """'510300'→'510300.SH'，'159915'→'159915.SZ'；别的前缀返回 None，不猜"""
    c = str(code or "").strip()
    if len(c) != 6 or not c.isdigit():
        return None
    if c[0] == "5":
        return f"{c}.SH"
    if c[0] == "1":
        return f"{c}.SZ"
    return None


def safe_presigned_url(url) -> Optional[str]:
    """预签名地址校验：必须是 https，且不含用户名密码和片段。

    返回 None 表示拒绝使用；地址本身不写日志。
    """
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.netloc:
        return None
    if parts.username or parts.password:
        return None
    if parts.fragment:
        return None
    return url


# ── 对外接口 ──────────────────────────────────────────────────────────

async def get_dragon_tiger(key: str, board_type: str = "all",
                           day: Optional[date] = None) -> Optional[dict]:
    """龙虎榜榜单（all / org / hot_money），一次返回全量，不分页。

    省略 date 时上游取上一个交易日；要当天必须显式传日期。
    非交易日会返回 1002（HithinkBadRequest），由调用方保证只传交易日。
    """
    if board_type not in BOARD_TYPES:
        raise ValueError(f"board_type 必须是 {BOARD_TYPES} 之一")
    params: dict = {"board_type": board_type}
    if day is not None:
        params["date"] = day.strftime("%Y-%m-%d")
    body = await _data_or_none(
        _call("/api/a-share/special-data/dragon-tiger-list", params, key,
              module="dragon_tiger"), "dragon_tiger")
    if body is None:
        return None
    data = body.get("data")
    return data if isinstance(data, dict) else None


async def get_stock_institution(key: str, thscode: str,
                                day: Optional[date] = None) -> Optional[dict]:
    """个股机构交易详情（下钻）；同一股票的一日/三日区间分别返回"""
    params: dict = {"thscode": str(thscode or "").strip()}
    if day is not None:
        params["date"] = day.strftime("%Y-%m-%d")
    body = await _data_or_none(
        _call("/api/a-share/special-data/dragon-tiger-stock-institution", params, key,
              module="dragon_tiger_stock"), "dragon_tiger_stock")
    if body is None:
        return None
    data = body.get("data")
    return data if isinstance(data, dict) else None


async def sign_dump(key: str, kind: str) -> Optional[str]:
    """全市场数据导出的预签名地址。

    地址是一把短期钥匙：只放在内存里，不打印、不写文件、不进接口返回。
    """
    path = DUMP_KINDS.get(kind)
    if not path:
        raise ValueError(f"未知的导出类型: {kind}")
    body = await _data_or_none(_call(path, {}, key, module=f"dump.{kind}"), f"dump.{kind}")
    if body is None:
        return None
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    return safe_presigned_url(data.get("presigned_url"))


async def get_ticker_list(key: str, asset_type: str = "a-share") -> Optional[list]:
    """代码表；单页最多 10000 条，按 offset 循环取尽（上限 3 页防失控）"""
    out: list = []
    offset = 0
    for _ in range(3):
        body = await _data_or_none(
            _call("/api/meta/tickers/list",
                  {"asset_type": asset_type, "limit": 10000, "offset": offset}, key,
                  module="tickers"), "tickers")
        if body is None:
            return out or None
        items = (body.get("data") or {}).get("item") or []
        out.extend(items)
        if len(items) < 10000:
            break
        offset += 10000
    return out


async def get_trading_days(key: str) -> Optional[list]:
    """近一年 A 股交易日（date 对象，升序）"""
    body = await _data_or_none(
        _call("/api/a-share/calendar/trading-days", {}, key, module="calendar"), "calendar")
    if body is None:
        return None
    out = []
    for it in (body.get("data") or {}).get("item") or []:
        raw = str(it.get("date") or "")
        try:
            out.append(datetime.strptime(raw, "%Y%m%d").date())
        except ValueError:
            continue
    return out


async def get_index_daily(key: str, codes: list, start_ms: int,
                          end_ms: int) -> dict:
    """指数日线（一次最多 10 个指数，近 5 年）→ {thscode: [bar]}"""
    out: dict = {}
    uniq = list(dict.fromkeys(str(c).strip() for c in codes if str(c).strip()))
    for i in range(0, len(uniq), 10):
        chunk = uniq[i:i + 10]
        body = await _data_or_none(
            _call("/api/a-share-index/prices/historical-batch",
                  {"thscodes": ",".join(chunk), "interval": "1d",
                   "start": int(start_ms), "end": int(end_ms)}, key,
                  module="index_daily"), "index_daily")
        if body is None:
            continue
        out.update(parse_batch_bars(body.get("data")))
    return out


async def get_etf_snapshot(key: str, codes: list) -> Optional[dict]:
    """ETF 快照（一次最多 100 只）→ {"timestamp": ms|None, "rows": {code: 行}}"""
    thscodes = [c for c in (to_thscode(x) for x in codes) if c]
    if not thscodes:
        return None
    body = await _data_or_none(
        _call("/api/fund/market/snapshot", {"thscode": ",".join(thscodes)}, key,
              module="etf_snapshot"), "etf_snapshot")
    if body is None:
        return None
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    ts = data.get("timestamp")
    return {"timestamp": ts, "rows": parse_etf_snapshot(data.get("item"), ts)}


async def get_etf_daily(key: str, codes: list, start_ms: int, end_ms: int) -> dict:
    """ETF 批量日线（10 只一批）→ {code: [(日期, 成交额元)] 升序}"""
    out: dict = {}
    thscodes = [c for c in (to_thscode(x) for x in codes) if c]
    for i in range(0, len(thscodes), 10):
        body = await _data_or_none(
            _call("/api/fund/market/historical-batch",
                  {"thscodes": ",".join(thscodes[i:i + 10]), "interval": "1d",
                   "start": int(start_ms), "end": int(end_ms)}, key,
                  module="etf_daily"), "etf_daily")
        if body is None:
            continue
        for code, bars in parse_batch_bars(body.get("data")).items():
            ticker = code.partition(".")[0]
            out[ticker] = [(b["date"], b["amount"]) for b in bars
                           if b.get("amount") is not None]
    return out


def parse_batch_bars(data) -> dict:
    """批量 K 线的 data → {thscode: [bar]}；合法空组（item 为空）不产出键"""
    if not isinstance(data, dict):
        return {}
    out: dict = {}
    for group in data.get("item") or []:
        if not isinstance(group, dict):
            continue
        code = str(group.get("thscode") or "")
        bars = []
        for row in group.get("item") or []:
            if not isinstance(row, dict):
                continue
            d = ms_to_date(row.get("date_ms"))
            if not d:
                continue
            bars.append({
                "date": d,
                "open": _f(row.get("open_price")),
                "high": _f(row.get("high_price")),
                "low": _f(row.get("low_price")),
                "close": _f(row.get("close_price")),
                "volume": _f(row.get("volume")),
                "amount": _f(row.get("turnover")),
            })
        bars.sort(key=lambda b: b["date"])
        if bars:
            out[code] = bars
    return out


def parse_etf_snapshot(items, ts=None) -> dict:
    """ETF 快照的 item → {代码: {name, price, pct, amount, when, date}}

    `data.timestamp` 是本次快照最新的上游有效时间（item 内不带时间）；
    行上的 when/date 取它，让量能服务能识别「非交易时段拿到的是上一交易日
    全天快照」（`live = quote_date == sampled_date` 自然为假，系数取 1.0）。
    """
    out: dict = {}
    for it in items or []:
        if not isinstance(it, dict):
            continue
        ticker = str(it.get("ticker") or "").partition(".")[0]
        if len(ticker) != 6 or not ticker.isdigit():
            continue
        row_ts = it.get("timestamp") if it.get("timestamp") is not None else ts
        when = ms_to_datetime(row_ts) if row_ts else None
        # 日期取上游快照时间（非交易时段即上一交易日），量能服务据此判 live
        out[ticker] = {
            "name": "",
            "price": _f(it.get("last_price")),
            "pct": _f(it.get("price_change_ratio_pct")),
            "amount": _f(it.get("turnover")),
            "when": when,
            "date": when.date().isoformat() if when else "",
            "open": _f(it.get("open_price")),
            "high": _f(it.get("high_price")),
            "low": _f(it.get("low_price")),
            "prev_close": _f(it.get("prev_price")),
            "volume": _f(it.get("volume")),
        }
    return out


async def test_connection(key: str) -> dict:
    """「测试连接」用：只发 1 个请求，不触发 1 小时鉴权冷却。

    返回 {ok, code, latency_ms, request_id, message}；Key 不出现在任何字段里。
    """
    if not key:
        return {"ok": False, "code": None, "latency_ms": None,
                "request_id": "", "message": "未配置 Key"}
    try:
        started = time.monotonic()
        status_code, body, _ = await _request_json(
            "/api/meta/tickers/search", {"q": "510300", "asset_type": "fund-etf",
                                         "limit": 1}, key)
        latency = round((time.monotonic() - started) * 1000, 1)
        code = _envelope_code(body)
        ok = status_code == 200 and code == 0
        message = "" if ok else str((body or {}).get("message") or f"HTTP {status_code}")
        return {"ok": ok, "code": code, "latency_ms": latency,
                "request_id": str((body or {}).get("request_id") or ""),
                "message": message[:120]}
    except Exception as e:  # noqa: BLE001 - 测试连接失败只回报，不设冷却
        return {"ok": False, "code": None, "latency_ms": None, "request_id": "",
                "message": f"{type(e).__name__}: {str(e)[:100]}"}
