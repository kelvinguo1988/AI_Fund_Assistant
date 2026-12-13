"""AI 模型凭证过期预警（2026-12-13）

## 背景
trae-cn 的 refresh token 于 2026-11-28 过期无人察觉，周报 AI 综述
静默降级了半个月（`narrate: 模型凭证失效`）才发现。凭证过期是
**确定性事件**，完全可以在剩余 3 天时提前预警，不该靠事后排查。

## 凭证过期字段（各 provider 格式不同）
| 通道 | 存法 | 过期字段 |
|---|---|---|
| trae-cn / trae-global | JSON | `expires`（毫秒或秒） |
| qoder-cn / qoder | JSON | `expires_at`（毫秒） |
| workbuddy / workbuddy-ai | JSON 或纯 refresh 串 | `expires`（毫秒） |
| deepseek / glm / tongyi / openai | 纯 API Key | 无过期（Key 长期有效） |
| zen-free | 公开凭证 | 无过期 |

拿不到明确的过期时间时返回 `unknown`，**不猜**、不误报。

## 预警口径
- 剩余 < 0 天  → `expired`（已失效，红）
- 剩余 ≤ 阈值  → `warning`（将过期，橙）
- 其余        → `ok`
- 无过期信息   → `unknown`

阈值默认 3 天（`EXPIRY_WARN_DAYS`），通过环境变量或参数可调。
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

# 提前多少天预警（默认 3）
EXPIRY_WARN_DAYS = int(os.environ.get("AI_CRED_EXPIRY_WARN_DAYS", "3"))

# 各通道的过期字段名（按优先级尝试）
_EXPIRY_FIELDS: dict[str, tuple[str, ...]] = {
    "trae-cn": ("expires",),
    "trae-global": ("expires",),
    "qoder-cn": ("expires_at", "expires"),
    "qoder": ("expires_at", "expires"),
    "workbuddy": ("expires",),
    "workbuddy-ai": ("expires",),
    "zcode": ("expires",),
}

# 这些通道是纯 API Key，没有过期概念
_STATIC_KEY_CHANNELS = {"deepseek", "glm", "tongyi", "openai", "zen-free", "magpie"}


def _to_epoch_seconds(v) -> Optional[float]:
    """把过期字段转成 epoch 秒。兼容毫秒/秒、数字字符串。

    > 1e12 视为毫秒（约 2001 年以后的毫秒时间戳都大于此值），
    其余视为秒。无法解析返回 None。
    """
    if v is None:
        return None
    if isinstance(v, str):
        v = v.strip()
        if not v:
            return None
        try:
            v = float(v)
        except ValueError:
            return None
    if not isinstance(v, (int, float)):
        return None
    if v <= 0:
        return None
    if v > 1e12:            # 毫秒
        return float(v) / 1000.0
    return float(v)


def _parse_cred(raw: str) -> dict:
    """凭证可能是整段 JSON，也可能是裸 refresh token 串。"""
    text = (raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {}
    return {"_raw": text}


def inspect_channel(channel: str, raw_cred: str, now: Optional[float] = None) -> dict:
    """检查单个通道的凭证状态。

    返回:
        {
          "channel": "trae-cn",
          "status": "ok|warning|expired|unknown|missing",
          "expires_at": "2026-12-26T20:17:26+08:00" | None,
          "days_left": 12.5 | None,
          "message": "..." （人类可读）
        }
    """
    now = time.time() if now is None else now
    out = {
        "channel": channel,
        "status": "unknown",
        "expires_at": None,
        "days_left": None,
        "message": "",
    }

    if not raw_cred or not raw_cred.strip():
        out["status"] = "missing"
        out["message"] = "未配置凭证"
        return out

    # 静态 Key 通道：不检查过期
    if channel in _STATIC_KEY_CHANNELS:
        out["status"] = "ok"
        out["message"] = "静态 API Key（无过期概念）"
        return out

    cred = _parse_cred(raw_cred)
    fields = _EXPIRY_FIELDS.get(channel, ("expires", "expires_at"))

    exp_s = None
    for f in fields:
        exp_s = _to_epoch_seconds(cred.get(f))
        if exp_s is not None:
            break

    if exp_s is None:
        out["status"] = "unknown"
        out["message"] = "凭证中无过期时间字段，无法判断（可能是裸 refresh token）"
        return out

    days_left = (exp_s - now) / 86400.0
    out["days_left"] = round(days_left, 2)
    out["expires_at"] = datetime.fromtimestamp(exp_s, tz=timezone.utc).astimezone().isoformat()

    if days_left < 0:
        out["status"] = "expired"
        out["message"] = f"已过期 {abs(days_left):.1f} 天"
    elif days_left <= EXPIRY_WARN_DAYS:
        out["status"] = "warning"
        out["message"] = f"将在 {days_left:.1f} 天后过期，请尽快重新登录"
    else:
        out["status"] = "ok"
        out["message"] = f"有效，剩余 {days_left:.0f} 天"

    return out


async def get_active_channel(db) -> tuple[str, str]:
    """读当前 ai_model 与 ai_api_key 配置，返回 (channel, raw_cred)。"""
    from sqlalchemy import select

    from backend.models.system_config import SystemConfig

    rows = (await db.execute(
        select(SystemConfig).where(
            SystemConfig.config_key.in_(("ai_model", "ai_api_key"))
        )
    )).scalars().all()
    cmap = {r.config_key: r.config_value for r in rows}
    return cmap.get("ai_model", "deepseek"), cmap.get("ai_api_key", "")


async def check_active_credential(db, now: Optional[float] = None) -> dict:
    """检查**当前使用中**的 AI 通道凭证。前端系统设置页用这个。"""
    channel, cred = await get_active_channel(db)
    return inspect_channel(channel, cred, now=now)


async def check_all_configured(db, now: Optional[float] = None) -> list[dict]:
    """检查凭证库里所有有记录的通道（用于日志/巡检）。"""
    from sqlalchemy import select

    from backend.models.system_config import SystemConfig

    rows = (await db.execute(
        select(SystemConfig).where(SystemConfig.config_key.like("ai_key_%"))
    )).scalars().all()
    results = []
    for r in rows:
        ch = r.config_key[len("ai_key_"):]
        results.append(inspect_channel(ch, r.config_value, now=now))
    return results


def needs_alert(result: dict) -> bool:
    """该凭证是否需要推送预警（expired 或 warning）。"""
    return result.get("status") in ("expired", "warning")
