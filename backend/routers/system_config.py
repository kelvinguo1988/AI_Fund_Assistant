"""系统配置路由"""
from backend.utils.timezone import now_beijing

import asyncio
import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database import get_db
from backend.version import version_display, BUILD_SHA
from backend.models.system_config import SystemConfig
from backend.schemas.common import ApiResponse
from backend.schemas.system_config import (
    AIConfigUpdate,
    AIConfigOut,
    AIModelPreset,
    ConnectivityResult,
    QualityConfigOut,
    QualityConfigParamOut,
    QualityConfigUpdate,
    ScoringConfigOut,
    ScoringConfigUpdate,
    ScoringTier,
)
from backend.services.connectivity_service import test_all_connectivity
from backend.engines.scoring_engine import DEFAULT_THRESHOLDS
from backend.engines.quality_filter import (
    QUALITY_CONFIG,
    PARAM_META,
    merge_quality_config,
    _QUALITY_CONFIG_DB_KEY,
)

logger = logging.getLogger(__name__)
router = APIRouter()


# 预设模型配置
_AI_MODEL_PRESETS: list[AIModelPreset] = [
    # deepseek 侧 API 模型名 2026-09 起为 deepseek-flash（V4.1-Flash）/ deepseek-v4-pro
    AIModelPreset(key="deepseek", label="DeepSeek", base_url="https://api.deepseek.com/v1", model_name="deepseek-flash"),
    AIModelPreset(key="glm", label="智谱 GLM", base_url="https://open.bigmodel.cn/api/paas/v4/", model_name="glm-4-flash"),
    AIModelPreset(key="tongyi", label="通义千问", base_url="https://dashscope.aliyuncs.com/compatible-mode/v1", model_name="qwen-plus"),
    AIModelPreset(key="openai", label="OpenAI", base_url="https://api.openai.com/v1", model_name="gpt-4o-mini"),
    # ── 免填 Key / 走自建通道的预设（2026-10-20）──────────────────────
    # zen-free: 公开凭证 public，无需 Key
    AIModelPreset(
        key="zen-free", label="OpenCode 免费模型（无需 Key）",
        base_url="https://opencode.ai/inference/v1",
        model_name="deepseek-v4.1-flash-free",
    ),
    # workbuddy：API Key 位置填 refresh token，access 由后端自动换取
    AIModelPreset(
        key="workbuddy-ai", label="WorkBuddy AI（国际版）",
        base_url="https://www.workbuddy.ai/v2",
        model_name="deepseek-v4.1-flash",
    ),
    AIModelPreset(
        key="workbuddy", label="WorkBuddy（国内版）",
        base_url="https://copilot.tencent.com/v2",
        model_name="deepseek-v4.1-flash",
    ),
    # ── Magpie 本地网关（2026-10-31）────────────────────────────────
    # Qoder CN / Trae CN / Trae Global 都**不是**标准 OpenAI 接口：
    #   Qoder 需 COSY 信封（RSA 包裹 AES 密钥 + MD5 签名 + 自定义 body 编码）
    #   Trae  需 JWT（ExchangeToken 走 P-256 签名）后再调 /v1/chat/completions
    # 二者还都要账号 OAuth 登录，不是填个 API Key 就能用。
    # magpie 已把这些协议实现并持续维护，所以项目侧只当它是「OpenAI 兼容网关」，
    # 协议细节交给 magpie —— 避免在项目里复刻两套易变的私有协议。
    # API Key 位置填 magpie 的 gateway key；Base URL 指向网关。
    # base_url 留空：magpie 的网关地址因机器而异（回环 / 局域网 / Docker 网关），
    # 写死一个内网 IP 既不对所有人适用，也会被连通性诊断的 SSRF 校验拦下
    # （2026-11-07 审查）。让用户自己填，例如 http://127.0.0.1:3425/v1。
    AIModelPreset(
        key="magpie", label="Magpie 网关（Qoder/Trae 等）",
        base_url="",
        model_name="trae-cn/deepseek-v4.1-flash-max",
    ),
    # ── 原生接入（2026-10-31）：凭证取自 magpie 已登录账号，运行时不依赖 magpie ──
    # 两者协议都不是标准 OpenAI 接口，详见 backend/llm/{trae,qoder}_provider.py
    # API Key 位置填**整段凭证 JSON**（magpie plugin-auth.json 里对应条目）
    AIModelPreset(
        key="trae-global", label="Trae Global（原生）",
        base_url="https://coresg-normal.trae.ai",
        model_name="deepseek-v4.1-flash",
    ),
    AIModelPreset(
        key="trae-cn", label="Trae CN（原生）",
        base_url="https://trae-api-cn.mchost.guru",
        model_name="deepseek-v4.1-flash",
    ),
    AIModelPreset(
        key="qoder-cn", label="Qoder CN（原生，DeepSeek 免费）",
        base_url="https://gateway.qoder.com.cn",
        model_name="dfmodel",
    ),
]

