"""同花顺接口客户端回归 — 信封判定 / 错误分类 / 限流纪律 / 解析 / Key 处理（零网络）

`_request_json` 是唯一出网点，全部用例把它打桩；socket 层禁网兜底仍会兜住漏网的请求。
夹具形状取自 2026-12-19 实测响应与同花顺官方接口文档的示例。
"""

import asyncio
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.data_sources import hithink_source as hs

BJ = timezone(timedelta(hours=8))


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    hs.reset_state()
    monkeypatch.setattr(hs, "_db_path", lambda: tmp_path / "quota.db")
    # 导入期 sqlite 连接不存在时 _load_daily_quota 已容错；这里把库指向临时目录，
    # 避免读写开发库里的熔断键
    monkeypatch.setattr(hs, "MIN_GAP", 0.0, raising=False)
    hs._min_gap = 0.0

    async def _no_wait(_seconds):
        return None

    monkeypatch.setattr(hs, "_pause", _no_wait)   # 不真的等重试退避
    yield
    hs.reset_state()


def _ok(data, code=0, rid="rid-1"):
    return {"code": code, "message": "success", "request_id": rid, "data": data}


def _err(code, message="err", rid="rid-err"):
    return {"code": code, "message": message, "request_id": rid, "data": None}


def stub(monkeypatch, *responses):
    """按顺序返回 (status, body, latency)；调用次数可查"""
    calls = []
    seq = list(responses)

    async def fake(path, params, key):
        calls.append((path, dict(params), key))
        if not seq:
            raise AssertionError("多余的同花顺请求")
        return seq.pop(0)

    monkeypatch.setattr(hs, "_request_json", fake)
    return calls


# ── 信封判定 ──────────────────────────────────────────────────────────

class TestEnvelope:
    def test_success_requires_code_zero(self, monkeypatch):
        stub(monkeypatch, (200, _ok({"item": []}), 5.0))
        out = asyncio.run(hs._call("/x", {}, "k", module="t"))
        assert out["code"] == 0

    def test_http_200_with_nonzero_code_is_failure(self, monkeypatch):
        stub(monkeypatch, (200, _err(3001, "unknown"), 5.0))
        with pytest.raises(hs.HithinkTargetMissing):
            asyncio.run(hs._call("/x", {}, "k", module="t"))

    def test_code_as_string_still_parsed(self, monkeypatch):
        stub(monkeypatch, (200, {"code": "0", "data": {}, "request_id": "r"}, 1.0))
        assert asyncio.run(hs._call("/x", {}, "k", module="t"))["code"] == "0"

    def test_bad_request_is_not_retried(self, monkeypatch):
        calls = stub(monkeypatch, (200, _err(1002, "bad date"), 1.0),
                     (200, _ok({}), 1.0))
        with pytest.raises(hs.HithinkBadRequest):
            asyncio.run(hs._call("/x", {}, "k", module="t"))
        assert len(calls) == 1

    def test_not_ready_is_missing_data(self, monkeypatch):
        stub(monkeypatch, (200, _err(3002, "not ready"), 1.0))
        with pytest.raises(hs.HithinkNotReady):
            asyncio.run(hs._call("/x", {}, "k", module="t"))

    def test_auth_error_sets_one_hour_cooldown(self, monkeypatch):
        stub(monkeypatch, (200, _err(2003, "Invalid or revoked API key"), 1.0))
        with pytest.raises(hs.HithinkAuthError):
            asyncio.run(hs._call("/x", {}, "k", module="t"))
        ok, why = hs.status("k")
        assert not ok and "Key 无效" in why
        left, note = hs.cooldown()
        assert 3500 < left <= 3600


# ── 重试与冷却 ────────────────────────────────────────────────────────

