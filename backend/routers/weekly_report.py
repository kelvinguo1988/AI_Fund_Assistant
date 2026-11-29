"""Weekly report - config, on-demand run, stored reports (P3)

The read-only `GET /api/analysis/weekly-report` (live collection with explicit
switches) stays where it is. This router adds what the UI needs on top:

- `GET  /config`        scheduler switch, time, and which enhancements are on
- `PUT  /config`        change them (re-registers the scheduled job)
- `POST /run`           run once now, with the configured switches, and store it
- `GET  /status`        last run outcome (did it run, did every step succeed)
- `GET  /reports`       stored reports, newest week first
- `GET  /reports/{week}` open a stored report (no upstream requests)

`POST /run` is deliberately a separate action from opening a stored report:
generating costs real upstream requests, browsing costs none.
"""

import logging
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_db
from backend.schemas.common import ApiResponse

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/config")
async def get_weekly_report_config(db: AsyncSession = Depends(get_db)):
    from backend.services.weekly_report_service import get_weekly_config

    cfg = await get_weekly_config(db)
    # expose the key names so the UI can say exactly what is stored
    return ApiResponse(data=cfg)


@router.put("/config")
async def update_weekly_report_config(body: dict, db: AsyncSession = Depends(get_db)):
    from backend.scheduler.task_scheduler import task_scheduler
    from backend.services.weekly_report_service import save_weekly_config

    cfg = await save_weekly_config(db, body)
    await task_scheduler.register_weekly_report_now()
    return ApiResponse(data=cfg)


@router.get("/status")
async def weekly_report_status():
    """Last run + scheduler state. Works before the first run (all null)."""
    from backend.services import weekly_store as ws

    status = ws.read_status()
    next_run: Optional[str] = None
    job_exists = False
    try:
        from backend.scheduler.task_scheduler import task_scheduler

        job = task_scheduler._scheduler.get_job("weekly_report")
        if job is not None and job.next_run_time is not None:
            job_exists = True
            next_run = job.next_run_time.strftime("%Y-%m-%d %H:%M:%S")
    except Exception as e:  # noqa: BLE001 - scheduler not started (tests / shutdown)
        logger.debug(f"读取周报任务状态失败: {type(e).__name__}")
    reports = ws.list_reports()
    return ApiResponse(data={
        "last_run": status,
        "job_registered": job_exists,
        "next_run": next_run,
        "stored_reports": len(reports),
        "latest_week": reports[0]["week_end"] if reports else None,
    })


@router.post("/run")
async def run_weekly_report_now(db: AsyncSession = Depends(get_db)):
    """Generate once now using the saved switches, store it, return the summary.

    Synchronous on purpose: ~70 upstream requests, typically 1-3 minutes.
    Returns the summary rather than the HTML so the caller can tell a partial
    failure (report produced, narrative failed) from a clean run.
    """
    from backend.services import weekly_store as ws
    from backend.services.weekly_report_service import (
        get_weekly_config, run_weekly_job,
    )

    cfg = await get_weekly_config(db)
    # `end` is the week's Sunday so that running mid-week still files the
    # report under the week it describes; collection truncates at today.
    today = date.today()
    end = today.fromordinal(today.toordinal() + (6 - today.weekday()))
    result = await run_weekly_job(
        db,
        with_policy=cfg["policy"], with_narrate=cfg["narrate"],
        with_calendar=cfg["calendar"], do_save=cfg["save"],
        end=end,
    )
    status = ws.save_run(result)
    return ApiResponse(data={
        "week_end": result.get("week_end"),
        "has_report": status.get("has_report"),
        "errors": result.get("errors") or [],
        "pool_count": result.get("pool_count"),
        "pool_unavailable": result.get("pool_unavailable"),
        "narrated": bool((result.get("narrative") or {}).get("text")),
        "narrative_audit": (result.get("narrative") or {}).get("audit"),
        "switches": {k: cfg[k] for k in ("policy", "narrate", "calendar", "save")},
    })


@router.get("/reports")
async def list_weekly_reports():
    from backend.services import weekly_store as ws

    return ApiResponse(data=ws.list_reports())


@router.get("/reports/{week_end}")
async def open_weekly_report(week_end: str):
    """Serve a stored report. 404 with a hint rather than regenerating."""
    from backend.services import weekly_store as ws

    if not ws.is_valid_week(week_end):
        raise HTTPException(status_code=400, detail="week_end 需为 YYYY-MM-DD")
    html = ws.read_report(week_end)
    if html is None:
        raise HTTPException(
            status_code=404,
            detail=f"{week_end} 这周还没有生成过周报，请先点击「立即生成」",
        )
    return HTMLResponse(html)
