"""周报叙事层回归 — 数字回查 / 标注 / 政策过滤 / 叙事降级（零网络零 LLM）"""

import sys, os
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from datetime import date

import pytest

from backend.services import weekly_store as wst
from backend.services import weekly_report_service as wrs


def _result(week_end, html="<html>x</html>", errors=None, narr=None):
    return {"week_end": week_end, "html": html, "errors": errors or [],
            "facts": {"week_end": week_end, "pool": {"count": 5, "unavailable": 0}},
            "pool_count": 5, "pool_unavailable": 0, "narrative": narr}


class TestStore:
    def test_no_status_before_first_run(self):
        assert wst.read_status() is None
        assert wst.list_reports() == []
        assert wst.read_report("2026-11-29") is None

    def test_save_then_read_roundtrip(self):
        st = wst.save_run(_result("2026-11-29"))
        assert st["ok"] is True and st["has_report"] is True
        assert wst.read_report("2026-11-29") == "<html>x</html>"
        assert [r["week_end"] for r in wst.list_reports()] == ["2026-11-29"]
        again = wst.read_status()
        assert again["week_end"] == "2026-11-29"
        assert again["ran_at"]

    def test_failed_run_keeps_last_good_report(self):
        """失败的一次不能把上一份好报告覆盖掉"""
        wst.save_run(_result("2026-11-29", html="<html>good</html>"))
        st = wst.save_run({"week_end": "2026-11-29", "html": "",
                                   "errors": ["collect: TimeoutError"]})
        assert st["ok"] is False and st["has_report"] is False
        assert st["errors"] == ["collect: TimeoutError"]
        assert wst.read_report("2026-11-29") == "<html>good</html>"

    def test_partial_failure_recorded(self):
        st = wst.save_run(_result("2026-11-29", errors=["narrate: boom"]))
        assert st["has_report"] is True and st["ok"] is False
        assert st["errors"] == ["narrate: boom"]

    def test_newer_run_overwrites_same_week(self):
        wst.save_run(_result("2026-11-29", html="<html>v1</html>"))
        wst.save_run(_result("2026-11-29", html="<html>v2</html>"))
        assert wst.read_report("2026-11-29") == "<html>v2</html>"
        assert len(wst.list_reports()) == 1

    def test_path_traversal_rejected(self):
        assert wst.is_valid_week("2026-11-29") is True
        for bad in ("../../etc/passwd", "2026-11-29/../x", "", None, "20261129", "abc"):
            assert wst.is_valid_week(bad) is False, bad
            assert wst.read_report(bad) is None

    def test_invalid_week_never_writes_a_file(self, tmp_path):
        st = wst.save_run(_result("../../evil", html="<html>x</html>"))
        assert st["has_report"] is False
        assert wst.list_reports() == []

    def test_prunes_oldest_beyond_cap(self, monkeypatch):
        monkeypatch.setattr(wst, "_MAX_REPORTS", 3)
        for d in ("2026-11-01", "2026-11-08", "2026-11-15", "2026-11-22"):
            wst.save_run(_result(d))
        weeks = [r["week_end"] for r in wst.list_reports()]
        assert weeks == ["2026-11-22", "2026-11-15", "2026-11-08"]

    def test_store_never_raises(self, monkeypatch):
        def _boom():
            raise OSError("disk full")
        monkeypatch.setattr(wst.os, "makedirs", _boom)
        st = wst.save_run(_result("2026-11-29"))
        assert st["ok"] is False and st["errors"][0].startswith("store:")

    def test_list_mtime_is_beijing_even_when_process_tz_is_utc(self):
        """镜像无 tzdata 时进程本地时区是 UTC，列表时间不能跟着早 8 小时（NAS 实测）"""
        import os
        import time as _time
        from datetime import datetime, timedelta, timezone

        if not hasattr(_time, "tzset"):
            pytest.skip("需要 tzset 才能模拟容器的 UTC 进程时区")
        wst.save_run(_result("2026-11-29"))
        path = os.path.join(wst._base_dir(), "weekly_report_2026-11-29.html")
        ts = datetime(2026, 12, 5, 22, 25, 56,
                      tzinfo=timezone(timedelta(hours=8))).timestamp()
        os.utime(path, (ts, ts))
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "UTC"
        _time.tzset()
        try:
            assert _time.localtime(ts).tm_hour == 14     # 前提：进程此刻是 UTC
            assert wst.list_reports()[0]["mtime"] == "2026-12-05 22:25:56"
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            _time.tzset()


