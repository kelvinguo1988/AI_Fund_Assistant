"""系统配置 Pydantic Schema"""

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class AIConfigUpdate(BaseModel):
    """系统配置更新请求体"""
    ai_enabled: Optional[bool] = Field(None, description="AI 功能总开关")
    ai_model: Optional[str] = Field(None, description="AI 模型：deepseek / openai / tongyi")
    ai_api_key: Optional[str] = Field(None, description="AI 模型 API Key")
    ai_base_url: Optional[str] = Field(None, description="AI 模型 API Base URL")
    ai_model_id: Optional[str] = Field(None, description="具体模型 ID 覆盖（如 glm-4-plus/qwen-max，空=用预设默认）")

    # ── 备用链路（LLM 兜底，2026-10-20）────────────────────────────────
    # 主力 Key 失效/额度耗尽时自动改写一次；不填即不启用，行为与原来一致。
    # 典型用法：备用指向 magpie 本地网关的免费模型（base_url=http://<mac>:3425/v1）
    ai_fallback_enabled: Optional[bool] = Field(None, description="启用备用 AI 链路")
    ai_fallback_model: Optional[str] = Field(None, description="备用预设：openai/deepseek/glm/tongyi")
    ai_fallback_api_key: Optional[str] = Field(None, description="备用 API Key（如 magpie gateway key）")
    ai_fallback_base_url: Optional[str] = Field(None, description="备用 Base URL（空=沿用主 Base URL）")
    ai_fallback_model_id: Optional[str] = Field(None, description="备用模型 ID（如 opencode-zen-free/deepseek-v4.1-flash-free）")

    # ── 同花顺金融数据（2026-12-19）────────────────────────────────────
    # 空串 = 清除；不传 = 不改。保存新 Key 时清掉鉴权类冷却。
    # 页面上的「保存」只提交非空值，删除走独立的「清除」按钮 —— 否则输入框
    # 留空点保存会把 Key 删掉，与输入框提示的「留空 = 不改」矛盾。
    hithink_api_key: Optional[str] = Field(None, description="同花顺金融数据 API Key")


class AIModelPreset(BaseModel):
    """预设模型配置"""
    # model_name 字段与 pydantic v2 的 "model_" 保护命名空间冲突，
    # 产生 UserWarning；显式关闭保护命名空间消除启动警告（字段无歧义）
    model_config = ConfigDict(protected_namespaces=())

    key: str = Field(..., description="模型标识: deepseek / glm / tongyi / openai")
    label: str = Field(..., description="显示名称")
    base_url: str = Field(..., description="默认 Base URL")
    model_name: str = Field(..., description="默认模型名")
    # 该预设可选的模型 ID 清单（前端下拉用；空 = 只有默认那一个）
    model_choices: list[str] = Field(default_factory=list, description="可选模型 ID")


class AIConfigOut(BaseModel):
    """系统配置输出 Schema（不返回 api_key）"""
    model_config = ConfigDict(protected_namespaces=())

    ai_enabled: bool
    ai_model: str
    ai_base_url: str
    ai_model_id: Optional[str] = Field(None, description="具体模型 ID 覆盖，空=预设默认")
    presets: list[AIModelPreset] = Field(default_factory=list)
    version: Optional[str] = Field(None, description="系统版本（顶栏显示）")
    build_sha: Optional[str] = Field(None, description="构建 commit 短哈希（Docker 构建注入）")
    # 同花顺 Key 是否已配置（2026-12-19）：只回布尔，不回显 Key
    hithink_key_set: bool = Field(False, description="同花顺金融数据 Key 是否已配置")


class ScoringTier(BaseModel):
    """评分档位配置"""
    min_score: float = Field(..., description="该档位最低分（含）")
    label: str = Field(..., description="档位中文标签")
    signal_direction: str = Field(..., description="信号方向: buy/hold/sell")
    signal_strength: str = Field(..., description="信号强度标识")
    operation_advice: str = Field(..., description="操作建议模板，支持 {score} 和 {equity_pct} 占位符")
    equity_ratio: float = Field(..., ge=0.0, le=1.0, description="建议权益仓位比例")


class ScoringConfigOut(BaseModel):
    """评分配置输出 Schema"""
    score_range_min: float = -6.0
    score_range_max: float = 6.0
    thresholds: list[ScoringTier]


class ScoringConfigUpdate(BaseModel):
    """评分配置更新请求体"""
    thresholds: list[ScoringTier] = Field(..., min_length=3, max_length=10, description="阈值配置列表")


class QualityConfigParamOut(BaseModel):
    """单个质量过滤参数输出"""
    key: str = Field(..., description="参数名")
    value: float = Field(..., description="当前值")
    default_value: float = Field(..., description="默认值")
    description: str = Field(..., description="中文说明")
    category: str = Field(..., description="分组类别")


class QualityConfigOut(BaseModel):
    """质量过滤配置输出 Schema"""
    parameters: list[QualityConfigParamOut]
    updated_at: Optional[str] = None


class QualityConfigUpdate(BaseModel):
    """质量过滤配置更新请求体"""
    parameters: list[dict] = Field(..., description='[{key: "...", value: 1.0}, ...]')


class ConnectivityItem(BaseModel):
    """单个连通性测试结果"""
    name: str = Field(..., description="测试目标名称/域名")
    reachable: bool = Field(..., description="是否可达")
    latency_ms: Optional[float] = Field(None, description="延迟(毫秒)")
    error: Optional[str] = Field(None, description="错误信息")


class ConnectivityResult(BaseModel):
    """连通性测试汇总结果"""
    status: Literal["ok", "partial", "fail"] = Field(..., description="整体状态: ok / partial / fail")
    results: list[ConnectivityItem] = Field(default_factory=list)
    summary: dict[str, int] = Field(default_factory=dict, description="{total, reachable, unreachable}")
