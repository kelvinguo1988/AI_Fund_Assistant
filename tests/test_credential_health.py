"""AI 凭证过期预警（2026-12-13）

## 背景
trae-cn 的 refresh token 于 2026-11-28 过期无人察觉，周报 AI 综述
静默降级半个月才发现。凭证过期是确定性事件，应提前 3 天预警。

## 各通道过期字段
| 通道 | 字段 |
|---|---|
| trae-cn/trae-global | expires（毫秒或秒）|
| qoder-cn/qoder | expires_at |
| workbuddy/workbuddy-ai | expires |
| deepseek/glm/tongyi/openai/zen-free | 无过期（静态 Key）|
"""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.services.credential_health_service import (  # noqa: E402
    EXPIRY_WARN_DAYS, inspect_channel, needs_alert, _to_epoch_seconds,
)


class TestEpochConversion:
    def test_milliseconds(self):
        # 1798287446858 ms → 2026-12-26
        s = _to_epoch_seconds(1798287446858)
        assert s is not None
        assert 1.798e9 < s < 1.799e9

    def test_seconds(self):
        s = _to_epoch_seconds(1798287446)
        assert s is not None
        assert 1.798e9 < s < 1.799e9

    def test_numeric_string(self):
        assert _to_epoch_seconds("1798287446858") is not None

    def test_invalid(self):
        assert _to_epoch_seconds(None) is None
        assert _to_epoch_seconds("") is None
        assert _to_epoch_seconds("abc") is None
        assert _to_epoch_seconds(0) is None
        assert _to_epoch_seconds(-1) is None


class TestInspectChannel:
    def _now(self):
        return 1798287446.0  # 基准时刻

    def test_ok_far_future(self):
        cred = json.dumps({"expires": int((self._now() + 30*86400) * 1000)})
        r = inspect_channel("trae-cn", cred, now=self._now())
        assert r["status"] == "ok"
        assert r["days_left"] > 25

    def test_warning_within_3_days(self):
        cred = json.dumps({"expires": int((self._now() + 2*86400) * 1000)})
        r = inspect_channel("trae-cn", cred, now=self._now())
        assert r["status"] == "warning"
        assert 1 < r["days_left"] < 3

    def test_expired(self):
        cred = json.dumps({"expires": int((self._now() - 5*86400) * 1000)})
        r = inspect_channel("trae-cn", cred, now=self._now())
        assert r["status"] == "expired"
        assert r["days_left"] < 0

    def test_boundary_exactly_warn_days(self):
        cred = json.dumps({"expires": int((self._now() + EXPIRY_WARN_DAYS*86400 - 10) * 1000)})
        r = inspect_channel("trae-cn", cred, now=self._now())
        assert r["status"] == "warning"

    def test_static_key_always_ok(self):
        for ch in ("deepseek", "glm", "tongyi", "openai", "zen-free"):
            r = inspect_channel(ch, "sk-whatever", now=self._now())
            assert r["status"] == "ok", ch

    def test_missing_credential(self):
        r = inspect_channel("trae-cn", "", now=self._now())
        assert r["status"] == "missing"

    def test_unknown_when_no_expiry_field(self):
        """裸 refresh token（非 JSON）无法判断过期 → unknown，不误报"""
        r = inspect_channel("trae-cn", "some-raw-refresh-token", now=self._now())
        assert r["status"] == "unknown"

    def test_qoder_uses_expires_at(self):
        cred = json.dumps({"expires_at": int((self._now() + 1*86400) * 1000)})
        r = inspect_channel("qoder-cn", cred, now=self._now())
        assert r["status"] == "warning"


class TestNeedsAlert:
    def test_alert_states(self):
        assert needs_alert({"status": "expired"}) is True
        assert needs_alert({"status": "warning"}) is True

    def test_no_alert_states(self):
        for s in ("ok", "unknown", "missing"):
            assert needs_alert({"status": s}) is False


class TestRealWorldPayload:
    def test_trae_cn_real_shape(self):
        """用真实 magpie 凭证形状验证"""
        cred = json.dumps({
            "type": "trae",
            "refresh": "x" * 61,
            "access": "y" * 1004,
            "expires": 1798287446858,  # 2026-12-26
            "uid": "u" * 16,
            "deviceId": "d" * 16,
            "machineId": "m" * 32,
        })
        r = inspect_channel("trae-cn", cred, now=1796000000.0)
        assert r["status"] == "ok"
        assert r["expires_at"] is not None