class TestFiling:
    """归档键与池内榜单的纯函数口径"""

    def test_filed_week_end_is_that_weeks_sunday(self):
        from datetime import timedelta

        monday = date(2026, 12, 7)
        for i in range(7):
            assert wrs.filed_week_end(monday + timedelta(days=i)) == date(2026, 12, 13)

    def test_pool_ranking_drops_funds_without_weekly_pct(self):
        rows = [{"code": "a", "weekly_pct": 3.0}, {"code": "b", "weekly_pct": 2.0},
                {"code": "c", "weekly_pct": 1.0}, {"code": "x", "weekly_pct": None}]
        top, bottom = wrs.pool_ranking(rows, n=2)
        assert [r["code"] for r in top] == ["a", "b"]
        assert [r["code"] for r in bottom] == ["c", "b"]   # "x" 不再以"—"垫底

    def test_pool_ranking_all_missing_is_empty(self):
        assert wrs.pool_ranking([{"code": "x", "weekly_pct": None}]) == ([], [])
        assert wrs.pool_ranking([]) == ([], [])


class TestConfig:
    @pytest.mark.asyncio
    async def test_defaults_are_off(self, db_session):
        """升级后不能自己开始发请求 / 调 LLM"""
        cfg = await wrs.get_weekly_config(db_session)
        assert cfg == {"enabled": False, "time": "09:00", "policy": False,
                      "narrate": False, "calendar": False, "save": False,
                      "day": "sat"}

    @pytest.mark.asyncio
    async def test_save_roundtrip_and_partial_update(self, db_session):
        await wrs.save_weekly_config(db_session, {"enabled": True, "time": "10:30",
                                                   "narrate": True})
        cfg = await wrs.get_weekly_config(db_session)
        assert cfg["enabled"] is True and cfg["time"] == "10:30"
        assert cfg["narrate"] is True
        assert cfg["policy"] is False      # 没传的键保持原值
        # 只改一个键，其它不动
        cfg = await wrs.save_weekly_config(db_session, {"enabled": False})
        assert cfg["enabled"] is False and cfg["time"] == "10:30"
        assert cfg["narrate"] is True

    @pytest.mark.asyncio
    async def test_bad_input_cannot_break_scheduler(self, db_session):
        """手改配置 / 糟糕请求体都不能存进让调度器崩的值"""
        cfg = await wrs.save_weekly_config(db_session, {
            "time": "99:99", "enabled": "yes", "narrate": 1, "unknown": True})
        assert cfg["time"] == "09:00"       # 非法时间回落默认
        assert cfg["enabled"] is False      # 非 bool 不写入
        assert cfg["narrate"] is False

    def test_parse_time(self):
        assert wrs.parse_weekly_time("09:00") == (9, 0)
        assert wrs.parse_weekly_time("23:59") == (23, 59)
        assert wrs.parse_weekly_time("0:05") == (0, 5)
        assert wrs.parse_weekly_time("") == (9, 0)
        assert wrs.parse_weekly_time(None) == (9, 0)
        assert wrs.parse_weekly_time("25:00") == (9, 0)
        assert wrs.parse_weekly_time("9:60") == (9, 0)
        assert wrs.parse_weekly_time("abc") == (9, 0)
        assert wrs.parse_weekly_time("09:00:00") == (9, 0)   # 多一段 -> 默认


