"""宽基 ETF 量能：接口与调度分支回归（零网络）

接口函数直接调用（与 test_etf_scan_states 同写法）；调度分支照
test_p4_brief_skills.TestSchedulerBrief 的替身写法：只换会话工厂与交易日闸门。
"""

import sys, os

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import HTTPException
from pydantic import ValidationError

from backend.models.push_channel import PushChannel
from backend.models.schedule import Schedule
from backend.push.feishu import FeishuPush
from backend.routers import etf_volume as api
from backend.schemas.schedule import ScheduleCreate, ScheduleUpdate
from backend.scheduler.task_scheduler import TaskScheduler
from backend.services import etf_volume_service as v

YI = 1e8


@pytest.fixture(autouse=True)
def _state():
    v._last_preview_at = 0.0
    assert not v._run_lock.locked()
    yield
    v._last_preview_at = 0.0


async def _no_upstream(monkeypatch):
    """行情 / 日线全部打桩：默认 12 只里只给前 2 只数据"""
    seen = []

    async def _q(codes, at):
        seen.append(list(codes))
        return {"510300": {"name": "沪深300ETF", "pct": -0.64, "amount": 44.45 * YI, "when": None, "date": ""},
                "159915": {"name": "创业板ETF", "pct": -0.72, "amount": 144.53 * YI, "when": None, "date": ""}}, "腾讯"

    async def _d(codes, day):
        return {}, ""
    monkeypatch.setattr(v, "fetch_quotes", _q)
    monkeypatch.setattr(v, "fetch_daily", _d)
    return seen


async def _channel(db, name="飞书A"):
    db.add(PushChannel(name=name, channel_type="feishu",
                       webhook_url="https://open.feishu.cn/hook/a", enabled=True))
    await db.commit()


def _stub_push(monkeypatch):
    sent = []

    async def _send(self, content, title=None):
        sent.append((title, content))
        return True
    monkeypatch.setattr(FeishuPush, "send", _send)
    return sent


def test_router_is_registered():
    from backend.routers import router

    paths = {getattr(r, "path", "") for r in router.routes}
    assert {"/etf-volume/config", "/etf-volume/preview", "/etf-volume/run",
            "/etf-volume/latest", "/etf-volume/resolve", "/etf-volume/schedules"} <= paths


class TestScheduleSchema:
    def test_new_task_type_accepted(self):
        body = ScheduleCreate(name="量能", task_type="etf_volume_brief", time_point="14:00")
        assert body.task_type == "etf_volume_brief" and body.enabled is True
        assert ScheduleUpdate(task_type="etf_volume_brief").task_type == "etf_volume_brief"
        with pytest.raises(ValidationError):
            ScheduleCreate(name="x", task_type="etf_volume")     # 拼错的任务类型进不来


class TestConfigRoutes:
    async def test_get_returns_default(self, db_session):
        resp = await api.get_config(db=db_session)
        assert resp.code == 0 and len(resp.data["watchlist"]) == 12
        assert (resp.data["high_x"], resp.data["low_x"]) == (1.5, 0.6)

    async def test_put_saves(self, db_session):
        resp = await api.update_config({"watchlist": ["510300"], "low_x": 0.5}, db=db_session)
        assert resp.data["watchlist"] == [{"code": "510300", "name": "", "group": "沪深300"}]
        assert resp.data["low_x"] == 0.5

    async def test_put_invalid_is_400_with_reason(self, db_session):
        for bad in ({"watchlist": ["abc"]}, {"watchlist": []}, {"high_x": 0.5}, "junk"):
            with pytest.raises(HTTPException) as e:
                await api.update_config(bad, db=db_session)
            assert e.value.status_code == 400 and e.value.detail
        assert len((await api.get_config(db=db_session)).data["watchlist"]) == 12   # 没落下半截


class TestResolveRoute:
    async def test_resolve(self, db_session, monkeypatch):
        async def _tx(codes):
            return {"510300": {"name": "沪深300ETF", "price": "4.0", "pct": "0.1",
                               "amount": 1.0, "fund_type": "etf"}}
        async def _detail(code):
            return {"name": "沪深300ETF华泰柏瑞"}
        monkeypatch.setattr(v, "_tencent_rows", _tx)
        monkeypatch.setattr(v, "_xq_detail", _detail)
        resp = await api.resolve("510300", db=db_session)
        assert resp.data["name"] == "沪深300ETF华泰柏瑞" and resp.data["group"] == "沪深300"

    async def test_bad_or_unknown_code_is_400(self, db_session, monkeypatch):
        async def _tx(codes):
            return {}
        async def _detail(code):
            return {}
        monkeypatch.setattr(v, "_tencent_rows", _tx)
        monkeypatch.setattr(v, "_xq_detail", _detail)
        for code in ("51030", "999999"):
            with pytest.raises(HTTPException) as e:
                await api.resolve(code, db=db_session)
            assert e.value.status_code == 400