# 每个预设可选的模型 ID（前端下拉用；空 = 只有预设默认那一个）
_AI_MODEL_CHOICES: dict[str, list[str]] = {
    "zen-free": [
        "deepseek-v4.1-flash-free",
        "glm-5.3-flash-free",
        "mimo-v2.6-flash-free",
        "minimax-m3.1-flash-free",
    ],
    # WorkBuddy 实测里 deepseek-v4.1-flash 常返回 14003「模型繁忙」，
    # 把稳的几个排在前面；完整清单由 /v3/config 提供，这里只放常用项
    "workbuddy-ai": [
        "glm-5.3-flash",
        "deepseek-v4.1-flash",
        "hy3",
        "gpt-5.5",
        "gemini-3.8-flash",
    ],
    "workbuddy": [
        "glm-5.3-flash",
        "deepseek-v4.1-flash",
        "hy3",
    ],
    # magpie 网关的模型 id 形如 <provider>/<model>，由 magpie 自己的
    # /v1/models 决定；这里只列常用的几个，其余可直接手填
    "trae-global": ["deepseek-v4.1-flash", "deepseek-v3.2"],
    "trae-cn": ["deepseek-v4.1-flash", "glm-5.2", "kimi-k2.6", "qwen-3.7-plus"],
    "qoder-cn": ["dfmodel", "dmodel", "gfmodel", "gmodel", "qfmodel"],
    "magpie": [
        "trae-cn/deepseek-v4.1-flash-max",
        "trae-global/deepseek-v4.1-flash-max",
        "qoder-cn/dfmodel",
        "qoder/dfmodel",
        "workbuddy-ai/deepseek-v4.1-flash",
        "zcode/GLM-5.3-Flash",
    ],
}


def _presets_with_choices() -> list[AIModelPreset]:
    """预设 + 各自的可选模型清单（前端下拉用）"""
    return [
        p.model_copy(update={"model_choices": _AI_MODEL_CHOICES.get(p.key, [])})
        for p in _AI_MODEL_PRESETS
    ]


async def _get_config_map(db: AsyncSession) -> dict[str, str]:
    """获取所有系统配置的 KV 映射"""
    result = await db.execute(select(SystemConfig))
    configs = result.scalars().all()
    return {c.config_key: c.config_value for c in configs}


def _hithink_key_set(config_map: dict[str, str]) -> bool:
    """同花顺 Key 是否可用（配置值或环境变量任一有值；只回布尔）"""
    if (config_map.get("hithink_api_key") or "").strip():
        return True
    try:
        from backend.config import settings

        return bool((settings.HITHINK_FINANCE_API_KEY or "").strip())
    except Exception:  # noqa: BLE001
        return False


@router.get("", response_model=ApiResponse[AIConfigOut])
async def get_system_config(db: AsyncSession = Depends(get_db)):
    """获取系统配置"""
    config_map = await _get_config_map(db)

    return ApiResponse(data=AIConfigOut(
        ai_enabled=config_map.get("ai_enabled", "true").lower() == "true",
        ai_model=config_map.get("ai_model", "deepseek"),
        ai_base_url=config_map.get("ai_base_url", "https://api.deepseek.com/v1"),
        ai_model_id=config_map.get("ai_model_id") or None,
        presets=_presets_with_choices(),
        # 顶栏版本徽标数据源（2026-11-14）：schema 早已声明这两个字段，
        # 但构造响应时漏填 → 前端永远拿到 null、徽标不显示。
        version=version_display(),
        build_sha=BUILD_SHA,
        hithink_key_set=_hithink_key_set(config_map),
    ))


@router.get("/ai-credential-status", response_model=ApiResponse[dict])
async def get_ai_credential_status(db: AsyncSession = Depends(get_db)):
    """当前使用中的 AI 通道凭证过期状态（2026-12-13）

    前端系统设置页顶部据此显示预警横幅。返回：
      {channel, status, expires_at, days_left, message, warn_days}
    status: ok / warning / expired / unknown / missing
    """
    from backend.services.credential_health_service import (
        EXPIRY_WARN_DAYS, check_active_credential,
    )

    result = await check_active_credential(db)
    result["warn_days"] = EXPIRY_WARN_DAYS
    return ApiResponse(data=result)


