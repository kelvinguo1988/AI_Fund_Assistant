"""数据源运行时健康快照 — 只读聚合进程内的冷却 / 降级 / 缓存新鲜度（2026-09-29 审查 P3）

与 `/api/system/connectivity` 的分工：那个端点回答"现在能不能连上"（会真的发
探测请求）；本模块回答"刚刚被谁限了、还要冷却多久、手上的数据有多旧"，全部从
既有状态变量读取，**零网络请求**。排查"仪表盘一片空"时应先看这里，避免用探测
接口把已经在冷却的源再打一遍（那正是二次封禁的成因）。

实现取舍：这些冷却/缓存状态本来就散在各自模块的类属性里（进程单例语义），此处
直接读取而不逐处加 public getter —— 集中一处便于排查，代价是新增冷却状态时必须
记得在 `_collect_*` 里登记，否则界面上会漏项。
"""

from __future__ import annotations

import time
from typing import Any, Optional

from backend.utils.timezone import now_beijing


def _cooldown(name: str, until_ts: float, now: float, note: str = "") -> Optional[dict[str, Any]]:
    """仍处于冷却期才输出一条；已过期返回 None"""
    remaining = until_ts - now
    if remaining <= 0:
        return None
    return {"name": name, "remaining_seconds": round(remaining, 1), "note": note}


def _cache(name: str, ts: float, ttl: float, size: int, now: float) -> dict[str, Any]:
    age = round(now - ts, 1) if ts else None
    return {
        "name": name,
        "age_seconds": age,
        "ttl_seconds": round(ttl, 1),
        "entries": size,
        "stale": bool(ts is None or (now - ts) > ttl),
    }