class TestLatestAndPreview:
    async def test_latest_before_any_run(self, db_session):
        resp = await api.latest(db=db_session)
        assert resp.data == {"snapshot": None, "updated_at": None, "preview_cooldown_left": 0.0}

    async def test_preview_stores_latest_without_pushing(self, db_session, monkeypatch):
        seen = await _no_upstream(monkeypatch)
        sent = _stub_push(monkeypatch)
        out = await api.preview(db=db_session)
        assert seen == [[w["code"] for w in v.DEFAULT_WATCHLIST]] and sent == []
        assert out.data["pushed"] is None and out.data["total"]["count"] == 2
        assert len(out.data["missing"]["no_quote"]) == 10
        resp = await api.latest(db=db_session)
        assert resp.data["snapshot"]["card"] == out.data["card"]
        assert 50 < resp.data["preview_cooldown_left"] <= 60

    async def test_preview_cooldown_is_429(self, db_session, monkeypatch):
        await _no_upstream(monkeypatch)
        await api.preview(db=db_session)
        with pytest.raises(HTTPException) as e:
            await api.preview(db=db_session)
        assert e.value.status_code == 429 and "秒后再试" in e.value.detail

    async def test_preview_while_busy_is_409(self, db_session):
        assert v._run_lock.acquire(blocking=False)
        try:
            with pytest.raises(HTTPException) as e:
                await api.preview(db=db_session)
            assert e.value.status_code == 409
        finally:
            v._run_lock.release()


class TestRunRoute:
    async def test_run_without_channel_is_400(self, db_session, monkeypatch):
        await _no_upstream(monkeypatch)
        with pytest.raises(HTTPException) as e:
            await api.run({}, db=db_session)
        assert e.value.status_code == 400 and "飞书渠道" in e.value.detail

    async def test_run_pushes_to_default_channel(self, db_session, monkeypatch):
        seen = await _no_upstream(monkeypatch)
        await _channel(db_session)
        sent = _stub_push(monkeypatch)
        out = await api.run(None, db=db_session)                 # 不带请求体也行
        assert out.data["pushed"] is True and out.data["push_channel"] == "飞书A"
        assert sent == [(out.data["title"], out.data["card"])]
        assert out.data["push_skipped"] == "" and len(seen) == 1

    async def test_run_right_after_preview_does_not_recompute(self, db_session, monkeypatch):
        seen = await _no_upstream(monkeypatch)
        await _channel(db_session)
        sent = _stub_push(monkeypatch)
        previewed = await api.preview(db=db_session)
        out = await api.run({"channel_id": None}, db=db_session)
        assert out.data["reused"] is True and len(seen) == 1
        assert sent == [(previewed.data["title"], previewed.data["card"])]

    async def test_run_with_a_dead_channel_is_400(self, db_session, monkeypatch):
        await _no_upstream(monkeypatch)
        await _channel(db_session, name="停用的")
        db_session.add(PushChannel(name="停用的", channel_type="feishu", webhook_url="",
                                   enabled=False))
        await db_session.commit()
        from sqlalchemy import select
        dead = (await db_session.execute(
            select(PushChannel).where(PushChannel.enabled.is_(False)))).scalars().first()
        with pytest.raises(HTTPException) as e:
            await api.run({"channel_id": dead.id}, db=db_session)
        assert e.value.status_code == 400 and "飞书渠道" in e.value.detail


class TestSchedulesRoute:
    async def test_lists_only_this_task_type(self, db_session):
        db_session.add(Schedule(name="收盘分析", task_type="analysis_push", time_point="15:30", enabled=True))
        db_session.add(Schedule(name="量能", task_type="etf_volume_brief", time_point="14:00", enabled=False))
        await db_session.commit()
        resp = await api.schedules(db=db_session)
        assert [s["name"] for s in resp.data] == ["量能"]
        assert resp.data[0]["time_point"] == "14:00" and resp.data[0]["enabled"] is False
        assert resp.data[0]["next_run"] is None and resp.data[0]["last_run_at"] is None


class _SessionCm:
    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc):
        return False