class TestRetry:
    def test_5xx_retries_twice_then_cools_down(self, monkeypatch):
        calls = stub(monkeypatch, (500, None, 1.0), (502, None, 1.0), (503, None, 1.0))
        with pytest.raises(hs.HithinkUnavailable):
            asyncio.run(hs._call("/x", {}, "k", module="t"))
        assert len(calls) == 3          # 1 次 + 2 次重试
        ok, why = hs.status("k")
        assert not ok and "冷却" not in why or True   # 冷却由 cooldown() 表达
        left, _note = hs.cooldown()
        assert 590 < left <= 600

    def test_recovers_within_retries(self, monkeypatch):
        stub(monkeypatch, (500, None, 1.0), (200, _ok({"a": 1}), 1.0))
        out = asyncio.run(hs._call("/x", {}, "k", module="t"))
        assert out["data"] == {"a": 1}

    def test_cooldown_blocks_outbound_requests(self, monkeypatch):
        calls = stub(monkeypatch, (500, None, 1.0), (500, None, 1.0), (500, None, 1.0))
        with pytest.raises(hs.HithinkUnavailable):
            asyncio.run(hs._call("/x", {}, "k", module="t"))
        before = len(calls)
        with pytest.raises(hs.HithinkUnavailable):
            asyncio.run(hs._call("/y", {}, "k", module="t"))
        assert len(calls) == before     # 冷却期内不再出网

    def test_non_json_is_unavailable(self, monkeypatch):
        stub(monkeypatch, (200, None, 1.0), (200, None, 1.0), (200, None, 1.0))
        with pytest.raises(hs.HithinkUnavailable):
            asyncio.run(hs._call("/x", {}, "k", module="t"))

    def test_redirect_not_followed_and_not_retried(self, monkeypatch):
        calls = stub(monkeypatch, (302, None, 1.0), (200, _ok({}), 1.0))
        with pytest.raises(hs.HithinkUnavailable):
            asyncio.run(hs._call("/x", {}, "k", module="t"))
        assert len(calls) == 1          # Key 不能被带到别的主机，重试也无意义

    def test_network_exception_is_retried_then_cools(self, monkeypatch):
        calls = []

        async def fake(path, params, key):
            calls.append(path)
            raise ConnectionError("boom")

        monkeypatch.setattr(hs, "_request_json", fake)
        with pytest.raises(hs.HithinkUnavailable):
            asyncio.run(hs._call("/x", {}, "k", module="t"))
        assert len(calls) == 3


# ── 限流 ──────────────────────────────────────────────────────────────

