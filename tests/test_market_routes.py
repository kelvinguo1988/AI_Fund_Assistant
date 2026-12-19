"""龙虎榜 / 全市场趋势接口回归 — 参数校验、冷却、导入后台任务（零网络）

接口函数直接调用（与 test_etf_volume_routes 同写法）；服务层全部打桩。
"""

import asyncio
import os
import sys

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.routers import dragon_tiger as lhb_api
from backend.routers import market_breadth as breadth_api
from backend.services import dragon_tiger_service as lhb
from backend.services import market_breadth_service as breadth


@pytest.fixture(autouse=True)
def _reset():
    lhb._last_refresh_at = 0.0
    breadth._last_refresh_at = 0.0
    breadth_api._background = None
    yield
    lhb._last_refresh_at = 0.0
    breadth._last_refresh_at = 0.0
    breadth_api._background = None


def test_routes_are_registered():
    from backend.routers import router

    paths = {getattr(r, "path", "") for r in router.routes}
    assert {"/market/dragon-tiger", "/market/dragon-tiger/refresh",
            "/market/dragon-tiger/stock",
            "/market/breadth", "/market/breadth/status",
            "/market/breadth/import", "/market/breadth/refresh"} <= paths


class TestDragonTigerRoutes:
    async def test_get_reads_series_without_refresh(self, db_session, monkeypatch):
        seen = {}

        async def _series(db, days):
            seen["days"] = days
            return {"latest": None, "series": [], "disclaimer": "d"}
        monkeypatch.setattr(lhb, "get_series", _series)

        async def _boom(*a, **k):
            raise AssertionError("refresh=false 不该打上游")
        monkeypatch.setattr(lhb, "refresh", _boom)

        resp = await lhb_api.get_dragon_tiger(days=20, refresh=False, db=db_session)
        assert resp.data["disclaimer"] == "d" and seen["days"] == 20

    async def test_get_with_refresh(self, db_session, monkeypatch):
        calls = []

        async def _refresh(db, **kw):
            calls.append(kw)
            return {"updated": [], "failed": [], "skipped": "", "hithink_available": True}
        monkeypatch.setattr(lhb, "refresh", _refresh)

        async def _series(db, days):
            return {"latest": None, "series": []}
        monkeypatch.setattr(lhb, "get_series", _series)

        await lhb_api.get_dragon_tiger(days=5, refresh=True, db=db_session)
        assert calls == [{"force": True}]

    async def test_refresh_cooldown_is_429(self, db_session, monkeypatch):
        async def _refresh(db, **kw):
            raise lhb.CooldownError(42.0)
        monkeypatch.setattr(lhb, "refresh", _refresh)
        for fn in (lambda: lhb_api.refresh_dragon_tiger(db=db_session),
                   lambda: lhb_api.get_dragon_tiger(days=5, refresh=True, db=db_session)):
            with pytest.raises(HTTPException) as e:
                await fn()
            assert e.value.status_code == 429 and "43 秒后再试" in e.value.detail

    async def test_refresh_returns_summary(self, db_session, monkeypatch):
        async def _refresh(db, **kw):
            return {"updated": ["2026-12-18"], "failed": [], "skipped": "",
                    "hithink_available": True, "days": {"big": "payload"}}
        monkeypatch.setattr(lhb, "refresh", _refresh)
        resp = await lhb_api.refresh_dragon_tiger(db=db_session)
        assert resp.data == {"updated": ["2026-12-18"], "failed": [],
                             "skipped": "", "hithink_available": True}

    async def test_stock_requires_code(self, db_session):
        with pytest.raises(HTTPException) as e:
            await lhb_api.get_stock_detail(thscode="  ", day=None, db=db_session)
        assert e.value.status_code == 400

    async def test_stock_bad_date_is_400(self, db_session):
        with pytest.raises(HTTPException) as e:
            await lhb_api.get_stock_detail(thscode="002407.SZ", day="2026/12/18",
                                           db=db_session)
        assert e.value.status_code == 400 and "YYYY-MM-DD" in e.value.detail

    async def test_stock_passes_parsed_date(self, db_session, monkeypatch):
        seen = {}

        async def _detail(db, code, day):
            seen.update(code=code, day=day)
            return {"item": []}
        monkeypatch.setattr(lhb, "get_stock_detail", _detail)
        resp = await lhb_api.get_stock_detail(thscode="002407.SZ", day="2026-12-18",
                                              db=db_session)
        assert resp.data == {"item": []}
        assert seen["day"].isoformat() == "2026-12-18"


