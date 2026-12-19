"""APScheduler 封装 — 启动/停止/热更新"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from backend.database import async_session_factory
from backend.utils.timezone import now_beijing
from backend.models.schedule import Schedule

logger = logging.getLogger(__name__)


class TaskScheduler:
    """APScheduler 封装

    - 启动时从 schedules 表加载启用任务
    - 支持 Cron + 固定时间触发
    - 前台增删改后热更新调度器
    """

    def __init__(self) -> None:
        self._scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
        # 单日失败计数 {(北京日, schedule_id): 连续失败次数}，跨日自动清
        self._daily_fail: dict[tuple[str, int], int] = {}

    def start(self) -> None:
        """启动调度器"""
        self._scheduler.start()
        logger.info("调度器已启动")
        # 启动后加载任务（持强引用防 GC 取消 + 异常可见）
        import asyncio

        def _log_task_err(t):
            if not t.cancelled() and t.exception():
                logger.error(f"调度器后台任务异常: {t.exception()}", exc_info=t.exception())

        self._startup_tasks = [
            asyncio.create_task(self.reload_jobs()),
            asyncio.create_task(self._register_holiday_sync()),
            asyncio.create_task(self._register_auto_backtest()),
            asyncio.create_task(self._register_advice_backfill()),
            asyncio.create_task(self._register_weekly_report()),
            asyncio.create_task(self._register_credential_expiry_check()),
        ]
        for t in self._startup_tasks:
            t.add_done_callback(_log_task_err)

    def shutdown(self) -> None:
        """停止调度器"""
        self._scheduler.shutdown(wait=False)
        logger.info("调度器已停止")

    # 固定注册任务（start() 时注册，reload_jobs 不得移除）
    _FIXED_JOB_IDS = {"auto_full_backtest", "holiday_auto_sync", "advice_weekly_backfill",
                     "weekly_report"}

    async def reload_jobs(self) -> None:
        """从数据库重新加载所有调度任务"""
        # 移除调度表任务（保留固定任务，否则任何调度 CRUD 都会
        # 静默杀掉周日自动回测和调休同步）
        for job in self._scheduler.get_jobs():
            if job.id in self._FIXED_JOB_IDS:
                continue
            self._scheduler.remove_job(job.id)

        # 从数据库加载
        async with async_session_factory() as session:
            result = await session.execute(
                select(Schedule).where(Schedule.enabled == True)
            )
            schedules = result.scalars().all()

            for sched in schedules:
                try:
                    trigger = self._build_trigger(sched)
                    if trigger:
                        self._scheduler.add_job(
                            self._run_task,
                            trigger=trigger,
                            id=f"schedule_{sched.id}",
                            args=[sched.id],
                            replace_existing=True,
                            # 防止长任务与下一次触发重叠执行；错过触发点 5 分钟内补跑
                            max_instances=1,
                            coalesce=True,
                            misfire_grace_time=300,
                        )
                        logger.info(f"已加载调度: {sched.name} (id={sched.id})")
                except Exception as e:
                    logger.error(f"加载调度失败 {sched.name}: {e}")

    def _build_trigger(self, sched: Schedule) -> CronTrigger | None:
        """根据调度配置构建触发器

        优先使用 cron_expr，其次使用 time_point
        """
        if sched.cron_expr:
            try:
                parts = sched.cron_expr.strip().split()
                if len(parts) == 5:
                    return CronTrigger(
                        minute=parts[0],
                        hour=parts[1],
                        day=parts[2],
                        month=parts[3],
                        day_of_week=parts[4],
                        timezone="Asia/Shanghai",
                    )
            except Exception as e:
                logger.warning(f"Cron 表达式解析失败: {sched.cron_expr}, {e}")

        if sched.time_point:
            try:
                hour, minute = sched.time_point.split(":")
                # 工作日触发
                return CronTrigger(
                    hour=int(hour),
                    minute=int(minute),
                    day_of_week="mon-fri",
                    timezone="Asia/Shanghai",
                )
            except Exception as e:
                logger.warning(f"时间点解析失败: {sched.time_point}, {e}")

        return None

    # 单日连续失败熔断阈值（按 schedule_id 计）
    DAILY_FAIL_LIMIT = 3

    def _fail_key(self, schedule_id: int) -> tuple[str, int]:
        from backend.utils.timezone import beijing_today
        return (beijing_today().isoformat(), schedule_id)

    async def _run_task(self, schedule_id: int) -> None:
        """执行调度任务

        失败重试：网络抖动类瞬时故障重试 1 次（间隔 60s），
        重试仍失败记 ERROR（含堆栈），不再无限重试（防雪崩）。

        单日熔断（2026-09-29 审查 P1）：小时级 cron 调度在数据源被风控时，
        每次触发都完整重跑"全量分析 + 1 次重试"= 一天十几轮连打行情源，
        正是封禁的成因。同一调度当天累计失败到阈值后当天不再执行，只埋点一次。
        """
        key = self._fail_key(schedule_id)
        # 顺带清掉往日的计数（dict 只增会随运行时间无限增长）
        today = key[0]
        for stale in [k for k in self._daily_fail if k[0] != today]:
            self._daily_fail.pop(stale, None)
        fails = self._daily_fail.get(key, 0)
        if fails >= self.DAILY_FAIL_LIMIT:
            logger.warning(
                f"调度任务 {schedule_id} 当日已连续失败 {fails} 次，"
                f"触发单日熔断，本次触发跳过（次日自动恢复）"
            )
            return

        logger.info(f"调度任务开始执行: schedule_id={schedule_id}")

        try:
            await self._execute_task_once(schedule_id)
        except Exception as e:
            logger.error(
                f"调度任务首次执行失败 schedule_id={schedule_id}，60s 后重试 1 次: "
                f"{type(e).__name__}: {e}",
                exc_info=True,
            )
            await asyncio.sleep(60)
            try:
                await self._execute_task_once(schedule_id)
                logger.info(f"调度任务重试成功: schedule_id={schedule_id}")
                self._daily_fail[key] = 0
            except Exception as retry_e:
                self._daily_fail[key] = fails + 1
                logger.error(
                    f"调度任务重试仍失败 schedule_id={schedule_id}（已重试 1 次，放弃）: "
                    f"{type(retry_e).__name__}: {retry_e}",
                    exc_info=True,
                )
                from backend.services.error_log_service import log_source_failure
                log_source_failure(
                    module=f"scheduler.schedule_{schedule_id}",
                    message=(
                        f"调度任务当日累计失败 {self._daily_fail[key]} 次"
                        f"（阈值 {self.DAILY_FAIL_LIMIT}，达到后当日不再重跑）: "
                        f"{type(retry_e).__name__}: {str(retry_e)[:160]}"
                    ),
                    category="other",
                )
        else:
            self._daily_fail[key] = 0

    # 调度取分析锁的最长等待：手动流式分析（前端 SSE）可跑 10~30 分钟，
    # 原实现把 AnalysisService._run_lock 整段持有视为"调度自然 misfire 跳过"，
    # 当日推送在日志里只剩一条 misfire 信息就静默丢失（2026-09-29 审查 P0）。
    _LOCK_WAIT_SECONDS = 900

    async def _acquire_run_lock(self, schedule_id: int):
        """带超时地获取分析进程锁；返回 lock 或 None（None=本轮放弃）"""
        import asyncio

        from backend.services.analysis_service import AnalysisService

        if AnalysisService._run_lock is None:
            AnalysisService._run_lock = asyncio.Lock()
        lock = AnalysisService._run_lock
        if lock.locked():
            logger.warning(
                f"调度 schedule_id={schedule_id} 等待分析进程锁"
                f"（手动分析或其他调度正在跑），最长 {self._LOCK_WAIT_SECONDS}s"
            )
        try:
            await asyncio.wait_for(lock.acquire(), timeout=self._LOCK_WAIT_SECONDS)
        except asyncio.TimeoutError:
            return None
        return lock

    @staticmethod
    def _release_run_lock(lock) -> None:
        if lock is not None and lock.locked():
            lock.release()

    async def _push_with_retry(self, schedule_id: int, results, sched) -> None:
        """推送（独立会话 + 1 次重试）。

        分析已成功、仅推送失败时只埋点不上抛：上抛会触发 _run_task 整任务
        重跑 → 全量分析 + 连打行情源（防封禁，2026-09-01 既定口径）。
        """
        from backend.services.analysis_service import AnalysisService
        from backend.services.push_service import PushService
        from backend.services.error_log_service import log_source_failure

        lock = await self._acquire_run_lock(schedule_id)
        if lock is None:
            logger.error(f"推送跳过 schedule_id={schedule_id}：分析进程锁等待超时")
            log_source_failure(
                module=f"scheduler.push.schedule_{schedule_id}",
                message=(
                    f"推送前等待分析进程锁超过 {self._LOCK_WAIT_SECONDS}s，"
                    f"本轮不推送（results={len(results)} 只已落库）"
                ),
                category="timeout",
            )
            return
        try:
            async with async_session_factory() as session:
                push_svc = PushService(session)
                push_err: Optional[Exception] = None
                for attempt in (1, 2):
                    try:
                        push_err = None
                        push_results = await push_svc.push_analysis_results(
                            results, sched.channel_id
                        )
                        failed = [k for k, ok in push_results.items() if not ok]
                        if failed:
                            logger.error(
                                f"推送部分失败 schedule_id={schedule_id} "
                                f"channel_id={sched.channel_id} "
                                f"失败项: {failed}（共 {len(failed)}/{len(push_results)}）"
                            )
                        break
                    except Exception as e:
                        push_err = e
                        logger.error(
                            f"推送整体失败 schedule_id={schedule_id} "
                            f"channel_id={sched.channel_id} 第 {attempt} 次: "
                            f"{type(e).__name__}: {e}",
                            exc_info=True,
                        )
                        if attempt == 1:
                            await asyncio.sleep(60)
                if push_err is not None:
                    log_source_failure(
                        module=f"scheduler.push.schedule_{schedule_id}",
                        message=(
                            f"推送重试后仍失败 channel_id={sched.channel_id} "
                            f"results={len(results)} 只: "
                            f"{type(push_err).__name__}: {push_err}"
                        ),
                        category="push",
                    )
        finally:
            self._release_run_lock(lock)

    async def _execute_task_once(self, schedule_id: int) -> None:
        """调度任务单次执行（分析 + 推送），供 _run_task 重试调用

        会话边界（2026-09-29 审查 P0）：交易日闸门 / 分析 / 推送各自独立
        session。原实现单个 `async with async_session_factory()` 从交易日
        判定一路包住分析、预热、推送重试与两处 `await asyncio.sleep(60)`
        —— 会话在睡眠期间持续占用，且内部任一次 rollback 会把前面已 flush
        未 commit 的写入一并废掉。
        """
        try:
            from backend.services.analysis_service import AnalysisService
            from backend.data_sources.trading_calendar import (
                is_a_share_trading_day_async,
            )
            from backend.utils.timezone import beijing_today

            # 严格 A 股交易日闸门：周末 + 法定休市日（含调休休息日）一律不推送。
            # 数据源优先级：holiday_calendar 表（已同步国务院放假安排，含调休）
            #   → 缺失时回退 chinese_calendar。
            # 闸门用北京日：UTC 容器里 date.today() 与北京日在晚间会差一天。
            today = beijing_today()
            async with async_session_factory() as session:
                if not await is_a_share_trading_day_async(session, today):
                    logger.info(
                        f"今天({today})非 A 股交易日，跳过调度 schedule_id={schedule_id}"
                    )
                    return

                # 更新上次运行时间
                result = await session.execute(
                    select(Schedule).where(Schedule.id == schedule_id)
                )
                sched = result.scalars().first()
                if sched:
                    sched.last_run_at = now_beijing()

                await session.commit()

            # AI 每日简报：独立任务类型，不跑全量分析（防连打行情源），
            # 失败静默（仅埋点），不影响其他调度任务
            if sched and sched.task_type == "ai_daily_brief":
                async with async_session_factory() as session:
                    await self._run_ai_daily_brief(session, sched)
                logger.info(f"调度任务完成: schedule_id={schedule_id}")
                return

            # 宽基 ETF 量能（交易日 14:00）：与简报同口径——不跑全量分析，
            # 失败静默（仅埋点），不触发 _run_task 的整任务重试
            if sched and sched.task_type == "etf_volume_brief":
                async with async_session_factory() as session:
                    await self._run_etf_volume_brief(session, sched)
                logger.info(f"调度任务完成: schedule_id={schedule_id}")
                return

            # 全市场趋势增量（交易日 12:30 与 20:30 各一次，不推送）：
            # 增量文件每天几点生成还不确定，跑两次，第一次拿到新数据就跳过第二次
            if sched and sched.task_type == "market_breadth_update":
                async with async_session_factory() as session:
                    await self._run_market_breadth_update(session, sched)
                logger.info(f"调度任务完成: schedule_id={schedule_id}")
                return

            # ── 分析段（独立会话，显式持锁而非依赖 run_analysis 内部加锁）──
            lock = await self._acquire_run_lock(schedule_id)
            if lock is None:
                logger.error(
                    f"调度 schedule_id={schedule_id} 放弃本轮：分析进程锁等待超时"
                    f"（>{self._LOCK_WAIT_SECONDS}s，手动/其他分析长期占用）"
                )
                from backend.services.error_log_service import log_source_failure
                log_source_failure(
                    module=f"scheduler.analysis.schedule_{schedule_id}",
                    message=(
                        f"等待分析进程锁超过 {self._LOCK_WAIT_SECONDS}s，"
                        f"本轮调度分析与推送一并跳过"
                    ),
                    category="timeout",
                    severity="warning",
                )
                return
            try:
                async with async_session_factory() as session:
                    # 执行分析
                    from backend.config import settings
                    # 市场环境快照含盘中实时指标（涨跌家数）：调度分析前清缓存，
                    # 避免复用盘中旧快照污染收盘后的分析（与 MarketService 清缓存模式一致）
                    from backend.services.market_regime_service import MarketRegimeService
                    MarketRegimeService.clear_cache()
                    svc = AnalysisService(
                        session,
                        joinquant_user=settings.JOINQUANT_USER,
                        joinquant_password=settings.JOINQUANT_PASSWORD,
                    )
                    results = await svc._run_analysis_locked()

                    # 预热实时估值缓存：推送后用户打开仪表盘即可见当日实时涨跌，
                    # 无需前端轮询（页面加载/刷新时也会触发，此处保证推送后数据新鲜）。
                    # 契约：本轮是调度内【唯一】的 force=True 强刷轮。PushService 取数时
                    # 走缓存优先（覆盖率不足才强刷），直接消费这里写入的 _estimate_cache。
                    # 若把推送改回 force=True，一次调度会连打三轮行情源 → 东财反爬
                    # 熔断 600s → 推送反而拿不到数据（2026-09-01 修复）。
                    rt_funds: list = []
                    try:
                        from backend.services.fund_realtime_service import FundRealtimeService
                        from backend.models.fund import Fund as _Fund
                        rt_stmt = await session.execute(
                            select(_Fund).where(_Fund.status == "active")
                        )
                        rt_funds = list(rt_stmt.scalars().all())
                        if rt_funds:
                            rt_svc = FundRealtimeService(session)
                            await rt_svc.get_realtime(rt_funds, force=True)
                    except Exception as rt_err:
                        logger.warning(
                            f"实时估值预热失败（不影响推送）: "
                            f"{type(rt_err).__name__}: {rt_err}",
                            exc_info=True,
                        )

                    # AI 点评（2026-10-22）：必须在【推送之前】生成，
                    # 否则推送里的「AI 点评」段落永远为空——推送读的是
                    # 刚跑完的 results，点评落库后才有内容。
                    # 同步 await：调度任务没有用户在等，慢一点没关系；
                    # 失败只记日志，不影响推送。
                    try:
                        from backend.llm.factory import LLMFactory
                        from backend.models.system_config import SystemConfig as _SC
                        from backend.services.ai_comment_service import generate_comments

                        cm_rows = (await session.execute(select(_SC))).scalars().all()
                        cm = {c.config_key: c.config_value for c in cm_rows}
                        ai_model = cm.get("ai_model", "deepseek")
                        api_key = cm.get("ai_api_key", "")
                        if api_key or ai_model == "zen-free":
                            provider = LLMFactory.create(
                                ai_model, api_key,
                                cm.get("ai_base_url", "https://api.deepseek.com/v1"),
                                model_id=(cm.get("ai_model_id") or "").strip() or None,
                            )
                            ai_res = await generate_comments(session, provider)
                            logger.info(f"调度内 AI 点评: {ai_res}")
                            # 点评落库后把内容回填进 results（推送读的是 DTO）
                            comment_map = {}
                            from backend.models.analysis_result import (
                                AnalysisResult as _AR,
                            )
                            from backend.models.fund import Fund as _F2
                            rows2 = (await session.execute(
                                select(_AR, _F2)
                                .join(_F2, _AR.fund_id == _F2.id)
                                .where(_AR.ai_comment.isnot(None))
                            )).all()
                            for ar, f in rows2:
                                comment_map[f.code] = ar.ai_comment
                            for r in results:
                                c = comment_map.get(getattr(r, "fund_code", ""))
                                if c:
                                    r.ai_comment = c
                    except Exception as ai_err:  # noqa: BLE001
                        logger.warning(
                            f"调度内 AI 点评失败（不影响推送）: "
                            f"{type(ai_err).__name__}: {ai_err}"
                        )
            finally:
                # 会话随块结束关闭；结果已是 DTO，脱离会话可安全读取
                self._release_run_lock(lock)

            # ── 推送段（独立会话；其内部重试与 60s sleep 不再占用分析会话）──
            if sched and sched.channel_id:
                await self._push_with_retry(schedule_id, results, sched)

            logger.info(f"调度任务完成: schedule_id={schedule_id}")
        except Exception as e:
            logger.error(
                f"调度任务执行失败 schedule_id={schedule_id}: "
                f"{type(e).__name__}: {e}",
                exc_info=True,
            )
            raise  # 上抛给 _run_task 决定是否重试


    async def _run_ai_daily_brief(self, session, sched: Schedule) -> None:
        """AI 每日简报：agent 解读结构化摘要 → 飞书推送。

        全程静默失败（日志 + error_logs 埋点），不上抛——
        简报属增强功能，LLM/推送异常不应触发 _run_task 的整任务重试
        （重试会再打一轮 LLM，且对推送失败也无补救意义）。
        """
        from backend.services.error_log_service import log_source_failure

        try:
            from backend.ai.presets import run_collect
            brief_md = await run_collect(session, task="daily_brief")
        except Exception as e:
            msg = f"AI 每日简报生成失败 schedule_id={sched.id}: {type(e).__name__}: {str(e)[:200]}"
            logger.warning(msg)
            log_source_failure(module=f"scheduler.ai_daily_brief.{sched.id}",
                               message=msg, category="ai")
            return

        if not sched.channel_id:
            logger.info(f"AI 每日简报已生成但未配置推送渠道 schedule_id={sched.id}（跳过推送）")
            return
        try:
            from sqlalchemy import select as _select

            from backend.models.push_channel import PushChannel
            from backend.push.feishu import FeishuPush

            channel = (await session.execute(
                _select(PushChannel).where(PushChannel.id == sched.channel_id)
            )).scalars().first()
            if channel is None or not channel.enabled or channel.channel_type != "feishu":
                logger.warning(f"AI 每日简报推送渠道不可用 schedule_id={sched.id} channel_id={sched.channel_id}")
                return
            pusher = FeishuPush(webhook_url=channel.webhook_url or "", secret=channel.token)
            ok = await pusher.send(content=brief_md, title="🤖 AI 每日简报")
            if not ok:
                logger.warning(f"AI 每日简报推送失败 schedule_id={sched.id}（FeishuPush 内部已埋点）")
        except Exception as e:
            msg = f"AI 每日简报推送异常 schedule_id={sched.id}: {type(e).__name__}: {str(e)[:200]}"
            logger.warning(msg, exc_info=True)
            log_source_failure(module=f"scheduler.ai_daily_brief.push.{sched.id}",
                               message=msg, category="push")

    async def _run_etf_volume_brief(self, session, sched: Schedule) -> None:
        """宽基 ETF 量能：算一次（行情 + 日线基准）并推飞书。

        全程静默失败（日志 + error_logs 埋点），不上抛：重试只会再打一轮
        行情源，对推送失败也没有补救意义。没取到行情时服务层不推空卡片，
        这里把原因记下来，方便在系统页看到「今天为什么没收到」。
        """
        from backend.services.error_log_service import log_source_failure

        if not sched.channel_id:
            logger.info(f"ETF 量能任务未配置推送渠道 schedule_id={sched.id}（跳过）")
            return
        try:
            from backend.services.etf_volume_service import run_snapshot
            # 定时任务只推给它自己配置的渠道，不回落到「第一个启用的飞书渠道」
            out = await run_snapshot(session, push=True, channel_id=sched.channel_id,
                                     allow_default_channel=False)
        except Exception as e:
            msg = f"ETF 量能任务失败 schedule_id={sched.id}: {type(e).__name__}: {str(e)[:200]}"
            logger.warning(msg)
            log_source_failure(module=f"scheduler.etf_volume_brief.{sched.id}",
                               message=msg, category="other")
            return
        if out.get("pushed") is not True:
            msg = f"ETF 量能任务未推送 schedule_id={sched.id}: {out.get('push_skipped') or '原因未知'}"
            logger.warning(msg)
            log_source_failure(module=f"scheduler.etf_volume_brief.push.{sched.id}",
                               message=msg, category="push")

    async def _run_market_breadth_update(self, session, sched: Schedule) -> None:
        """全市场趋势增量：不推送，全程静默失败（日志 + 埋点）。

        当天已经拿到新数据就跳过（两次任务里第二次通常是空跑）；落后超过
        7 个交易日时服务层会拒绝增量并提示重新全量导入，这里把原因记下来。
        """
        from backend.services.error_log_service import log_source_failure

        try:
            from backend.services import market_breadth_service as svc
            from backend.services import market_panel
            from backend.utils.timezone import beijing_today

            local = market_panel.latest_trade_date()
            if local and local >= beijing_today().isoformat():
                logger.info(f"全市场面板已是当日数据（{local}），跳过 schedule_id={sched.id}")
                return
            out = await svc.refresh(session)
        except Exception as e:  # noqa: BLE001 - 增量失败不影响其他任务
            msg = (f"全市场趋势增量失败 schedule_id={sched.id}: "
                   f"{type(e).__name__}: {str(e)[:200]}")
            logger.warning(msg)
            log_source_failure(module=f"scheduler.market_breadth.{sched.id}",
                               message=msg, category="other")
            return
        if not out.get("ok"):
            msg = (f"全市场趋势增量未完成 schedule_id={sched.id}: "
                   f"{out.get('reason') or '原因未知'}")
            logger.warning(msg)
            log_source_failure(module=f"scheduler.market_breadth.{sched.id}",
                               message=msg, category="data")

    async def register_auto_backtest_now(self) -> None:
        """供系统配置保存后立即重载自动回测任务（开关变更生效）"""
        try:
            await self._register_auto_backtest()
        except Exception as e:  # noqa: BLE001
            logger.error(f"重载自动回测任务失败: {e}")

    async def _register_auto_backtest(self) -> None:
        """注册自动全量回测定时任务（每周日 0 点 Asia/Shanghai）

        开关关闭时移除已注册任务；注册/移除均幂等。
        """
        from backend.database import async_session_factory
        from backend.services.auto_backtest_service import (
            get_auto_config, CFG_ENABLED,
        )

        async with async_session_factory() as session:
            cfg = await get_auto_config(session)
        enabled = cfg["enabled"]

        job_id = "auto_full_backtest"
        existing = self._scheduler.get_job(job_id)
        if not enabled:
            if existing:
                self._scheduler.remove_job(job_id)
                logger.info("自动全量回测已按开关关闭移除")
            return

        trigger = CronTrigger(
            day_of_week="sun", hour=0, minute=0, timezone="Asia/Shanghai"
        )
        self._scheduler.add_job(
            self._run_auto_backtest,
            trigger=trigger,
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,  # 周日 0 点错过（NAS 重启）1 小时内补跑
        )
        logger.info("已注册自动全量回测任务（每周日 00:00 Asia/Shanghai）")

    async def _run_auto_backtest(self) -> None:
        """执行自动全量回测（独立 DB 会话）"""
        try:
            from backend.database import async_session_factory
            from backend.services.auto_backtest_service import AutoBacktestService

            async with async_session_factory() as session:
                svc = AutoBacktestService(session)
                stats = await svc.run_full_backtest()
                logger.info(f"自动回测任务退出: {stats}")
        except Exception as e:
            logger.error(f"自动全量回测任务异常: {e}", exc_info=True)
            from backend.services.error_log_service import log_source_failure
            log_source_failure(
                module="scheduler.auto_full_backtest",
                message=f"自动全量回测失败: {type(e).__name__}: {e}",
                category="other",
            )

    async def _register_advice_backfill(self) -> None:
        """注册到期建议回填任务（每周六 01:00，与周日 00:00 的全量回测错开）

        自进化闭环的样本只有被回填才能变成命中率；无到期样本时任务本身 0 请求，
        所以不设开关，代价可控。
        """
        job_id = "advice_weekly_backfill"
        self._scheduler.add_job(
            self._run_advice_backfill,
            trigger=CronTrigger(day_of_week="sat", hour=1, minute=0, timezone="Asia/Shanghai"),
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
        logger.info("已注册到期建议回填任务（每周六 01:00 Asia/Shanghai）")

    async def _run_advice_backfill(self) -> None:
        try:
            from backend.services.advice_learning_service import run_advice_backfill

            stats = await run_advice_backfill()
            logger.info(f"建议回填任务退出: {stats}")
        except Exception as e:
            logger.error(f"建议回填任务异常: {e}", exc_info=True)
            from backend.services.error_log_service import log_source_failure
            log_source_failure(
                module="scheduler.advice_weekly_backfill",
                message=f"到期建议回填失败: {type(e).__name__}: {e}",
                category="other",
            )

    async def register_weekly_report_now(self) -> None:
        """周报配置变更后重新注册（开关 / 时间）；异常只记日志不外抛"""
        try:
            await self._register_weekly_report()
        except Exception as e:  # noqa: BLE001
            logger.error(f"重载周报任务失败: {e}")

    # ── AI 凭证过期预警（2026-12-13）──────────────────────────────
    async def _register_credential_expiry_check(self) -> None:
        """注册 AI 凭证过期巡检（每日 08:30 Asia/Shanghai）

        背景：trae-cn 凭证 2026-11-28 过期无人察觉，周报 AI 综述静默降级
        半个月才发现。凭证过期是确定性事件，应提前 3 天预警。

        定在 08:30：早于多数用户的上班时间，也避开 09:00 的周报任务、
        以及凌晨的数据同步/回测窗口。相同日期只推一次（幂等，见
        _run_credential_expiry_check 的当日去重）。
        """
        job_id = "ai_credential_expiry_check"
        self._scheduler.add_job(
            self._run_credential_expiry_check,
            trigger=CronTrigger(hour=8, minute=30, timezone="Asia/Shanghai"),
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
        logger.info("已注册 AI 凭证过期巡检任务（每日 08:30 Asia/Shanghai）")

    async def _run_credential_expiry_check(self) -> None:
        """检查 -> 如需预警则推飞书 + 埋错误日志。异常只记日志不外抛。"""
        try:
            from backend.database import async_session_factory
            from backend.services.credential_health_service import (
                check_active_credential, needs_alert, EXPIRY_WARN_DAYS,
            )

            async with async_session_factory() as session:
                result = await check_active_credential(session)
                if not needs_alert(result):
                    logger.info(
                        f"AI 凭证巡检: {result['channel']} {result['status']} "
                        f"（{result['message']}），无需预警"
                    )
                    return

                # 当日去重：同一天同一状态只推一次，避免重启后重复轰炸
                if await self._cred_alert_already_sent_today(session, result):
                    logger.info(f"AI 凭证预警今日已推送，跳过（{result['channel']}）")
                    return

                await self._send_credential_alert(session, result)
                await self._mark_cred_alert_sent(session, result)
        except Exception as e:  # noqa: BLE001
            logger.error(f"AI 凭证巡检任务异常: {e}", exc_info=True)
            from backend.services.error_log_service import log_source_failure
            log_source_failure(
                module="scheduler.ai_credential_expiry_check",
                message=f"AI 凭证过期巡检失败: {type(e).__name__}: {e}",
                category="other",
            )

    async def _cred_alert_already_sent_today(self, session, result: dict) -> bool:
        """当日是否已推送过同状态预警（用 system_config 存标记）。"""
        from sqlalchemy import select

        from backend.models.system_config import SystemConfig
        from backend.utils.timezone import beijing_today

        key = "_cred_alert_sent"
        row = (await session.execute(
            select(SystemConfig).where(SystemConfig.config_key == key)
        )).scalars().first()
        if not row:
            return False
        # 形如 "2026-12-13:trae-cn:warning"
        stamp = f"{beijing_today().isoformat()}:{result['channel']}:{result['status']}"
        return row.config_value == stamp

    async def _mark_cred_alert_sent(self, session, result: dict) -> None:
        from sqlalchemy import select

        from backend.models.system_config import SystemConfig
        from backend.utils.timezone import beijing_today

        key = "_cred_alert_sent"
        stamp = f"{beijing_today().isoformat()}:{result['channel']}:{result['status']}"
        row = (await session.execute(
            select(SystemConfig).where(SystemConfig.config_key == key)
        )).scalars().first()
        if row:
            row.config_value = stamp
        else:
            session.add(SystemConfig(config_key=key, config_value=stamp))
        await session.commit()

    async def _send_credential_alert(self, session, result: dict) -> None:
        """推送飞书预警；无渠道时只埋日志。"""
        from sqlalchemy import select

        from backend.models.push_channel import PushChannel

        channels = (await session.execute(
            select(PushChannel).where(PushChannel.enabled == True)  # noqa: E712
        )).scalars().all()

        icon = "🔴" if result["status"] == "expired" else "🟠"
        title = f"{icon} AI 模型凭证{'已过期' if result['status'] == 'expired' else '即将过期'}"
        body = (
            f"**通道**：{result['channel']}\n"
            f"**状态**：{result['message']}\n"
            f"**到期时间**：{result.get('expires_at') or '未知'}\n\n"
            f"> 周报 AI 综述、其它 AI 点评会受影响。"
            f"请到系统设置重新配置凭证，或到 magpie 重新登录后复制凭证 JSON 粘贴。"
        )

        sent = False
        for ch in channels:
            try:
                if ch.channel_type == "feishu" and ch.webhook_url:
                    from backend.push.feishu import FeishuPush
                    pusher = FeishuPush(webhook_url=ch.webhook_url, secret=ch.token)
                    ok = await pusher.send(content=body, title=title)
                    if ok:
                        sent = True
                        logger.info(f"AI 凭证预警已推送飞书: {ch.name}")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"AI 凭证预警推送 {ch.name} 失败: {e}")

        # 无论是否推送成功都埋一条错误日志，前端/日志可查
        try:
            from backend.services.error_log_service import log_source_failure
            log_source_failure(
                module="ai_credential",
                message=f"AI 凭证{('已过期' if result['status']=='expired' else '即将过期')}"
                        f"（{result['channel']}）：{result['message']}",
                category="dependency",
            )
        except Exception:  # noqa: BLE001
            pass

        if not sent:
            logger.warning(
                f"AI 凭证预警未推送成功（无可用渠道），"
                f"{result['channel']} {result['status']}: {result['message']}"
            )

    async def _register_weekly_report(self) -> None:
        """注册基金池周度复盘任务（周六 HH:MM Asia/Shanghai，默认 09:00）

        定在周六而不是周五收盘后：场外基金净值通常当晚才更新，周五 17:00
        生成会让池内周榜缺最后一天。周六上午净值已落库、盘后数据稳定，
        且与周六 01:00 的建议回填、周日 00:00 的自动回测错开。
        开关默认关闭；注册/移除幂等。
        """
        from backend.database import async_session_factory
        from backend.services.weekly_report_service import get_weekly_config

        async with async_session_factory() as session:
            cfg = await get_weekly_config(session)
        job_id = "weekly_report"
        existing = self._scheduler.get_job(job_id)
        if not cfg["enabled"]:
            if existing:
                self._scheduler.remove_job(job_id)
                logger.info("周度复盘已按开关关闭移除")
            return
        hh, mm = cfg["time"].split(":")
        self._scheduler.add_job(
            self._run_weekly_report,
            trigger=CronTrigger(
                day_of_week="sat", hour=int(hh), minute=int(mm),
                timezone="Asia/Shanghai",
            ),
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            # NAS 周六重启错过的当天仍补跑；再往后本周数据口径已变，不补
            misfire_grace_time=6 * 3600,
        )
        logger.info(f"已注册周度复盘任务（每周六 {cfg['time']} Asia/Shanghai）")

    async def _run_weekly_report(self) -> None:
        """执行周度复盘并留存结果（独立 DB 会话）

        整个函数体包在 try 里：未捕获异常只会被 APScheduler 打进容器日志，
        不进 error_logs——首次定时运行（2026-12-12）就这样静默失败，报告已
        渲染完却在落盘那行抛 TypeError，页面仍显示上一期、告警铃不响。
        """
        from backend.database import async_session_factory
        from backend.services import weekly_store as ws
        from backend.services.weekly_report_service import (
            filed_week_end, get_weekly_config, run_weekly_job,
        )

        try:
            async with async_session_factory() as session:
                cfg = await get_weekly_config(session)
                result = await run_weekly_job(
                    session,
                    with_policy=cfg["policy"], with_narrate=cfg["narrate"],
                    with_calendar=cfg["calendar"], do_save=cfg["save"],
                    # 与「立即生成」同一个归档键，同一周不会存成两份
                    end=filed_week_end(),
                )
                ws.save_run(result)
            for err in result.get("errors") or []:
                logger.warning(f"周度复盘步骤失败: {err}")
            if result.get("errors"):
                from backend.services.error_log_service import log_source_failure
                log_source_failure(
                    module="scheduler.weekly_report",
                    message="周度复盘部分步骤失败",
                    category="data_quality", severity="warning",
                    detail="; ".join(result["errors"])[:400],
                )
            logger.info(
                "周度复盘任务退出: week_end=%s pool=%s errors=%s",
                result.get("week_end"), result.get("pool_count"),
                len(result.get("errors") or []),
            )
        except Exception as e:  # noqa: BLE001 - 定时任务入口不能把异常抛给 APScheduler
            logger.error(f"周度复盘任务异常: {e}", exc_info=True)
            from backend.services.error_log_service import log_source_failure
            log_source_failure(
                module="scheduler.weekly_report",
                message=f"周度复盘任务失败: {type(e).__name__}: {e}",
                category="other",
            )

    async def register_holiday_sync_now(self) -> None:
        """供配置保存后立即重载调休同步任务

        否则改了 holiday_auto_sync_time 要到下次进程重启才生效（注册本身
        replace_existing，幂等；异常只记日志不外抛，配置已落库不该因此报错）。
        """
        try:
            await self._register_holiday_sync()
        except Exception as e:  # noqa: BLE001
            logger.error(f"重载调休同步任务失败: {e}")

    async def _register_holiday_sync(self) -> None:
        """注册调休自动同步任务（每日在 holiday_auto_sync_time 触发一次）"""
        try:
            from sqlalchemy import select

            from backend.models.system_config import SystemConfig

            async with async_session_factory() as session:
                row = (await session.execute(
                    select(SystemConfig).where(SystemConfig.config_key == "holiday_auto_sync_time")
                )).scalars().first()
                tmpl = row.config_value if row else "03:00"
            hh, mm = tmpl.split(":")
            trigger = CronTrigger(
                hour=int(hh), minute=int(mm), day_of_week="*", timezone="Asia/Shanghai"
            )
            self._scheduler.add_job(
                self._run_holiday_auto_sync,
                trigger=trigger,
                id="holiday_auto_sync",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,
            )
            logger.info(f"已注册调休自动同步任务 (每日 {tmpl})")
        except Exception as e:  # noqa: BLE001
            logger.error(f"注册调休自动同步任务失败: {e}")

    async def _run_holiday_auto_sync(self) -> None:
        """执行调休自动同步（受 holiday_auto_sync_enabled 开关控制，成功后按 7 天节流）"""
        try:
            from backend.services.holiday_sync_service import auto_sync_if_enabled

            async with async_session_factory() as session:
                summary = await auto_sync_if_enabled(session)
            logger.info(f"调休自动同步执行完成: {summary}")
        except Exception as e:  # noqa: BLE001
            logger.error(f"调休自动同步执行失败: {e}", exc_info=True)
            from backend.services.error_log_service import log_source_failure
            log_source_failure(
                module="scheduler.holiday_auto_sync",
                message=f"调休自动同步失败: {type(e).__name__}: {e}",
                category="other",
            )


# 全局实例
task_scheduler = TaskScheduler()
