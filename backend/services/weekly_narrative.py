"""周度复盘 — 叙事层 + 数字回查（P1）

**与事实层的关系**：事实层（weekly_report_service）产出确定性 `facts`；
本层让 LLM 把 facts 写成可读叙事。LLM 只被允许"组织与解释"，
**不被允许引入新数字**——这是靠代码强制而不是靠 prompt 恳求：

1. 提示词里只给 facts（不给任何外部信息）；
2. LLM 输出后 `audit_numbers()` 做**数字回查**：叙事中出现的每个数字
   （百分比 / 金额 / 家数 / 点位）必须能在 facts 里找到（容许四舍五入）；
3. 找不到出处的数字会被**就地标注**「未经核实」并计入 `unverified` 清单，
   整段可信度按比例降级（`coverage`）。叙事层永远不静默通过。

为什么值得这么做：叙事层是整份周报里唯一有编造风险的环节——
"创业板 PE 0% 分位""主力净流入 651 亿"这类数字一旦被模型顺手写出，
读者无从分辨。回查把"模型说了什么"变成"模型说的每个数都能对账"。
"""

import asyncio
import logging
import re
from typing import Optional

from backend.ai.discipline import ANALYSIS_DISCIPLINE

logger = logging.getLogger(__name__)

# 叙事里允许出现、无需在 facts 中对账的数字（结构性/序数词）
_ALLOWED_FREE_NUMBERS = {"一", "二", "三", "四", "五", "六", "七", "八", "九", "十"}

_NUM_RE = re.compile(r"[+-]?\d+(?:\.\d+)?")


def collect_fact_numbers(facts: dict) -> set[str]:
    """从 facts 里抽出全部可对账的数字（字符串规范化：去掉无意义的尾零）"""
    out: set[str] = set()
    def _walk(v):
        if isinstance(v, bool) or v is None:
            return
        if isinstance(v, (int, float)):
            f = float(v)
            out.add(f"{f:.4f}".rstrip("0").rstrip("."))
            out.add(f"{f:.2f}")
            out.add(f"{f:.1f}")
            out.add(f"{abs(f):.4f}".rstrip("0").rstrip("."))
        elif isinstance(v, str):
            # 字符串里嵌的数字（如 "2026-11-27" 里的日期段）也计入，避免日期被误判
            for m in _NUM_RE.findall(v):
                out.add(m.lstrip("+"))
        elif isinstance(v, dict):
            for k, x in v.items():
                if k in ("generated_at",):
                    continue
                _walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                _walk(x)
    _walk(facts)
    return out


def _judge(raw: str, allowed: set[str]) -> Optional[bool]:
    """单个数字是否有 facts 出处 → True/False；结构性数字（序数词等）返回 None=不计

    audit_numbers 与 annotate_unverified 共用本函数：判定口径只有一份，
    保证"报告说可信 N 个"与"正文标注了 N 处"永远一致。
    """
    s_ = raw.lstrip("+")
    if s_ in _ALLOWED_FREE_NUMBERS:
        return None
    if s_ in allowed:
        return True
    try:
        f = float(s_)
    except ValueError:
        return False
    # 容差匹配：facts 里 2.06，叙事写 2.1 或 2.060 → 同一个数
    return any(abs(f - float(a)) <= max(0.05, abs(f) * 0.001)
               for a in allowed if _is_float(a))


def audit_numbers(text: str, facts: dict) -> dict:
    """数字回查：叙事里的数字是否都能在 facts 里找到出处

    Returns:
        {checked, verified, unverified: [str], coverage: 0~1}
        coverage = verified / checked；checked=0 时 coverage=1.0（无数字即无风险）。
    """
    allowed = collect_fact_numbers(facts)
    checked = verified = 0
    unverified: list[str] = []
    for raw in _NUM_RE.findall(text or ""):
        verdict = _judge(raw, allowed)
        if verdict is None:
            continue
        checked += 1
        if verdict:
            verified += 1
        else:
            unverified.append(raw.lstrip("+"))
    return {
        "checked": checked,
        "verified": verified,
        "unverified": unverified,
        "coverage": 1.0 if checked == 0 else round(verified / checked, 3),
    }