@router.put("", response_model=ApiResponse[AIConfigOut])
async def update_system_config(
    body: AIConfigUpdate,
    db: AsyncSession = Depends(get_db),
):
    """更新系统配置"""
    update_map: dict[str, str] = {}

    if body.ai_enabled is not None:
        update_map["ai_enabled"] = str(body.ai_enabled).lower()
    if body.ai_model is not None:
        update_map["ai_model"] = body.ai_model
    if body.ai_api_key is not None:
        update_map["ai_api_key"] = body.ai_api_key
    if body.ai_base_url is not None:
        update_map["ai_base_url"] = body.ai_base_url
    if body.ai_model_id is not None:
        update_map["ai_model_id"] = body.ai_model_id.strip()

    # 备用链路（LLM 兜底，2026-10-20）：全空也允许写入，用于关闭该功能
    if body.ai_fallback_enabled is not None:
        update_map["ai_fallback_enabled"] = str(body.ai_fallback_enabled).lower()
    if body.ai_fallback_model is not None:
        update_map["ai_fallback_model"] = body.ai_fallback_model.strip()
    if body.ai_fallback_api_key is not None:
        update_map["ai_fallback_api_key"] = body.ai_fallback_api_key
    if body.ai_fallback_base_url is not None:
        update_map["ai_fallback_base_url"] = body.ai_fallback_base_url.strip()
    if body.ai_fallback_model_id is not None:
        update_map["ai_fallback_model_id"] = body.ai_fallback_model_id.strip()

    # 同花顺 Key：走同一个 KV；保存后清掉鉴权冷却（改对 Key 之后要能立刻重试）
    if body.hithink_api_key is not None:
        update_map["hithink_api_key"] = body.hithink_api_key.strip()

    for key, value in update_map.items():
        result = await db.execute(select(SystemConfig).where(SystemConfig.config_key == key))
        config = result.scalars().first()
        if config:
            config.config_value = value
        else:
            db.add(SystemConfig(config_key=key, config_value=value))

    await db.commit()

    # 改了同花顺 Key 就清掉鉴权冷却，否则改对之后仍要等 1 小时
    if body.hithink_api_key is not None:
        from backend.data_sources import hithink_source

        hithink_source.clear_auth_cooldown()

    # 重新获取
    config_map = await _get_config_map(db)
    return ApiResponse(data=AIConfigOut(
        ai_enabled=config_map.get("ai_enabled", "true").lower() == "true",
        ai_model=config_map.get("ai_model", "deepseek"),
        ai_base_url=config_map.get("ai_base_url", "https://api.deepseek.com/v1"),
        ai_model_id=config_map.get("ai_model_id") or None,
        presets=_presets_with_choices(),
        # 顶栏版本徽标数据源（2026-11-14）：schema 早已声明这两个字段，
        # 但构造响应时漏填 → 前端永远拿到 null、徽标不显示。
        version=version_display(),
        build_sha=BUILD_SHA,
        hithink_key_set=_hithink_key_set(config_map),
    ))


def _default_thresholds_to_schema() -> list[ScoringTier]:
    """将引擎默认阈值转为 Pydantic schema 列表"""
    tiers = []
    for t in DEFAULT_THRESHOLDS:
        tiers.append(ScoringTier(
            min_score=t["min_score"],
            label=t["label"],
            signal_direction=t["signal_direction"],
            signal_strength=t["signal_strength"],
            operation_advice=t["operation_advice"],
            equity_ratio=t["equity_ratio"],
        ))
    return tiers