def _collect_cooldowns(now: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    from backend.data_sources.akshare_adapter import AKShareAdapter
    from backend.services import fund_manager_service
    from backend.services.fund_realtime_service import FundRealtimeService
    from backend.services.index_valuation_service import (
        IndexValuationService, OtcTradeStatusService,
    )
    from backend.services.market_service import MarketService

    # 实时行情数据源熔断（腾讯 / 东财 / fundgz 等，单源失败即整源冷却）
    for src, until in FundRealtimeService._source_fail_until.items():
        item = _cooldown(f"realtime.{src}", until, now, "数据源熔断（防封禁）")
        if item:
            out.append(item)

    gz = _cooldown(
        "realtime.fundgz", FundRealtimeService._fundgz_fail_until, now,
        "盘中估值接口反爬冷却",
    )
    if gz:
        out.append(gz)

    # 市场概况四级降级链耗尽
    for key, until in MarketService._fail_cache.items():
        item = _cooldown(f"market.{key}", until, now, "降级链全部失败")
        if item:
            out.append(item)

    # 指数估值 / 场外申购状态整批失败后的短冷却（防重试风暴）
    for label, until in (
        ("index_valuation.leiguru", IndexValuationService._fail_until),
        ("otc_trade_status.eastmoney", OtcTradeStatusService._fail_until),
    ):
        item = _cooldown(label, until, now, "整批取数失败，静默窗口内不重试")
        if item:
            out.append(item)

    # AKShare 全量类接口失败冷却（这些一旦失效每次分析都会重拉，冷却即防风暴）
    for label, ts, cooldown in (
        ("akshare.fund_open_fund_rank_em", AKShareAdapter._fund_name_fail_ts, AKShareAdapter._NAME_FETCH_COOLDOWN),
        ("akshare.bond_yield", AKShareAdapter._bond_yield_fail_ts, AKShareAdapter._BOND_YIELD_FAIL_COOLDOWN),
        ("akshare.probe", AKShareAdapter._probe_fail_ts, AKShareAdapter._PROBE_COOLDOWN),
    ):
        item = _cooldown(label, ts + cooldown, now, "失败后静默，避免重试风暴")
        if item:
            out.append(item)

    # 雪球降级源（ETF 快照末级 / 宽基 ETF 量能的日线）：失败后静默 600s。
    # 它按 time.monotonic() 计时，套不了上面的 _cooldown（time.time 口径）
    from backend.data_sources import xueqiu_source
    left, note = xueqiu_source.cooldown()
    if left > 0:
        out.append({"name": "xueqiu.api", "remaining_seconds": round(left, 1),
                    "note": note or "请求失败后静默"})

    # 同花顺金融数据（2026-12-19）：鉴权失败 1 小时 / 秒级限流 30s / 5xx 600s /
    # 日限额熔断到次日 00:05（熔断状态持久化在 system_config）。
    from backend.data_sources import hithink_source
    left, note = hithink_source.cooldown()
    if left > 0:
        item = {"name": "hithink.api", "remaining_seconds": round(left, 1),
                "note": note or "接口不可用，冷却中"}
        last = hithink_source.last_error()
        if last.get("code") is not None or last.get("request_id"):
            item["last_error"] = last
        out.append(item)

    # 宽基 ETF 量能：东财日线失败后静默 1 小时，期间日线基准直接走雪球
    from backend.services import etf_volume_service
    item = _cooldown("etf_volume.eastmoney_kline", etf_volume_service._em_kline_fail_until, now,
                     "东财日线失败后静默，日线基准改走雪球")
    if item:
        out.append(item)

    # 注意用属性访问：`from x import name` 绑定的是导入瞬间的值，模块内
    # global 重新赋值后就读不到了
    item = _cooldown("managers.fund_manager_em",
                     fund_manager_service._last_fail_time + fund_manager_service._FAIL_COOLDOWN,
                     now, "全量经理表拉取失败，短窗口内不重试")
    if item:
        out.append(item)

    return out


def _collect_caches(now: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    from backend.data_sources.akshare_adapter import AKShareAdapter
    from backend.services import fund_manager_service
    from backend.services.index_valuation_service import (
        IndexValuationService, OtcTradeStatusService,
    )
    from backend.services.market_service import MarketService

    for key, (ts, _val) in sorted(MarketService._cache.items()):
        out.append(_cache(f"market.{key}", ts, MarketService._CACHE_TTL, 1, now))

    out.append(_cache(
        "index_valuation", IndexValuationService._ts, IndexValuationService._TTL,
        len(IndexValuationService._cache or []), now,
    ))
    out.append(_cache(
        "otc_trade_status", OtcTradeStatusService._ts, OtcTradeStatusService._TTL,
        len(OtcTradeStatusService._cache or {}), now,
    ))
    out.append(_cache(
        "managers.fund_manager_em", fund_manager_service._cache_ts,
        fund_manager_service._MANAGER_CACHE_TTL,
        len(fund_manager_service._manager_cache or []), now,
    ))
    out.append(_cache(
        "akshare.fund_name_map", AKShareAdapter._cache_timestamp,
        AKShareAdapter._CACHE_TTL, len(AKShareAdapter._fund_name_map or {}), now,
    ))
    out.append(_cache(
        "akshare.bond_yield", AKShareAdapter._bond_yield_ts,
        AKShareAdapter._SHARED_CACHE_TTL,
        1 if AKShareAdapter._bond_yield_cache is not None else 0, now,
    ))
    for idx_code, (ts, _df) in sorted(AKShareAdapter._index_value_cache.items()):
        out.append(_cache(f"akshare.index_value.{idx_code}", ts,
                          AKShareAdapter._SHARED_CACHE_TTL, 1, now))

    return out


# 数据末点新鲜度（2026-11-21 新增）
#
# 为什么需要这一维度：现有 `_cache()` 只比较「缓存年龄 vs TTL」，而温度计停摆
# 6 天那次恰恰是 **缓存看似新鲜、数据却是 6 天前** —— 每次请求都失败并返回旧
# cache，`_ts` 一直停在 11-15，`date` 停在 11-13，界面上却看不出任何异常。
# 用户只能靠自己发现「怎么还是 13 号」。
#
# 这里登记「该服务手上的数据末点是哪天」，与当天比较给出滞后天数。
# 阈值按数据频率分档：日频 >3 天可疑、周频 >10 天、月频 >45 天。
_FRESHNESS_RULES = {
    # name: (max_lag_days, 说明)
    # 阈值按数据频率分档：日频紧、月频宽，避免长假/停牌误报
    "temperature": (7, "月频序列，但每月都有新点；>7 天说明上游停摆"),
    "index_valuation": (7, "同温度计同源（乐咕月频）"),
    "market_capital_flow": (5, "日频资金流；>5 天覆盖周末+短假"),
    "hsgt_flow": (5, "北向资金日频；同资金流"),
    "sector_flow": (5, "板块资金流日频"),
    "us_market_timing": (40, "月频趋势，容忍度宽"),
    "tencent_fund_nav": (5, "官方净值日频；>5 天覆盖周末+短假"),
    # 2026-12-19：M6 顺手补上（ETF 量能历史原先没登记，日线源停摆两周也看不出来）
    "etf_volume_history": (5, "日频自存历史；>5 天说明日线基准断了"),
    "lhb_daily": (4, "日频龙虎榜；>4 天覆盖周末+短假"),
    "market_breadth": (5, "全市场宽度日频；>5 天说明增量文件没更新"),
}


def _collect_freshness(now: float) -> list[dict[str, Any]]:
    """各服务「手上数据的末点日期」vs 当天（纯内存，零网络）"""
    out: list[dict[str, Any]] = []
    today = now_beijing().date()

    def _add(name: str, data_date, extra: Optional[dict] = None) -> None:
        if not data_date:
            # 缓存为空也要露一条：服务还没成功取过数（首次启动 / 一直在失败），
            # 比"列表里干脆没有这一项"更容易发现异常
            out.append({
                "name": name, "data_date": None, "lag_days": None,
                "max_lag_days": _FRESHNESS_RULES.get(name, (7, ""))[0],
                "stale": True, "note": "尚无数据（未成功取过数）",
                **(extra or {}),
            })
            return
        try:
            if isinstance(data_date, str):
                from datetime import datetime
                d = datetime.strptime(str(data_date)[:10], "%Y-%m-%d").date()
            else:
                d = data_date
        except (ValueError, TypeError):
            return
        lag = (today - d).days
        limit, note = _FRESHNESS_RULES.get(name, (7, ""))
        item: dict[str, Any] = {
            "name": name,
            "data_date": d.isoformat(),
            "lag_days": lag,
            "max_lag_days": limit,
            "stale": lag > limit,
            "note": note,
        }
        if extra:
            item.update(extra)
        out.append(item)

    # 温度计
    try:
        from backend.services.market_temperature_service import MarketTemperatureService
        cache = MarketTemperatureService._cache or {}
        _add("temperature", cache.get("date"), {
            "fail_count": MarketTemperatureService._fail_count,
            "cached_at": (
                now_beijing().fromtimestamp(MarketTemperatureService._ts).strftime("%Y-%m-%d %H:%M")
                if MarketTemperatureService._ts else None
            ),
        })
    except Exception:  # noqa: BLE001 - 健康快照本身不能崩
        pass

    # 指数高低估
    try:
        from backend.services.index_valuation_service import IndexValuationService
        rows = IndexValuationService._cache or []
        dates = [r.get("date") for r in rows if isinstance(r, dict) and r.get("date")]
        if dates:
            _add("index_valuation", max(dates))
    except Exception:  # noqa: BLE001
        pass

    # 美股择时
    try:
        from backend.services.us_market_timing_service import UsMarketTimingService
        cache = UsMarketTimingService._cache or {}
        _add("us_market_timing", cache.get("date"))
    except Exception:  # noqa: BLE001
        pass

    # 日频资金流三兄弟（2026-11-21 扩展）：都从 MarketService 的 TTL 缓存读，
    # 缓存值是 (ts, payload)，payload 里带 date/trade_date
    try:
        from backend.services.market_service import MarketService

        def _payload(key: str):
            hit = MarketService._cache.get(key)
            if not hit:
                return None
            val = hit[1] if isinstance(hit, tuple) and len(hit) == 2 else hit
            if isinstance(val, dict):
                return val.get("date") or val.get("trade_date")
            return None

        _add("market_capital_flow", _payload("market_capital_flow"))
        _add("hsgt_flow", _payload("hsgt_flow"))
        # 板块是 list，取最大日期
        sector = MarketService._cache.get("sector_flow_rankings")
        if sector:
            val = sector[1] if isinstance(sector, tuple) and len(sector) == 2 else sector
            if isinstance(val, list):
                dates = [r.get("date") or r.get("trade_date")
                         for r in val if isinstance(r, dict)]
                dates = [d for d in dates if d]
                if dates:
                    _add("sector_flow", max(dates))
    except Exception:  # noqa: BLE001
        pass

    # 龙虎榜（2026-12-19）：KV 里最新一个交易日
    try:
        import json
        import sqlite3

        from backend.config import settings

        path = f"{settings.DATABASE_DIR}/{settings.DATABASE_NAME}"
        con = sqlite3.connect(path, timeout=3)
        try:
            row = con.execute(
                "select data_json from fund_data_caches where cache_key=?", ("lhb_daily",)
            ).fetchone()
        finally:
            con.close()
        days = json.loads(row[0]) if row and row[0] else {}
        ok_keys = sorted(k for k, v in (days or {}).items()
                         if isinstance(v, dict) and v.get("status") == "ok")
        _add("lhb_daily", ok_keys[-1] if ok_keys else None)
    except Exception:  # noqa: BLE001
        pass

    # 全市场宽度（2026-12-19）：读本地 DuckDB 面板的最新交易日
    try:
        from backend.services import market_panel

        _add("market_breadth", market_panel.latest_trade_date())
    except Exception:  # noqa: BLE001
        pass

    # 腾讯官方净值（2026-11-26 新增，fundgz 下线后的主数据源）：
    # 从实时估值缓存里取最新净值日期，判断官方净值链路是否还活着
    try:
        from backend.services.fund_realtime_service import (
            FundRealtimeService, is_fundgz_dead,
        )

        nav_dates = []
        for _code, hit in (FundRealtimeService._cache or {}).items():
            est = hit[1] if isinstance(hit, tuple) and len(hit) == 2 else hit
            if isinstance(est, dict) and est.get("source") == "tencent_nav":
                d = est.get("nav_date")
                if d:
                    nav_dates.append(str(d)[:10])
        _add("tencent_fund_nav", max(nav_dates) if nav_dates else None, {
            "fundgz_dead": is_fundgz_dead(),
        })
    except Exception:  # noqa: BLE001
        pass

    return out


def _collect_scheduler(now: float) -> dict[str, Any]:
    """调度器当日熔断：某计划连续失败达上限后当日不再重试（防整天反复打被限的源）"""
    from backend.scheduler.task_scheduler import task_scheduler

    today = now_beijing().strftime("%Y-%m-%d")
    trips = [
        {"schedule_id": sid, "consecutive_failures": fails}
        for (day, sid), fails in task_scheduler._daily_fail.items()
        if day == today and fails >= task_scheduler.DAILY_FAIL_LIMIT
    ]
    return {
        "daily_fail_limit": task_scheduler.DAILY_FAIL_LIMIT,
        "tripped_today": sorted(trips, key=lambda x: x["schedule_id"]),
    }


def _collect_schedule_freshness(now: float) -> list[dict[str, Any]]:
    """各定时计划的「上次运行」距今天数（2026-11-21 扩展）

    与数据末点互补：数据末点看的是**取数**成不成功，这里看的是**推送链路**
    有没有跑起来。两者都正常才算整体健康——曾经出现过取数正常但定时任务
    连续失败、用户几天收不到推送却毫无提示的情况。

    读 DB（计划表很小，只取必要列），调用方是同步上下文，用短连接查询。
    """
    out: list[dict[str, Any]] = []
    try:
        import sqlite3

        from backend.config import settings

        # DATABASE_URL 形如 sqlite+aiosqlite:///./data/fund_quant.db
        url = settings.DATABASE_URL
        path = url.split("///", 1)[-1] if "///" in url else url
        con = sqlite3.connect(path, timeout=5)
        try:
            rows = con.execute(
                "select id, name, enabled, last_run_at from schedules order by id"
            ).fetchall()
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - 健康快照不能因 DB 抖动而崩
        return out

    today = now_beijing().date()
    for sid, name, enabled, last_run in rows:
        if not enabled:
            continue
        lag = None
        if last_run:
            try:
                from datetime import datetime
                dt = datetime.fromisoformat(str(last_run)[:19])
                lag = (today - dt.date()).days
            except (ValueError, TypeError):
                lag = None
        # 超过 2 天没跑过 = 可疑（日频计划每天该跑一次，留一天容错）
        out.append({
            "name": f"schedule#{sid}",
            "label": name or f"计划 #{sid}",
            "last_run_at": str(last_run)[:19] if last_run else None,
            "lag_days": lag,
            "max_lag_days": 2,
            "stale": lag is None or lag > 2,
        })
    return out


def collect_health() -> dict[str, Any]:
    """聚合快照（纯内存读取，可在 async 路径直接调用）"""
    now = time.time()
    cooldowns = _collect_cooldowns(now)
    caches = _collect_caches(now)
    freshness = _collect_freshness(now)
    schedule_freshness = _collect_schedule_freshness(now)
    quality = _collect_quality()
    return {
        "generated_at": now_beijing().strftime("%Y-%m-%d %H:%M:%S"),
        "cooldowns": cooldowns,
        "caches": caches,
        "freshness": freshness,
        "schedule_freshness": schedule_freshness,
        "scheduler": _collect_scheduler(now),
        "quality": quality,
        "summary": {
            "cooldown_count": len(cooldowns),
            "stale_cache_count": sum(1 for c in caches if c["stale"]),
            # 数据末点滞后超阈值 —— 这次温度计停摆 6 天正是这类，原快照看不出
            "stale_data_count": sum(1 for f in freshness if f["stale"]),
            "stale_data_names": [f["name"] for f in freshness if f["stale"]],
            "stale_schedule_count": sum(1 for f in schedule_freshness if f["stale"]),
            "quality_error_count": quality["summary"]["error"],
            "quality_warn_count": quality["summary"]["warn"],
        },
    }


def _collect_quality() -> dict[str, Any]:
    """值级检查 + 全市场面板 SQL 检查（2026-12-19）

    只读既有内存状态与本地库，零网络；任何一项失败都不能让健康快照整体崩。
    """
    from backend.services import data_quality

    results: list[dict] = []

    # ETF 量能自存历史：从 DB 直接读（健康快照是同步上下文，用短连接）
    try:
        import json
        import sqlite3

        from backend.config import settings

        path = f"{settings.DATABASE_DIR}/{settings.DATABASE_NAME}"
        con = sqlite3.connect(path, timeout=3)
        try:
            row = con.execute(
                "select data_json from fund_data_caches where cache_key=?",
                ("etf_volume_history",),
            ).fetchone()
        finally:
            con.close()
        if row and row[0]:
            results.extend(data_quality.check_etf_volume(json.loads(row[0])))
    except Exception:  # noqa: BLE001
        pass

    # 龙虎榜：从 KV 读最近数据做两项检查
    try:
        import json
        import sqlite3

        from backend.config import settings

        path = f"{settings.DATABASE_DIR}/{settings.DATABASE_NAME}"
        con = sqlite3.connect(path, timeout=3)
        try:
            row = con.execute(
                "select data_json from fund_data_caches where cache_key=?",
                ("lhb_daily",),
            ).fetchone()
        finally:
            con.close()
        if row and row[0]:
            results.extend(data_quality.check_lhb(json.loads(row[0])))
    except Exception:  # noqa: BLE001
        pass

    # 全市场面板：DuckDB SQL 检查（未装 duckdb / 无库文件时返回空）
    try:
        results.extend(data_quality.run_panel_checks())
    except Exception:  # noqa: BLE001
        pass

    return {
        "checks": results,
        "summary": data_quality.summarize(results),
    }