class TestSchedulerBranch:
    async def test_branch_runs_volume_only_never_analysis(self, db_session, monkeypatch):
        """量能任务不触发全量分析（防连打行情源）；交易日闸门与 last_run_at 照常"""
        sched = Schedule(name="量能", task_type="etf_volume_brief", time_point="14:00", enabled=True)
        db_session.add(sched)
        await db_session.commit()
        calls = {"volume": 0, "analysis": 0}

        async def _trading_day(session, d):
            return True

        async def _volume(self, session, s):
            calls["volume"] += 1

        class _NoAnalysis:
            def __init__(self, *a, **k):
                pass

            async def _run_analysis_locked(self, *a, **k):
                calls["analysis"] += 1
                return []

        import backend.data_sources.trading_calendar as cal
        import backend.services.analysis_service as an_svc
        from backend.scheduler import task_scheduler as ts_mod
        monkeypatch.setattr(cal, "is_a_share_trading_day_async", _trading_day)
        monkeypatch.setattr(ts_mod, "async_session_factory", lambda: _SessionCm(db_session))
        monkeypatch.setattr(an_svc, "AnalysisService", _NoAnalysis)
        monkeypatch.setattr(TaskScheduler, "_run_etf_volume_brief", _volume)

        await TaskScheduler()._execute_task_once(sched.id)
        assert calls == {"volume": 1, "analysis": 0}
        await db_session.refresh(sched)
        assert sched.last_run_at is not None

    async def test_non_trading_day_skips(self, db_session, monkeypatch):
        sched = Schedule(name="量能", task_type="etf_volume_brief", time_point="14:00", enabled=True)
        db_session.add(sched)
        await db_session.commit()

        async def _no(session, d):
            return False

        async def _volume(self, session, s):
            raise AssertionError("非交易日不该跑")
        import backend.data_sources.trading_calendar as cal
        from backend.scheduler import task_scheduler as ts_mod
        monkeypatch.setattr(cal, "is_a_share_trading_day_async", _no)
        monkeypatch.setattr(ts_mod, "async_session_factory", lambda: _SessionCm(db_session))
        monkeypatch.setattr(TaskScheduler, "_run_etf_volume_brief", _volume)
        await TaskScheduler()._execute_task_once(sched.id)

    async def test_pushes_to_its_own_channel_only(self, db_session, monkeypatch):
        ch = PushChannel(name="飞书A", channel_type="feishu",
                         webhook_url="https://open.feishu.cn/hook/a", enabled=True)
        db_session.add(ch)
        await db_session.commit()
        sched = Schedule(name="量能", task_type="etf_volume_brief", time_point="14:00",
                         channel_id=ch.id, enabled=True)
        db_session.add(sched)
        await db_session.commit()
        seen = {}

        async def _snap(session, **kw):
            seen.update(kw)
            return {"pushed": True}
        monkeypatch.setattr(v, "run_snapshot", _snap)
        await TaskScheduler()._run_etf_volume_brief(db_session, sched)
        assert seen == {"push": True, "channel_id": ch.id, "allow_default_channel": False}

    async def test_no_channel_skips_without_computing(self, db_session, monkeypatch):
        sched = Schedule(name="量能", task_type="etf_volume_brief", channel_id=None, enabled=True)
        db_session.add(sched)
        await db_session.commit()

        async def _snap(*a, **k):
            raise AssertionError("没配渠道就不该去打行情源")
        monkeypatch.setattr(v, "run_snapshot", _snap)
        await TaskScheduler()._run_etf_volume_brief(db_session, sched)      # 不抛

    async def test_failure_is_swallowed_and_logged(self, db_session, monkeypatch):
        sched = Schedule(name="量能", task_type="etf_volume_brief", channel_id=1, enabled=True)
        db_session.add(sched)
        await db_session.commit()
        seen = []

        async def _boom(*a, **k):
            raise RuntimeError("boom")
        monkeypatch.setattr(v, "run_snapshot", _boom)
        monkeypatch.setattr("backend.services.error_log_service.log_source_failure",
                            lambda **kw: seen.append(kw))
        await TaskScheduler()._run_etf_volume_brief(db_session, sched)      # 不上抛 → 不触发整任务重试
        assert seen[0]["module"] == f"scheduler.etf_volume_brief.{sched.id}"
        assert "RuntimeError: boom" in seen[0]["message"]

    async def test_not_pushed_is_logged_with_reason(self, db_session, monkeypatch):
        sched = Schedule(name="量能", task_type="etf_volume_brief", channel_id=1, enabled=True)
        db_session.add(sched)
        await db_session.commit()
        seen = []

        async def _snap(*a, **k):
            return {"pushed": False, "push_skipped": "飞书推送失败（详见错误日志）"}
        monkeypatch.setattr(v, "run_snapshot", _snap)
        monkeypatch.setattr("backend.services.error_log_service.log_source_failure",
                            lambda **kw: seen.append(kw))
        await TaskScheduler()._run_etf_volume_brief(db_session, sched)
        assert seen[0]["module"] == f"scheduler.etf_volume_brief.push.{sched.id}"
        assert "飞书推送失败" in seen[0]["message"] and seen[0]["category"] == "push"