def _is_float(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def annotate_unverified(text: str, facts: dict) -> str:
    """出处不明的数字就地打标「未经核实」——读者一眼能分辨

    必须用 re.sub 按匹配位置处理，不能用 str.replace：replace("0", "0「未经核实」")
    会把 "+2.06%" 切成 "+2.0「未经核实」6%"（2026-11-29 对抗测试抓出的 bug）。
    """
    allowed = collect_fact_numbers(facts)
    return _NUM_RE.sub(
        lambda m: (m.group(0) + "「未经核实」")
        if _judge(m.group(0), allowed) is False else m.group(0),
        text or "",
    )


# 凭证类故障的特征（Trae / Qoder 这类凭证库模型的 refresh token 过期、API key 失效）
_CREDENTIAL_RE = re.compile(
    r"refresh token|token.{0,40}(invalid|无效|过期|expired)|HTTP 40[13]|unauthorized|api.?key",
    re.I,
)


def _failure_reason(e: Exception) -> str:
    """模型调用失败的原因归类——给报告读者一句话结论。

    不回显原始报错：里面可能带凭证片段，而且"RuntimeError"对读者没有信息量。
    """
    msg = str(e)
    if isinstance(e, asyncio.TimeoutError) or "timeout" in msg.lower():
        return "模型调用超时"
    if _CREDENTIAL_RE.search(msg):
        return "模型凭证失效（凭证库模型需重新登录，或在系统设置里换一个模型）"
    return f"模型调用失败: {type(e).__name__}"


async def narrate(db, facts: dict, provider=None) -> dict:
    """让 LLM 把 facts 写成叙事（系统设置里的模型；失败/关闭时如实返回原因）

    Returns:
        {text, audit, model, error} —— error 非空表示未生成叙事，
        调用方必须照常渲染事实层，不得用占位文案冒充叙事。
    """
    if provider is None:
        provider = await _default_provider(db)
    if provider is None:
        return {"text": "", "audit": None, "model": "",
                "error": "AI 未启用或模型未配置（叙事层需要 LLM）"}

    compact = _compact_facts(facts)
    prompt = (
        "下面是一份基金池周度复盘的**事实数据**（JSON）。请写一段 200~350 字的中文综述，"
        "结构：①本周市场一句话 ②资金与情绪的关键观察 ③我的基金池里最值得注意的现象"
        "（谁领涨/谁落后、赛道映射说明了什么）。\n"
        "硬性要求：\n"
        "- 你只能使用下面 JSON 里出现过的数字，**不得引入任何 JSON 以外的数字**"
        "（包括估值分位、资金金额、涨跌幅——没有就写'数据未提供'，不要凭记忆补充）；\n"
        "- 不要预测下周涨跌，不要给出买卖方向；只陈述已发生的事实并做结构解释；\n"
        "- 指标之间有矛盾时要写出来，不要和稀泥。\n\n"
        "事实数据：\n" + compact
    )
    try:
        raw = await provider.chat(
            system_prompt="你是基金复盘助手。" + ANALYSIS_DISCIPLINE,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=900,
            temperature=0.3,
        )
    except Exception as e:  # noqa: BLE001 - 叙事失败不影响事实层
        logger.warning(f"周报叙事生成失败: {type(e).__name__}: {e}")
        return {"text": "", "audit": None,
                "model": getattr(provider, "model_name", "") or "",
                "error": _failure_reason(e)}

    text = (raw or "").strip()
    audit = audit_numbers(text, facts)
    return {
        "text": annotate_unverified(text, facts),
        "audit": audit,
        "model": getattr(provider, "model_name", "") or "",
        "error": "",
    }


def _compact_facts(facts: dict) -> str:
    """facts 瘦身：去掉 LLM 用不上的大块（全量日线/长榜），控制 token"""
    import json

    slim = {
        "week_range": facts.get("week_range"),
        "indices": [
            {"name": i.get("name"), "weekly_pct": i.get("weekly_pct"),
             "last_close": i.get("last_close")}
            for i in facts.get("indices") or []
        ],
        "us_indices": [
            {"name": i.get("name"), "weekly_pct": i.get("weekly_pct")}
            for i in facts.get("us_indices") or []
        ],
        "turnover": {
            k: (facts.get("turnover") or {}).get(k)
            for k in ("week_total_yi", "avg_yi", "wow_pct")},
        "macro": facts.get("macro"),
        "sectors": {
            "top": [dict(name=r.get("name"), pct=r.get("pct"),
                         net_flow=r.get("net_flow"))
                    for r in (facts.get("sectors", {}).get("top") or [])[:5]],
            "bottom": [dict(name=r.get("name"), pct=r.get("pct"))
                       for r in (facts.get("sectors", {}).get("bottom") or [])[:5]],
            "count": facts.get("sectors", {}).get("count"),
            "up_count": facts.get("sectors", {}).get("up_count"),
            "down_count": facts.get("sectors", {}).get("down_count"),
            # 不传 net_total：同花顺双边累计口径，AI 引用会产出误导的"合计净流出 XXX 亿"
            # （2026-12-13 反馈）。只给行业间可比的涨跌/流入排行与流入流出行业数。
            "flow_in_count": facts.get("sectors", {}).get("flow_in_count"),
            "flow_out_count": facts.get("sectors", {}).get("flow_out_count"),
        },
        "sentiment": facts.get("sentiment"),
        "valuation": facts.get("valuation"),
        "pool": {
            "top": [{k: r.get(k) for k in ("name", "weekly_pct", "excess")}
                    for r in (facts.get("pool", {}).get("top") or [])[:5]],
            "bottom": [{k: r.get(k) for k in ("name", "weekly_pct", "excess")}
                       for r in (facts.get("pool", {}).get("bottom") or [])[:5]],
            "count": facts.get("pool", {}).get("count"),
            "stats": facts.get("pool", {}).get("stats"),
        },
        "sector_map": (facts.get("sector_map") or [])[:6],
    }
    if facts.get("policy"):
        slim["policy"] = {
            "items": (facts["policy"].get("items") or [])[:8],
            "note": facts["policy"].get("note"),
        }
    return json.dumps(slim, ensure_ascii=False)


async def _default_provider(db):
    """按系统设置构造 LLM Provider（与 Agent 同一条构造路径）；未启用/未配置返回 None

    复用 agent_runner._load_ai_config：它已处理 Trae/Qoder 等凭证库模型的
    key 解析，自己拼 api_key 会漏掉这类模型。
    """
    try:
        from backend.ai.agent_runner import _load_ai_config
        from backend.llm.factory import LLMFactory

        cfg = await _load_ai_config(db)
        if not cfg.get("ai_enabled"):
            return None
        if not cfg.get("ai_api_key") and cfg.get("ai_model") != "zen-free":
            return None
        return LLMFactory.create(
            cfg["ai_model"], cfg["ai_api_key"], cfg["ai_base_url"],
            model_id=cfg["ai_model_id"],
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"周报叙事 provider 构造失败: {type(e).__name__}: {e}")
        return None