@router.get("/scoring-config", response_model=ApiResponse[ScoringConfigOut])
async def get_scoring_config(db: AsyncSession = Depends(get_db)):
    """获取评分阈值配置

    自动迁移：若存储的配置不足 5 档（旧版），追加兜底档位（强烈减仓）。
    """
    config_map = await _get_config_map(db)
    raw = config_map.get("scoring_thresholds", "")

    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                thresholds = [ScoringTier(**t) for t in data]
                # 自动迁移：确保末档为 catch-all（min_score 等于钳位下界，
                # 取自 DEFAULT_THRESHOLDS 末档，勿再硬编码）
                catch_all_floor = DEFAULT_THRESHOLDS[-1]["min_score"]
                last = thresholds[-1]
                if last.min_score > catch_all_floor and last.signal_strength != "heavy_sell":
                    catch_all = DEFAULT_THRESHOLDS[-1]
                    thresholds.append(ScoringTier(
                        min_score=catch_all_floor,
                        label=catch_all["label"],
                        signal_direction=catch_all["signal_direction"],
                        signal_strength=catch_all["signal_strength"],
                        operation_advice=catch_all["operation_advice"],
                        equity_ratio=catch_all["equity_ratio"],
                    ))
                    # 持久化迁移后的配置
                    raw = json.dumps([t.model_dump() for t in thresholds], ensure_ascii=False)
                    result = await db.execute(
                        select(SystemConfig).where(SystemConfig.config_key == "scoring_thresholds")
                    )
                    config = result.scalars().first()
                    if config:
                        config.config_value = raw
                    else:
                        db.add(SystemConfig(config_key="scoring_thresholds", config_value=raw))
                    await db.commit()
                    logger.info(f"评分配置自动迁移：追加末档 catch-all（min_score={catch_all_floor}）")
                return ApiResponse(data=ScoringConfigOut(thresholds=thresholds))
        except Exception as e:  # 含 JSONDecodeError 等，统一回退默认值
            logger.warning("评分阈值配置解析失败，使用默认值: %s", e)

    # 使用默认值
    return ApiResponse(data=ScoringConfigOut(thresholds=_default_thresholds_to_schema()))


@router.put("/scoring-config", response_model=ApiResponse[ScoringConfigOut])
async def update_scoring_config(
    body: ScoringConfigUpdate,
    db: AsyncSession = Depends(get_db),
):
    """更新评分阈值配置"""
    # 验证：至少需要 3 个档位，且按 min_score 降序
    tiers = body.thresholds
    if len(tiers) < 3:
        raise HTTPException(status_code=400, detail="至少需要 3 个档位")

    # 检查降序
    for i in range(len(tiers) - 1):
        if tiers[i].min_score <= tiers[i + 1].min_score:
            raise HTTPException(
                status_code=400,
                detail="档位必须按 min_score 降序排列",
            )

    # 序列化并保存
    raw = json.dumps([t.model_dump() for t in tiers], ensure_ascii=False)

    result = await db.execute(
        select(SystemConfig).where(SystemConfig.config_key == "scoring_thresholds")
    )
    config = result.scalars().first()
    if config:
        config.config_value = raw
    else:
        db.add(SystemConfig(config_key="scoring_thresholds", config_value=raw))

    await db.commit()

    return ApiResponse(data=ScoringConfigOut(thresholds=tiers))


@router.get("/connectivity", response_model=ApiResponse[ConnectivityResult])
async def test_connectivity(
    db: AsyncSession = Depends(get_db),
):
    """测试所有数据源的连通性（东方财富系列域名 + AI API）"""
    config_map = await _get_config_map(db)
    ai_enabled = config_map.get("ai_enabled", "true").lower() == "true"
    ai_base_url = config_map.get("ai_base_url", "")

    try:
        result = await test_all_connectivity(
            ai_base_url=ai_base_url if ai_enabled else "",
            ai_enabled=ai_enabled,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"AI API 配置无效: {e}")
    return ApiResponse(data=result)


_HITHINK_TEST_MIN_INTERVAL = 10.0
_hithink_last_test_at = 0.0


@router.post("/hithink-test", response_model=ApiResponse[dict])
async def test_hithink(db: AsyncSession = Depends(get_db)):
    """同花顺「测试连接」：只发 1 个请求（代码检索）。

    服务端 10 秒冷却防连点；测试失败**不**触发 1 小时鉴权冷却
    （否则改对 Key 之后也重试不了）。返回体里不含 Key。
    """
    global _hithink_last_test_at
    import time as _time

    now = _time.monotonic()
    left = _HITHINK_TEST_MIN_INTERVAL - (now - _hithink_last_test_at)
    if left > 0:
        raise HTTPException(status_code=429, detail=f"测试太频繁，请 {int(left) + 1} 秒后再试")
    _hithink_last_test_at = now

    from backend.data_sources import hithink_source

    key = await hithink_source.get_key(db)
    return ApiResponse(data=await hithink_source.test_connection(key))