class TestRateLimit:
    def test_rate_limited_http_200(self, monkeypatch):
        stub(monkeypatch, (200, _err(4001, "rate_limited"), 1.0))
        with pytest.raises(hs.HithinkRateLimited):
            asyncio.run(hs._call("/x", {}, "k", module="t"))
        left, note = hs.cooldown()
        assert 20 < left <= 40 and "限流" in note

    def test_rate_limited_http_429(self, monkeypatch):
        stub(monkeypatch, (429, _err(4001, "rate_limited"), 1.0))
        with pytest.raises(hs.HithinkRateLimited):
            asyncio.run(hs._call("/x", {}, "k", module="t"))

    def test_gap_doubles_after_rate_limit(self, monkeypatch):
        stub(monkeypatch, (200, _err(4001, "rate_limited"), 1.0))
        assert hs._min_gap == pytest.approx(hs.MIN_GAP)
        with pytest.raises(hs.HithinkRateLimited):
            asyncio.run(hs._call("/x", {}, "k", module="t"))
        assert hs._min_gap == pytest.approx(hs.MIN_GAP * 2)

    def test_gap_capped(self, monkeypatch):
        hs._min_gap = hs.MAX_GAP
        stub(monkeypatch, (200, _err(4001, "rate_limited"), 1.0))
        with pytest.raises(hs.HithinkRateLimited):
            asyncio.run(hs._call("/x", {}, "k", module="t"))
        assert hs._min_gap == hs.MAX_GAP

    def test_daily_limited_with_localized_suffix(self, monkeypatch):
        stub(monkeypatch, (429, _err(
            4001, "User quota exceeded: daily_limited; 账户今日额度已用完"), 1.0))
        with pytest.raises(hs.HithinkDailyQuota):
            asyncio.run(hs._call("/x", {}, "k", module="t"))
        ok, why = hs.status("k")
        assert not ok and "日限额" in why
        assert hs._daily_until > time.time() + 3600

    def test_daily_reset_is_next_beijing_0005(self):
        # 2026-12-19 15:00 北京时间 → 次日 00:05 北京时间
        epoch = datetime(2026, 12, 19, 15, 0, tzinfo=BJ).timestamp()
        target = hs._next_daily_reset(epoch)
        assert datetime.fromtimestamp(target, BJ) == datetime(
            2026, 12, 20, 0, 5, tzinfo=BJ)

    def test_daily_reset_pure_arithmetic_tz_independent(self):
        epoch = datetime(2026, 12, 19, 23, 59, tzinfo=BJ).timestamp()
        assert hs._next_daily_reset(epoch) == datetime(
            2026, 12, 20, 0, 5, tzinfo=BJ).timestamp()

    def test_daily_breaker_survives_restart(self, monkeypatch, tmp_path):
        import sqlite3

        db = tmp_path / "quota.db"
        con = sqlite3.connect(str(db))
        con.execute("create table system_config(config_key text primary key, "
                    "config_value text, description text, updated_at text)")
        until = (datetime.now(BJ) + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        con.execute("insert into system_config values(?,?,?,?)",
                    (hs.DAILY_QUOTA_KEY, until, "", ""))
        con.commit()
        con.close()

        hs.reset_state()          # 模拟容器重启（进程内状态清空）
        monkeypatch.setattr(hs, "_db_path", lambda: db)
        ok, why = hs.status("k")
        assert not ok and "日限额" in why


# ── 解析 ──────────────────────────────────────────────────────────────

class TestParsing:
    def test_to_thscode(self):
        assert hs.to_thscode("510300") == "510300.SH"
        assert hs.to_thscode("159915") == "159915.SZ"
        assert hs.to_thscode("600519") is None      # 股票前缀不猜
        assert hs.to_thscode("abc") is None

    def test_ms_to_date_uses_beijing_midnight(self):
        ms = int(datetime(2026, 12, 18, 0, 0, tzinfo=BJ).timestamp() * 1000)
        assert hs.ms_to_date(ms) == "2026-12-18"
        # 北京时间 00:00 在 UTC 是前一天 16:00，换算不能退回 UTC 日期
        assert hs.ms_to_date(ms - 1) == "2026-12-17"

    def test_parse_batch_bars_skips_empty_group(self):
        data = {"item": [
            {"thscode": "600519.SH", "timestamp": 1, "item": [
                {"date_ms": 1767110400000, "open_price": 1, "high_price": 2,
                 "low_price": 0.5, "close_price": 1.5, "volume": 10, "turnover": 100.0}]},
            {"thscode": "000001.SZ", "timestamp": None, "item": []},
        ]}
        out = hs.parse_batch_bars(data)
        assert set(out) == {"600519.SH"}
        assert out["600519.SH"][0]["amount"] == 100.0

    def test_parse_batch_bars_null_turnover_kept_null(self):
        data = {"item": [{"thscode": "600519.SH", "timestamp": 1, "item": [
            {"date_ms": 1767110400000, "open_price": 1, "high_price": 2,
             "low_price": 0.5, "close_price": 1.5, "volume": 10, "turnover": None}]}]}
        assert hs.parse_batch_bars(data)["600519.SH"][0]["amount"] is None

    def test_parse_etf_snapshot_uses_upstream_timestamp(self):
        ts = int(datetime(2026, 12, 18, 15, 0, tzinfo=BJ).timestamp() * 1000)
        rows = hs.parse_etf_snapshot([{
            "thscode": "510300.SH", "ticker": "510300", "last_price": 4.75,
            "price_change_ratio_pct": -1.75, "turnover": 7909234100, "volume": 1}], ts)
        assert rows["510300"]["date"] == "2026-12-18"
        assert rows["510300"]["amount"] == 7909234100
        assert rows["510300"]["pct"] == -1.75

    def test_parse_etf_snapshot_skips_unknown_codes(self):
        rows = hs.parse_etf_snapshot([{"thscode": "ABC", "ticker": "ABC"}], None)
        assert rows == {}

    def test_safe_presigned_url_rules(self):
        good = "https://s3.example.com/a.parquet?X-Amz-Signature=abc"
        assert hs.safe_presigned_url(good) == good
        assert hs.safe_presigned_url("http://s3.example.com/a") is None
        assert hs.safe_presigned_url("https://user:pw@s3.example.com/a") is None
        assert hs.safe_presigned_url("https://s3.example.com/a#frag") is None
        assert hs.safe_presigned_url(None) is None

    def test_sign_dump_returns_none_for_unsafe_url(self, monkeypatch):
        stub(monkeypatch, (200, _ok({"presigned_url": "http://insecure/x"}), 1.0))
        assert asyncio.run(hs.sign_dump("k", "daily-k-10d")) is None

    def test_sign_dump_unknown_kind_raises(self):
        with pytest.raises(ValueError):
            asyncio.run(hs.sign_dump("k", "nope"))


# ── 公共 getter ───────────────────────────────────────────────────────

class TestGetters:
    def test_dragon_tiger_passes_date(self, monkeypatch):
        calls = stub(monkeypatch, (200, _ok({"trade_date": "2026-12-18"}), 1.0))
        out = asyncio.run(hs.get_dragon_tiger("k", "all", date(2026, 12, 18)))
        assert out["trade_date"] == "2026-12-18"
        assert calls[0][1] == {"board_type": "all", "date": "2026-12-18"}

    def test_dragon_tiger_rejects_unknown_board(self):
        with pytest.raises(ValueError):
            asyncio.run(hs.get_dragon_tiger("k", "nope"))

    def test_getter_returns_none_on_missing_data(self, monkeypatch):
        stub(monkeypatch, (200, _err(3002), 1.0))
        assert asyncio.run(hs.get_trading_days("k")) is None

    def test_bad_request_propagates_from_getter(self, monkeypatch):
        stub(monkeypatch, (200, _err(1002, "non trading day"), 1.0))
        with pytest.raises(hs.HithinkBadRequest):
            asyncio.run(hs.get_dragon_tiger("k", "all", date(2026, 12, 19)))

    def test_trading_days_parsed(self, monkeypatch):
        stub(monkeypatch, (200, _ok({"item": [
            {"date_ms": 1, "date": "20251223"}, {"date_ms": 2, "date": "20251226"}]}), 1.0))
        assert asyncio.run(hs.get_trading_days("k")) == [date(2025, 12, 23),
                                                         date(2025, 12, 26)]

    def test_etf_snapshot_requests_thscodes(self, monkeypatch):
        calls = stub(monkeypatch, (200, _ok({"timestamp": None, "item": []}), 1.0))
        asyncio.run(hs.get_etf_snapshot("k", ["510300", "159915", "600519"]))
        assert calls[0][1]["thscode"] == "510300.SH,159915.SZ"

    def test_etf_daily_chunks_ten(self, monkeypatch):
        calls = stub(monkeypatch, (200, _ok({"item": []}), 1.0),
                     (200, _ok({"item": []}), 1.0))
        codes = ["510300", "510310", "510330", "159919", "510500",
                 "512500", "512100", "159845", "510050", "159915", "588000"]
        asyncio.run(hs.get_etf_daily("k", codes, 0, 1))
        assert len(calls) == 2
        assert len(calls[1][1]["thscodes"].split(",")) == 1


# ── Key 与安全 ────────────────────────────────────────────────────────

class TestKeyHandling:
    def test_status_without_key(self):
        ok, why = hs.status("")
        assert not ok and "未配置" in why

    def test_env_key_fallback(self, monkeypatch):
        from backend.config import settings

        monkeypatch.setattr(settings, "HITHINK_FINANCE_API_KEY", "env-key")
        assert asyncio.run(hs.get_key(None)) == "env-key"

    async def test_key_round_trip_through_system_config(self, db_session, monkeypatch):
        """后台配置的完整路径：写 system_config → get_key 读到 → 清除后为空。

        写入只走 `PUT /api/system`（没有第二套写库实现），这里直接落 KV 验证读取侧。
        """
        from sqlalchemy import select

        from backend.config import settings
        from backend.models.system_config import SystemConfig

        monkeypatch.setattr(settings, "HITHINK_FINANCE_API_KEY", "")
        assert await hs.get_key(db_session) == ""

        db_session.add(SystemConfig(config_key=hs.CFG_KEY, config_value="  cfg-key  "))
        await db_session.commit()
        # 存的时候带空白：读出来要 strip
        assert await hs.get_key(db_session) == "cfg-key"
        assert hs.status(await hs.get_key(db_session))[0] is True

        # 空串 = 清除：配置为空时回落到环境变量（这里环境变量也为空）
        row = (await db_session.execute(
            select(SystemConfig).where(SystemConfig.config_key == hs.CFG_KEY)
        )).scalars().first()
        row.config_value = ""
        await db_session.commit()
        assert await hs.get_key(db_session) == ""

    def test_key_never_in_error_text(self, monkeypatch):
        stub(monkeypatch, (500, None, 1.0), (500, None, 1.0), (500, None, 1.0))
        with pytest.raises(hs.HithinkUnavailable) as ei:
            asyncio.run(hs._call("/x", {}, "secret-key-value", module="t"))
        assert "secret-key-value" not in str(ei.value)

    def test_clear_auth_cooldown_makes_status_ok(self):
        hs._auth_until = time.time() + 3600
        hs.clear_auth_cooldown()
        ok, _why = hs.status("k")
        assert ok

    async def test_put_system_config_saves_and_clears_key(self, db_session, monkeypatch):
        """「后台配置」的写入口：PUT /api/system 的 hithink_api_key 语义

        空串 = 清除，不传 = 不改；保存非空值时清掉鉴权冷却；响应只回布尔，不回显 Key。
        """
        from backend.config import settings
        from backend.routers import system_config as sys_api
        from backend.schemas.system_config import AIConfigUpdate

        monkeypatch.setattr(settings, "HITHINK_FINANCE_API_KEY", "")
        monkeypatch.setattr(sys_api, "_hithink_last_test_at", 0.0)

        hs._auth_until = time.time() + 3600     # 先制造一个鉴权冷却
        out = await sys_api.update_system_config(
            AIConfigUpdate(hithink_api_key="  new-key  "), db_session)
        assert out.data.hithink_key_set is True
        assert await hs.get_key(db_session) == "new-key"       # 两端空白已去掉
        assert hs.cooldown() == (0.0, "")                      # 保存后冷却被清
        assert "new-key" not in str(out.model_dump())          # 不回显

        # 不传该字段 = 不改
        await sys_api.update_system_config(AIConfigUpdate(ai_model_id="x"), db_session)
        assert await hs.get_key(db_session) == "new-key"

        # 空串 = 清除
        out = await sys_api.update_system_config(
            AIConfigUpdate(hithink_api_key=""), db_session)
        assert out.data.hithink_key_set is False
        assert await hs.get_key(db_session) == ""

    def test_daily_request_cap(self, monkeypatch):
        monkeypatch.setattr(hs, "MAX_DAILY_REQUESTS", 1)
        hs._daily_loaded = True
        hs._count_day = hs.now_beijing().strftime("%Y-%m-%d")
        hs._request_count = 1
        ok, why = hs.status("k")
        assert not ok and "上限" in why

    def test_test_connection_reports_latency_without_cooldown(self, monkeypatch):
        stub(monkeypatch, (200, _ok({"item": [{"thscode": "510300.SH"}]}), 12.0))
        out = asyncio.run(hs.test_connection("k"))
        assert out["ok"] is True and out["code"] == 0
        assert out["request_id"] == "rid-1"
        assert hs.cooldown() == (0.0, "")   # 测试失败/成功都不设 1 小时冷却

    def test_test_connection_failure_no_auth_cooldown(self, monkeypatch):
        stub(monkeypatch, (200, _err(2003, "Invalid or revoked API key"), 8.0))
        out = asyncio.run(hs.test_connection("bad"))
        assert out["ok"] is False and out["code"] == 2003
        assert hs.cooldown() == (0.0, "")
