"""全市场趋势研究（2026-12-19）

- `GET  /breadth?days=120`   宽度序列、最新一天分层明细、指数对照、数据日期与口径
- `GET  /breadth/status`     数据日期、落后交易日数、最近一次导入、是否导入中
- `POST /breadth/import`     首次全量导入（后台任务，带进度）
- `POST /breadth/refresh`    手动增量（冷却 60 秒）

全市场明细只留在本地 DuckDB 库里，接口只出现汇总与少量代表股票。
"""

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_db
from backend.schemas.common import ApiResponse

logger = logging.getLogger(__name__)
router = APIRouter()

DISCLAIMER = ("市场宽度与流动性分层是对市场环境的描述，不构成投资建议；"
              "样本为 A 股（默认不含北交所）当日有成交的股票，价格为前复权口径。")

_background: Optional[asyncio.Task] = None


def _start_background(coro_factory) -> bool:
    """起一个后台导入任务；已有任务在跑返回 False"""
    global _background
    if _background is not None and not _background.done():
        return False
    task = asyncio.get_running_loop().create_task(coro_factory())
    _background = task

    def _done(t):
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error("全市场导入任务异常: %s: %s", type(exc).__name__, exc)

    task.add_done_callback(_done)
    return True


@router.get("")
async def get_breadth(
    days: int = Query(120, ge=1, le=1200),
    db: AsyncSession = Depends(get_db),
):
    """宽度序列 + 最新一天分层明细 + 指数对照（零上游请求，只读本地库）"""
    from backend.services import market_breadth_service as svc

    try:
        series = await asyncio.to_thread(svc.read_breadth, days)
        indexes = await asyncio.to_thread(svc.read_indexes, days)
        st = await asyncio.to_thread(svc.status)
    except Exception as e:  # noqa: BLE001 - duckdb 未装 / 库损坏时给可读原因
        return ApiResponse(data={"available": False, "reason": str(e)[:200],
                                 "series": [], "indexes": [], "disclaimer": DISCLAIMER})
    return ApiResponse(data={
        "available": True,
        "data_date": st.get("data_date"),
        "lag_days": st.get("lag_days"),
        "importing": st.get("importing"),
        "latest": series[-1] if series else None,
        "series": series,
        "indexes": indexes,
        "divergence": svc.divergence(indexes, series),
        "disclaimer": DISCLAIMER,
    })


@router.get("/status")
async def get_status():
    """数据日期 / 落后交易日数 / 最近一次导入 / 是否导入中 / 质量检查"""
    from backend.services import market_breadth_service as svc
    from backend.services import data_quality

    try:
        st = await asyncio.to_thread(svc.status)
    except Exception as e:  # noqa: BLE001
        return ApiResponse(data={"available": False, "reason": str(e)[:200]})
    checks = await asyncio.to_thread(data_quality.run_panel_checks)
    st["available"] = st.get("duckdb_available", False)
    st["quality"] = checks
    st["errors"] = [c for c in checks if c.get("severity") == "error"]
    return ApiResponse(data=st)


@router.post("/import")
async def start_import(db: AsyncSession = Depends(get_db)):
    """首次全量导入（后台任务）：下载 10 年日 K + 复权事件，跑完自动算宽度"""
    from backend.services import market_breadth_service as svc
    from backend.services import market_panel

    if market_panel.is_running():
        raise HTTPException(status_code=409, detail="已有全市场导入 / 增量任务在运行")
    started = _start_background(lambda: svc.full_import(db))
    if not started:
        raise HTTPException(status_code=409, detail="已有全市场导入 / 增量任务在运行")
    return ApiResponse(data={"started": True, "message": "已开始全量导入，进度见 /status"})


@router.post("/refresh")
async def refresh(db: AsyncSession = Depends(get_db)):
    """手动增量（冷却 60 秒）"""
    from backend.services import market_breadth_service as svc

    try:
        out = await svc.refresh(db, force=True)
    except svc.CooldownError as e:
        raise HTTPException(
            status_code=429,
            detail=f"刚跑过，请 {int(e.left) + 1} 秒后再试（每次增量都会请求上游）",
        ) from None
    except Exception as e:  # noqa: BLE001 - 失败原因给页面
        return ApiResponse(data={"ok": False, "reason": f"{type(e).__name__}: {str(e)[:160]}"})
    return ApiResponse(data=out)