@router.get("/data-source-health", response_model=ApiResponse[dict])
async def data_source_health():
    """数据源运行时健康快照（零网络请求）

    与 /connectivity 的分工：那边是"现在能不能连上"（会发探测请求），
    这边是"刚刚被谁限了、还要冷却多久、手上的数据有多旧"，全部读进程内
    既有状态。排查"仪表盘一片空"先看这里，别用探测接口去捅正在冷却的源。
    """
    from backend.services.data_source_health import collect_health

    return ApiResponse(data=collect_health())


# ═══════════════════════════════════════════════════════════════════════
# 质量过滤配置 API
# ═══════════════════════════════════════════════════════════════════════
@router.get("/quality-config", response_model=ApiResponse[QualityConfigOut])
async def get_quality_config(db: AsyncSession = Depends(get_db)):
    """获取质量过滤配置（DB 值 + 默认值 + 元数据）"""
    merged = await merge_quality_config(db)

    # 获取配置更新时间
    result = await db.execute(
        select(SystemConfig).where(SystemConfig.config_key == _QUALITY_CONFIG_DB_KEY)
    )
    config_row = result.scalars().first()
    updated_at = config_row.updated_at.isoformat() if config_row and config_row.updated_at else None

    # 构建参数列表（只包含可数值化的参数，跳过 vol_adjust_formula 字符串）
    parameters = []
    for key, default_val in QUALITY_CONFIG.items():
        # 跳过非数值参数（如 vol_adjust_formula, excess_windows_days）
        if not isinstance(default_val, (int, float)):
            continue
        desc, cat = PARAM_META.get(key, (key, "其他"))
        parameters.append(QualityConfigParamOut(
            key=key,
            value=float(merged.get(key, default_val)),
            default_value=float(default_val),
            description=desc,
            category=cat,
        ))

    return ApiResponse(data=QualityConfigOut(parameters=parameters, updated_at=updated_at))


@router.put("/quality-config", response_model=ApiResponse[QualityConfigOut])
async def update_quality_config(
    body: QualityConfigUpdate,
    db: AsyncSession = Depends(get_db),
):
    """更新质量过滤配置参数"""
    # 读取现有覆盖配置
    result = await db.execute(
        select(SystemConfig).where(SystemConfig.config_key == _QUALITY_CONFIG_DB_KEY)
    )
    config_row = result.scalars().first()

    overrides: dict = {}
    if config_row and config_row.config_value:
        try:
            overrides = json.loads(config_row.config_value)
        except (json.JSONDecodeError, TypeError):
            overrides = {}

    # 应用更新
    for item in body.parameters:
        key = item.get("key", "")
        value = item.get("value")
        if key in QUALITY_CONFIG and isinstance(value, (int, float)):
            overrides[key] = value

    # 写入 DB
    raw = json.dumps(overrides, ensure_ascii=False)
    if config_row:
        config_row.config_value = raw
    else:
        db.add(SystemConfig(config_key=_QUALITY_CONFIG_DB_KEY, config_value=raw))
    await db.commit()

    # 重新读取并返回
    return await get_quality_config(db)


# ── 错误日志（2026-08-31）────────────────────────────────────────────

@router.get("/error-logs", response_model=ApiResponse[list[dict]])
async def list_error_logs(
    limit: int = 100,
    category: Optional[str] = None,
    since: Optional[str] = None,
):
    """错误日志列表（时间倒序；since=只取该时间之后，供铃铛未读）"""
    from backend.services.error_log_service import ErrorLogStore
    rows = await asyncio.to_thread(
        ErrorLogStore().query, min(limit, 1000), category, since
    )
    return ApiResponse(data=rows)


@router.get("/error-logs/count")
async def count_error_logs(since: Optional[str] = None):
    """未读错误数（铃铛徽标轮询）"""
    from backend.services.error_log_service import ErrorLogStore
    count = await asyncio.to_thread(ErrorLogStore().count, since)
    return ApiResponse(data={"count": count})


