"""宽基 ETF 量能监控 - 清单 / 阈值 / 预览 / 推送 / 定时状态（2026-12-13）

- `GET  /config`     监控清单（代码 / 名称 / 分组）与放量、缩量阈值
- `PUT  /config`     改清单或阈值；不合法返回 400 并说明原因，不会落下半截配置
- `GET  /resolve`    添加标的前校验代码并取名称、推断分组（最多 2 个行情请求）
- `GET  /latest`     最近一次结果；零上游请求
- `POST /preview`    现在算一次，不推送；60s 冷却（429），同一时刻只允许一轮（409）
- `POST /run`        现在算一次并推飞书；5 分钟内刚算过且清单没变就直接推那一份
- `GET  /schedules`  「ETF 量能」类型的计划任务与下次运行时间

预览和推送是两个动作：预览约 13 个上游请求（其中雪球最多 13 个），
推送那一下不再打行情源。
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_db
from backend.models.schedule import Schedule
from backend.schemas.common import ApiResponse

logger = logging.getLogger(__name__)
router = APIRouter()

TASK_TYPE = "etf_volume_brief"


def _next_run(schedule_id: int) -> Optional[str]:
    """调度器里这个任务的下次触发时间；调度器没启动（测试 / 关停中）返回 None"""
    try:
        from backend.scheduler.task_scheduler import task_scheduler

        job = task_scheduler._scheduler.get_job(f"schedule_{schedule_id}")
        if job is not None and job.next_run_time is not None:
            return job.next_run_time.strftime("%Y-%m-%d %H:%M:%S")
    except Exception as e:  # noqa: BLE001 - 调度器未启动时读不到，不是故障
        logger.debug(f"读取 ETF 量能任务状态失败: {type(e).__name__}")
    return None


@router.get("/config")
async def get_config(db: AsyncSession = Depends(get_db)):
    from backend.services.etf_volume_service import get_config as _get

    return ApiResponse(data=await _get(db))


@router.put("/config")
async def update_config(body: dict, db: AsyncSession = Depends(get_db)):
    """body 里出现什么改什么：{"watchlist": [...]} / {"high_x": 1.6} / {"low_x": 0.5}"""
    from backend.services.etf_volume_service import save_config

    try:
        return ApiResponse(data=await save_config(db, body))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None


@router.get("/resolve")
async def resolve(code: str, db: AsyncSession = Depends(get_db)):
    from backend.services.etf_volume_service import resolve_code

    try:
        return ApiResponse(data=await resolve_code(code))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None


@router.get("/latest")
async def latest(db: AsyncSession = Depends(get_db)):
    """最近一次结果（预览 / 推送 / 定时任务都会覆盖它）。不发任何上游请求。"""
    from backend.services.etf_volume_service import get_latest, preview_cooldown_left

    snap, updated_at = await get_latest(db)
    return ApiResponse(data={
        "snapshot": snap,
        "updated_at": updated_at,
        "preview_cooldown_left": round(preview_cooldown_left(), 1),
    })


@router.post("/preview")
async def preview(db: AsyncSession = Depends(get_db)):
    """现在算一次，不推送。会打行情源，所以有 60s 冷却。"""
    from backend.services.etf_volume_service import (
        BusyError, CooldownError, run_snapshot,
    )

    try:
        return ApiResponse(data=await run_snapshot(db, preview=True))
    except CooldownError as e:
        raise HTTPException(
            status_code=429, detail=f"刚算过，请 {int(e.left) + 1} 秒后再试（每次预览都会请求行情源）",
        ) from None
    except BusyError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None


@router.post("/run")
async def run(body: Optional[dict] = None, db: AsyncSession = Depends(get_db)):
    """现在算一次并推飞书。body: {"channel_id": 1}，不传则推给第一个启用的飞书渠道。"""
    from backend.services.etf_volume_service import BusyError, run_snapshot

    try:
        return ApiResponse(data=await run_snapshot(
            db, push=True, channel_id=(body or {}).get("channel_id")))
    except BusyError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None


@router.get("/schedules")
async def schedules(db: AsyncSession = Depends(get_db)):
    """「ETF 量能」类型的计划任务（创建 / 启停仍在「调度计划」页）"""
    rows = (await db.execute(
        select(Schedule).where(Schedule.task_type == TASK_TYPE).order_by(Schedule.id)
    )).scalars().all()
    return ApiResponse(data=[{
        "id": s.id,
        "name": s.name,
        "time_point": s.time_point,
        "cron_expr": s.cron_expr,
        "channel_id": s.channel_id,
        "enabled": s.enabled,
        "last_run_at": s.last_run_at.strftime("%Y-%m-%d %H:%M:%S") if s.last_run_at else None,
        "next_run": _next_run(s.id) if s.enabled else None,
    } for s in rows])