class TestScheduler:
    """Drive the real register path: only the session factory is swapped for
    the test DB (the scheduler imports get_weekly_config inside the function,
    so patching the service attribute would be bypassed)."""

    def _sched(self):
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        return AsyncIOScheduler(timezone="Asia/Shanghai")

    @staticmethod
    def _factory(db):
        class _S:
            async def __aenter__(self_inner):
                return db

            async def __aexit__(self_inner, *a):
                return False
        return _S

    @pytest.mark.asyncio
    async def test_disabled_registers_nothing(self, db_session, monkeypatch):
        import backend.database as db_mod
        from backend.scheduler import task_scheduler as ts_mod

        monkeypatch.setattr(db_mod, "async_session_factory", self._factory(db_session))
        sched = ts_mod.TaskScheduler.__new__(ts_mod.TaskScheduler)
        sched._scheduler = self._sched()
        await sched._register_weekly_report()
        assert sched._scheduler.get_job("weekly_report") is None

    @pytest.mark.asyncio
    async def test_enabled_registers_saturday_at_configured_time(self, db_session, monkeypatch):
        import backend.database as db_mod
        from backend.scheduler import task_scheduler as ts_mod

        await wrs.save_weekly_config(db_session, {"enabled": True, "time": "10:30"})
        monkeypatch.setattr(db_mod, "async_session_factory", self._factory(db_session))
        sched = ts_mod.TaskScheduler.__new__(ts_mod.TaskScheduler)
        sched._scheduler = self._sched()
        await sched._register_weekly_report()

        job = sched._scheduler.get_job("weekly_report")
        assert job is not None
        fields = {f.name: str(f) for f in job.trigger.fields}
        assert fields["day_of_week"] == "sat"
        assert fields["hour"] == "10" and fields["minute"] == "30"
        assert str(job.trigger.timezone) == "Asia/Shanghai"

        # turn the switch off -> job removed (idempotent)
        await wrs.save_weekly_config(db_session, {"enabled": False})
        await sched._register_weekly_report()
        assert sched._scheduler.get_job("weekly_report") is None

    @pytest.mark.asyncio
    async def test_bad_time_in_db_falls_back_to_default(self, db_session, monkeypatch):
        """A hand-edited config value must not stop the job from registering."""
        from sqlalchemy import text

        import backend.database as db_mod
        from backend.scheduler import task_scheduler as ts_mod

        await wrs.save_weekly_config(db_session, {"enabled": True})
        await db_session.execute(text(
            "UPDATE system_config SET config_value='garbage' "
            "WHERE config_key='weekly_report_time'"))
        await db_session.commit()
        monkeypatch.setattr(db_mod, "async_session_factory", self._factory(db_session))
        sched = ts_mod.TaskScheduler.__new__(ts_mod.TaskScheduler)
        sched._scheduler = self._sched()
        await sched._register_weekly_report()
        job = sched._scheduler.get_job("weekly_report")
        assert job is not None
        assert {f.name: str(f) for f in job.trigger.fields}["hour"] == "9"

    @pytest.mark.asyncio
    async def test_scheduled_run_persists_report_and_status(self, db_session, monkeypatch):
        """跑真正的定时任务函数体。2026-12-12 线上：落盘那行 TypeError，报告
        渲染完就被丢掉——此前没有任何用例执行到这一行。"""
        import backend.database as db_mod
        from backend.scheduler import task_scheduler as ts_mod

        seen = {}

        async def _job(db, with_policy, with_narrate, with_calendar, do_save, end=None):
            seen["end"] = end
            # 与真实 run_weekly_job 一致：不传 end 也能跑，保证用例走到落盘那行
            return _result((end or date.today()).isoformat())
        monkeypatch.setattr(wrs, "run_weekly_job", _job)
        monkeypatch.setattr(db_mod, "async_session_factory", self._factory(db_session))
        sched = ts_mod.TaskScheduler.__new__(ts_mod.TaskScheduler)
        await sched._run_weekly_report()

        assert seen["end"].weekday() == 6            # 与「立即生成」同一个归档键
        st = wst.read_status()
        assert st["has_report"] is True and st["ok"] is True
        assert wst.read_report(seen["end"].isoformat()) == "<html>x</html>"

    @pytest.mark.asyncio
    async def test_scheduled_run_failure_is_logged_not_raised(self, db_session, monkeypatch):
        """任务体抛异常要进 error_logs（告警铃能看见），不能只留在容器日志里"""
        import backend.database as db_mod
        import backend.services.error_log_service as err_mod
        from backend.scheduler import task_scheduler as ts_mod

        async def _job(*a, **k):
            raise RuntimeError("boom")
        monkeypatch.setattr(wrs, "run_weekly_job", _job)
        monkeypatch.setattr(db_mod, "async_session_factory", self._factory(db_session))
        logged = []
        monkeypatch.setattr(err_mod, "log_source_failure", lambda **kw: logged.append(kw))
        sched = ts_mod.TaskScheduler.__new__(ts_mod.TaskScheduler)
        await sched._run_weekly_report()

        assert logged and logged[0]["module"] == "scheduler.weekly_report"
        assert "RuntimeError" in logged[0]["message"]
        assert wst.read_status() is None

    def test_reload_jobs_spares_weekly_report(self):
        """调度表的任何 CRUD 不得误删周报任务"""
        from backend.scheduler.task_scheduler import TaskScheduler
        assert "weekly_report" in TaskScheduler._FIXED_JOB_IDS


