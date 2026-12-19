"""龙虎榜机构与游资观察（2026-12-19）

- `GET  /dragon-tiger?days=20`   日度序列与最新一天的明细（零上游请求，读 KV）
- `POST /dragon-tiger/refresh`   手动补数（冷却 60 秒，最多 2 个请求/交易日）
- `GET  /dragon-tiger/stock`     个股机构买卖明细（按需 1 个请求，当天缓存）

数据只在被访问时才取：18:00 之后第一次访问会补当天，每次按「最近 10 个交易日
里缺哪天补哪天」做，几天没人打开页面也不会留缺口。
"""

import logging
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_db
from backend.schemas.common import ApiResponse

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("")
async def get_dragon_tiger(
    days: int = Query(20, ge=1, le=250),
    refresh: bool = Query(False, description="先补数再返回（受 60 秒冷却）"),
    db: AsyncSession = Depends(get_db),
):
    """日度序列与最新一天明细。refresh=true 时会打上游（每交易日 2 个请求）。"""
    from backend.services import dragon_tiger_service as svc

    if refresh:
        try:
            await svc.refresh(db, force=True)
        except svc.CooldownError as e:
            raise HTTPException(
                status_code=429,
                detail=f"刚补过，请 {int(e.left) + 1} 秒后再试（每次补数都会请求上游）",
            ) from None
    return ApiResponse(data=await svc.get_series(db, days))


@router.post("/refresh")
async def refresh_dragon_tiger(db: AsyncSession = Depends(get_db)):
    """手动补数：只请求缺的日期，冷却 60 秒"""
    from backend.services import dragon_tiger_service as svc

    try:
        out = await svc.refresh(db, force=True)
    except svc.CooldownError as e:
        raise HTTPException(
            status_code=429,
            detail=f"刚补过，请 {int(e.left) + 1} 秒后再试（每次补数都会请求上游）",
        ) from None
    return ApiResponse(data={
        "updated": out.get("updated") or [],
        "failed": out.get("failed") or [],
        "skipped": out.get("skipped") or "",
        "hithink_available": bool(out.get("hithink_available")),
    })


@router.get("/stock")
async def get_stock_detail(
    thscode: str = Query(..., description="完整代码，如 002407.SZ"),
    day: Optional[str] = Query(None, description="交易日 YYYY-MM-DD，省略取最近"),
    db: AsyncSession = Depends(get_db),
):
    """个股机构买卖明细（下钻）：按需 1 个请求，当天缓存"""
    from backend.services import dragon_tiger_service as svc

    parsed: Optional[date] = None
    if day:
        try:
            parsed = date.fromisoformat(day)
        except ValueError:
            raise HTTPException(status_code=400, detail="day 必须是 YYYY-MM-DD") from None
    try:
        return ApiResponse(data=await svc.get_stock_detail(db, thscode, parsed))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