@router.get("/error-logs/download")
async def download_error_logs(category: Optional[str] = None):
    """下载错误日志文本文件"""
    from backend.services.error_log_service import ErrorLogStore
    from fastapi.responses import Response
    text = await asyncio.to_thread(ErrorLogStore().download_text, category)
    filename = f"error_logs_{now_beijing().strftime('%Y%m%d_%H%M%S')}.txt"
    return Response(
        content=text,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.delete("/error-logs", response_model=ApiResponse[int])
async def clear_error_logs():
    """清空错误日志"""
    from backend.services.error_log_service import ErrorLogStore
    n = await asyncio.to_thread(ErrorLogStore().clear)
    return ApiResponse(data=n)


@router.post("/error-logs", response_model=ApiResponse[dict])
async def report_error(body: dict):
    """前端错误上报（页面异常/请求失败）"""
    from backend.services.error_log_service import ErrorLogStore
    ErrorLogStore().log(
        module=str(body.get("module", "frontend"))[:80],
        message=str(body.get("message", ""))[:500],
        category=str(body.get("category", "other"))[:20],
        severity=str(body.get("severity", "error"))[:10],
        detail=str(body.get("detail", ""))[:2000],
    )
    return ApiResponse(data={"accepted": True})


@router.get("/index-valuations")
async def index_valuations(
    force: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """主要指数 PE 高低估区间（乐咕 2007 起月频全序列分位；沪深300/中证500/上证50/中证1000）"""
    from backend.services.index_valuation_service import IndexValuationService
    # otc 开关关闭时不拉取（省资源）
    from backend.services.fund_realtime_service import _feature_flag
    if not await _feature_flag(db, "otc_hints_enabled", default=True):
        return ApiResponse(data=[])
    rows = await IndexValuationService.get_valuations(force=force)
    return ApiResponse(data=rows)


@router.get("/market-temperature")
async def market_temperature(force: bool = False):
    """中证800 市场温度计（滚动 10 年月频 PE+PB 分位）

    只读、市场层行动参考：不进 quality_filter、不改买卖阈值、不产出个股/单基金信号。
    上游成本 = 乐咕 2 个请求（PE 表自带点位 + PB 表），类级缓存 1h + 失败冷却 120s。
    """
    from backend.services.market_temperature_service import MarketTemperatureService
    return ApiResponse(data=await MarketTemperatureService.get_temperature(force=force))


@router.get("/us-market-timing")
async def us_market_timing(force: bool = False):
    """美股择时风险面板（标普500 / 纳斯达克100，美元价月频趋势 + VIX）

    只读、市场层：状态 → **本月动作**（月频节奏规则：停买 / 减仓评估 / 恢复条件 / 别做），
    但**不输出权益比例** —— 2026-10-11 回放里
    三档矩阵相对静态同权的超额仅 +0.11pp/年（标普）到 −1.25pp/年（纳指100），
    未过预注册判据，见 docs/US_TIMING_REPLAY_2026-10.md §7。
    上游成本 = 3 个请求（新浪 .INX/.NDX + CBOE VIX），类级缓存 1h + 失败冷却 120s；
    VIX 取不到时降级为只报趋势（vix_available=false）。
    """
    from backend.services.us_market_timing_service import UsMarketTimingService
    return ApiResponse(data=await UsMarketTimingService.get_panel(force=force))


# ── 特性开关（场内/场外提示模块，2026-08-31）──────────────────────────

_FEATURE_KEYS = {"etf_hints_enabled": True, "otc_hints_enabled": True}


@router.get("/feature-flags")
async def get_feature_flags(db: AsyncSession = Depends(get_db)):
    """功能开关：场内提示与扫描 / 场外提示与高低估"""
    rows = (await db.execute(select(SystemConfig))).scalars().all()
    kv = {r.config_key: r.config_value for r in rows}
    return ApiResponse(data={
        k: kv.get(k, str(default)).lower() == "true"
        for k, default in _FEATURE_KEYS.items()
    })


@router.put("/feature-flags")
async def update_feature_flags(body: dict, db: AsyncSession = Depends(get_db)):
    """更新功能开关（仅接受已知键，bool 校验）"""
    for k, v in body.items():
        if k not in _FEATURE_KEYS:
            raise HTTPException(status_code=400, detail=f"未知开关: {k}")
        if not isinstance(v, bool):
            raise HTTPException(status_code=400, detail=f"开关值必须为 bool: {k}")
        row = (await db.execute(
            select(SystemConfig).where(SystemConfig.config_key == k)
        )).scalars().first()
        value = str(v).lower()
        if row:
            row.config_value = value
        else:
            db.add(SystemConfig(config_key=k, config_value=value))
    await db.commit()
    rows = (await db.execute(select(SystemConfig))).scalars().all()
    kv = {r.config_key: r.config_value for r in rows}
    return ApiResponse(data={
        k: kv.get(k, str(default)).lower() == "true"
        for k, default in _FEATURE_KEYS.items()
    })