class TestRoutes:
    def _client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from backend.routers.weekly_report import router
        app = FastAPI()
        app.include_router(router, prefix="/weekly-report")
        return TestClient(app)

    def test_static_paths_not_swallowed_by_week_param(self, db_session, monkeypatch):
        """`/status` `/config` `/reports` 先于 `/reports/{week}` 匹配"""
        async def _cfg(_db):
            return {"enabled": False, "time": "09:00"}
        monkeypatch.setattr(wrs, "get_weekly_config", _cfg)
        c = self._client()
        assert c.get("/weekly-report/status").status_code == 200
        assert c.get("/weekly-report/config").status_code == 200
        assert c.get("/weekly-report/reports").status_code == 200
        assert c.get("/weekly-report/reports/2026-11-29").status_code == 404
        assert c.get("/weekly-report/reports/../../etc/passwd").status_code in (400, 404)

    def test_stored_report_served_without_upstream(self, monkeypatch):
        wst.save_run(_result("2026-11-29", html="<html>stored</html>"))

        async def _must_not_run(*a, **k):
            raise AssertionError("opening a stored report must not collect")
        monkeypatch.setattr(wrs, "collect_facts", _must_not_run)
        c = self._client()
        r = c.get("/weekly-report/reports/2026-11-29")
        assert r.status_code == 200 and r.text == "<html>stored</html>"
        assert "text/html" in r.headers["content-type"]
        body = c.get("/weekly-report/reports").json()["data"]
        assert body[0]["week_end"] == "2026-11-29"

    def test_status_before_any_run(self):
        body = self._client().get("/weekly-report/status").json()["data"]
        assert body["last_run"] is None
        assert body["stored_reports"] == 0 and body["latest_week"] is None

    def test_status_reports_last_run(self):
        wst.save_run(_result("2026-11-29", errors=["narrate: boom"]))
        body = self._client().get("/weekly-report/status").json()["data"]
        assert body["last_run"]["week_end"] == "2026-11-29"
        assert body["last_run"]["ok"] is False
        assert body["latest_week"] == "2026-11-29" and body["stored_reports"] == 1

    @pytest.mark.asyncio
    async def test_put_config_re_registers_job(self, db_session, monkeypatch):
        import backend.scheduler.task_scheduler as ts_mod
        calls = []

        async def _reg(self):
            calls.append(1)
        monkeypatch.setattr(ts_mod.TaskScheduler, "register_weekly_report_now", _reg)
        from backend.routers.weekly_report import update_weekly_report_config
        cfg = await update_weekly_report_config({"enabled": True, "calendar": True}, db=db_session)
        assert cfg.data["enabled"] is True and cfg.data["calendar"] is True
        assert cfg.data["narrate"] is False
        assert calls == [1]

    @pytest.mark.asyncio
    async def test_run_now_uses_saved_switches(self, db_session, monkeypatch):
        seen = {}

        async def _job(db, with_policy, with_narrate, with_calendar, do_save, end=None):
            seen.update(policy=with_policy, narrate=with_narrate,
                     calendar=with_calendar, save=do_save, end=end)
            return _result(end.isoformat(), errors=["narrate: boom"])
        monkeypatch.setattr(wrs, "run_weekly_job", _job)
        await wrs.save_weekly_config(db_session, {"enabled": False, "policy": True,
                                                   "save": True})
        from backend.routers.weekly_report import run_weekly_report_now
        resp = await run_weekly_report_now(db=db_session)
        assert seen["policy"] is True and seen["save"] is True
        assert seen["narrate"] is False and seen["calendar"] is False
        d = resp.data
        assert d["has_report"] is True and d["errors"] == ["narrate: boom"]
        assert d["switches"] == {"policy": True, "narrate": False,
                                   "calendar": False, "save": True}
        # end 是本周周日：周中手动生成也归到本周
        assert seen["end"].weekday() == 6
        assert wst.read_report(seen["end"].isoformat()) == "<html>x</html>"