class TestBreadthRoutes:
    async def test_get_returns_series_and_latest(self, db_session, monkeypatch):
        rows = [{"trade_date": "2026-12-18", "up_1d_pct": 55.0, "above_ma20_pct": 60.0,
                 "above_ma60_pct": 45.0, "strong_trend_n": 300, "new_high_20": 40,
                 "new_low_20": 10, "liq_top10_share": 38.0, "n_turnover_ge_10y": 200,
                 "n_turnover_ge_1y": 1400}]
        monkeypatch.setattr(breadth, "read_breadth", lambda days: rows)
        monkeypatch.setattr(breadth, "read_indexes", lambda days: [])
        monkeypatch.setattr(breadth, "status", lambda: {"data_date": "2026-12-18",
                                                       "lag_days": 0, "importing": False})
        resp = await breadth_api.get_breadth(days=30, db=db_session)
        assert resp.data["available"] is True and resp.data["latest"]["up_1d_pct"] == 55.0
        assert resp.data["series"] == rows and resp.data["data_date"] == "2026-12-18"

    async def test_get_without_duckdb_is_readable(self, db_session, monkeypatch):
        from backend.services import market_panel

        def _boom(*a, **k):
            raise market_panel.PanelUnavailable("未安装 duckdb")
        monkeypatch.setattr(breadth, "read_breadth", _boom)
        resp = await breadth_api.get_breadth(days=30, db=db_session)
        assert resp.data["available"] is False and "duckdb" in resp.data["reason"]
        assert resp.data["disclaimer"]

    async def test_status_includes_quality(self, monkeypatch):
        monkeypatch.setattr(breadth, "status", lambda: {
            "data_date": "2026-12-18", "lag_days": 0, "importing": False,
            "duckdb_available": True})
        from backend.services import data_quality
        monkeypatch.setattr(data_quality, "run_panel_checks", lambda: [
            {"check": "panel.not_empty", "severity": "error", "ok": False, "detail": "x"}])
        resp = await breadth_api.get_status()
        assert resp.data["available"] is True
        assert resp.data["errors"][0]["check"] == "panel.not_empty"

    async def test_import_conflict_when_running(self, db_session, monkeypatch):
        from backend.services import market_panel
        monkeypatch.setattr(market_panel, "is_running", lambda: True)
        with pytest.raises(HTTPException) as e:
            await breadth_api.start_import(db=db_session)
        assert e.value.status_code == 409

    async def test_import_starts_background_task(self, db_session, monkeypatch):
        from backend.services import market_panel
        monkeypatch.setattr(market_panel, "is_running", lambda: False)
        ran = []

        async def _full(db):
            ran.append(True)
            return {"ok": True}
        monkeypatch.setattr(breadth, "full_import", _full)
        resp = await breadth_api.start_import(db=db_session)
        assert resp.data["started"] is True
        await asyncio.sleep(0)                      # 让后台任务跑起来
        assert ran == [True]

    async def test_refresh_cooldown_is_429(self, db_session, monkeypatch):
        async def _refresh(db, **kw):
            raise breadth.CooldownError(30.0)
        monkeypatch.setattr(breadth, "refresh", _refresh)
        with pytest.raises(HTTPException) as e:
            await breadth_api.refresh(db=db_session)
        assert e.value.status_code == 429 and "31 秒后再试" in e.value.detail

    async def test_refresh_failure_is_reported_not_raised(self, db_session, monkeypatch):
        async def _refresh(db, **kw):
            raise RuntimeError("下载失败")
        monkeypatch.setattr(breadth, "refresh", _refresh)
        resp = await breadth_api.refresh(db=db_session)
        assert resp.data["ok"] is False and "下载失败" in resp.data["reason"]
