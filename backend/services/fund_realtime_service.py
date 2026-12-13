"""基金实时净值预估服务 — 以场外(OTC)基金为主的设计

场外基金没有实时成交价，"实时净值预估" = 盘中估算。数据源降级链
（2026-08-28 实测）：

  OTC 场外（主路径）:
    1. fundgz 天天基金官方估值 JSONP（gsz 估算净值 / gszzl 估算涨跌幅）
       —— 2026-08-28 实测接口已下线（返回 HTML 错误页），冷却 24h 每日探活；
       官方恢复前实际由 2 兜底
    2. holdings_est 持仓×个股快照自算（主力兜底，永远可用）:
         growth = Σ(占净值比ᵢ × 涨跌幅ᵢ) 按覆盖率归一 / 低覆盖时指数混合
       持仓来自库内 fund_holdings 最新季报 top10；个股涨跌幅来自
       stock_zh_a_spot_em 全市场快照（60s 缓存，一次服务全部基金）。

  ETF 场内（透明分支）:
    fund_etf_spot_em 实时行情（真实价格，非估算）。

估值模型（holdings_est）:
  - coverage = Σ占净值比ᵢ（top10 通常 40%~70%）
  - coverage ≥ 0.5 → 归一法: growth = Σwᵢ·pctᵢ / Σwᵢ
    （隐含假设：未披露持仓与已披露持仓同步涨跌）
  - coverage < 0.5 → 指数混合法: growth = Σwᵢ·pctᵢ + (1-cov)·index_pct·0.6
    （未披露部分 60% 视为跟随沪深300 的股票，40% 视为债券/现金零波动）
  est_model 字段标注所用模型，前端可提示估算口径。

缓存策略:
  - 全市场快照（个股/ETF/指数）: 类级 60s TTL + asyncio.Lock 双检
  - 单基金估值结果: 60s TTL
  - fundgz 失败: 5min 冷却防反爬穿透
"""
from backend.utils.timezone import now_beijing

import asyncio
import json
from pathlib import Path
import logging
import re
import time
from datetime import datetime
from typing import Optional

import requests

from backend.data_sources.base import guess_fund_type
from backend.models.fund import Fund

logger = logging.getLogger(__name__)

# ── 常量 ──────────────────────────────────────────────────────────────

SPOT_CACHE_TTL = 60.0          # 全市场快照缓存（秒）
# 单基金估值结果缓存（秒）。原为 60s，调度链路上偏紧：一次调度要跑
# 分析轮(数十秒~数分钟) → 预热轮 → 推送轮，若预热与推送之间间隔超过
# TTL，缓存失效会让推送重新强刷行情源，正好撞上东财 600s 熔断窗口 →
# 估值整块消失。放宽到 180s：既覆盖一次调度周期，盘中数据也不至于过旧。
ESTIMATE_CACHE_TTL = 180.0
FUNDGZ_FAIL_COOLDOWN = 600.0    # fundgz 盘中失败冷却（10 分钟）
                                # 历史：2026-08-28 曾因返回 HTML 错误页把冷却提到
                                # 24h「每日探活一次」。2026-10-21 复核发现该判断过粗：
                                # 收盘后 fundgz 对全部基金返回"页面未找到"是**正常行为**，
                                # 24h 冷却会连带把次日盘中整段估值挡掉（线上实测 42 只
                                # 全 unavailable）。现在只有**盘中**失败才冷却，长度回到
                                # 10 分钟；非盘中的无估值页直接跳过、不冷却。
FUNDGZ_TIMEOUT = 8.0
TENCENT_TIMEOUT = 10.0         # 腾讯净值批量（50 只一次，给足时间）

# 持仓数据陈旧阈值（天）：超过则在前端标注「估算可能有偏差」。
# 季报持仓是季度快照，长时间不跑「刷新详情」时估算失真会明显放大。
HOLDINGS_STALE_DAYS = 3

# 数据源熔断冷却（防封禁）：请求失败后 N 秒内不再尝试该源。
# 没有熔断时，每次页面刷新都会重新撞已被限连的接口（东财 2 次重试 +
# 新浪 70 页分页），请求风暴只会加重封禁。冷却期间直接用缓存/空值。
SOURCE_FAIL_COOLDOWN = 600.0

# 熔断键："eastmoney" 管所有东财实时快照接口（封禁按 IP/域名生效，
# 单接口被拒时其余东财接口也无意义）；"sina" 管新浪分页快照；
# "tencent" 管腾讯行情接口。
EM_SOURCE = "eastmoney"
SINA_SOURCE = "sina"
TENCENT_SOURCE = "tencent"
# 腾讯 ETF 全市场链路（2026-10-19）：榜单场景"清单一~30批行情"。
# 独立熔断键：与共享 TENCENT_SOURCE 隔离——扫描批次失败若熔断共享源
# 会连累全池 ETF/个股估值（2026-09-02 级联故障教训）。
TX_ALL_SOURCE = "tencent_etf_full"
# 雪球（2026-12-13）：ETF 快照降级链的末级，只按代码补少量 ETF。
# 冷却状态在 backend.data_sources.xueqiu_source 里（它自己管），这里只是来源标记。
XQ_SOURCE = "xueqiu_etf"
XQ_MAX_CODES = 50            # 超过这个数不接雪球（一个批量请求的上限）

TENCENT_URL = "http://qt.gtimg.cn/q={codes}"

# 腾讯按需批量参数（降级链主力：东财熔断时 2583 只持仓股全靠它）
# 全池持仓约 2756 只 → 50/批 ≈ 56 批。串行时任一批网络抖动会拖垮整轮，
# 且原实现用单个 try 包裹全部批次，一批失败即把整个腾讯源熔断 600s，
# 导致"偶发抖动 → 全池无估值"。改为有限并发 + 单批独立容错。
TENCENT_BATCH_SIZE = 50        # 单批代码数（腾讯接口上限约 60）
TENCENT_MAX_CONCURRENCY = 6    # 并发批数（兼顾速度与被封风险）
TENCENT_BATCH_RETRY = 2        # 单批最多尝试次数
TENCENT_FAIL_RATIO = 0.5       # 失败批次占比超过该值才熔断整个腾讯源

FUNDGZ_URL = "https://fundgz.1234567.com.cn/js/{code}.js"

# 腾讯基金净值（2026-11-26 新增，替代已下线的 fundgz）
# 天天基金应监管要求下线「基金实时估值」：fundgz 对任意代码都返回
# HTTP 200 + HTML「页面未找到」，JSONP 回调永不触发。
# 腾讯这个接口给**官方净值 + 净值日期 + 日涨跌%**（不是盘中估算），
# 稳定性远好于 fundgz，且覆盖 QDII/互认基金（实测 968049 也有数据）。
TENCENT_FUND_NAV_URL = "https://qt.gtimg.cn/q=jj{code}"
TENCENT_FUND_BATCH = 50        # 单次可查代码数（与股票行情同样的上限）

# fundgz 是否已被上游永久下线（探测到 HTML 404 页即置 True）
# 一旦确认，本进程内不再请求，避免每天刷「反爬拦截」的误判日志
_fundgz_dead = False

# 估值模型参数
LOW_COVERAGE_THRESHOLD = 0.5   # 低于此覆盖率切换指数混合法
INDEX_EQUITY_SHARE = 0.6       # 混合法中未披露部分按 60% 股票仓位跟随指数
# 可估值下限：覆盖率低于此值时直接放弃，不返回任何估值。
# 场景：ETF 联接基金主要资产是母 ETF，季报只披露 0.1%~8% 的股票仓位，
# 此时归一法/指数混合法算出的实质都是「0.6 × 沪深300涨跌」，与基金
# 实际跟踪的指数无关（稀土/稀有金属/电池主题联接全都跟着沪深300走）。
# 推送一个看似精确、实则无关的数字，比留空更有害 —— 宁缺毋滥。
MIN_VIABLE_COVERAGE = 0.1

_JSONP_RE = re.compile(r"jsonpgz\((.*)\)")


# ── 纯函数（供单元测试） ──────────────────────────────────────────────

def parse_tencent_quotes(text: str) -> dict[str, dict]:
    """解析腾讯行情批量响应（GBK 文本）

    格式: v_sh600308="1~华泰股份~600308~3.34~3.29~...~20260828161437~0.05~1.52~...";
    字段: [1]名称 [3]最新价 [4]昨收 [30]时间 [32]涨跌幅%
    A股/ETF/指数/港股统一兼容（实测 2026-08-29：sh600308/sh510300/hk00981/sh000300）

    Returns:
        {code(纯数字): {name, price, prev_close, pct, time}}
    """
    out: dict[str, dict] = {}
    for line in (text or "").split(";"):
        line = line.strip()
        if not line or "=" not in line or not line.startswith("v_"):
            continue
        var, payload = line.split("=", 1)
        key = var[2:]  # 去 "v_"
        fields = payload.strip().strip('"').split("~")
        if len(fields) <= 32:
            continue
        # key 形如 sh600308 / hk00981 → 取纯数字代码
        code = key[2:] if not key[:2].isdigit() else key
        try:
            pct = float(fields[32])
            price = float(fields[3]) if fields[3] else None
            prev = float(fields[4]) if fields[4] else None
        except (ValueError, TypeError):
            continue
        out[code] = {
            "name": fields[1],
            "price": price,
            "prev_close": prev,
            "pct": pct,
            "time": fields[30] if len(fields) > 30 else "",
        }
    return out


def tencent_code(code: str, market: Optional[str] = None) -> str:
    """纯数字代码 → 腾讯带市场前缀代码

    - 6 位: 6/5 开头→sh（股票/沪ETF），0/1/3 开头→sz，4/8/9 开头→bj（尽力而为）
    - 5 位: 港股 hk 前缀
    - market: 显式指定市场（"sh"/"sz"/"hk"）。用于首位数字无法区分归属的
      场景：指数 000300（沪深300）属沪市，按首位 "0" 会误判为 sz，
      腾讯对 sz000300 返回 v_pv_none_match（查无此代码）。
      注意：不可把指数映射写进默认规则 —— "000001" 既是上证指数(sh)
      也是平安银行(sz)，默认规则必须服务个股，指数请显式传 market。
    """
    if market:
        return f"{market}{code}"
    if len(code) == 5 and code.isdigit():
        return f"hk{code}"
    if code.startswith("92"):
        return f"bj{code}"  # 北交所 920xxx（2026-09-12 复查：原归 sh 无效）
    if code and code[0] in ("5", "6", "9"):
        return f"sh{code}"
    if code and code[0] in ("0", "1", "2", "3"):
        return f"sz{code}"
    return f"bj{code}" if code else code


def parse_fundgz_jsonp(text: str) -> Optional[dict]:
    """解析天天基金估值 JSONP 响应

    格式: jsonpgz({"fundcode":"000001","name":"华夏成长","jzrq":"2026-08-27",
                   "dwjz":"1.0","gsz":"1.005","gszzl":"0.49","gztime":"2026-08-28 15:00"});
    反爬页返回 HTML → 正则不匹配 → None
    """
    m = _JSONP_RE.search(text or "")
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, ValueError):
        return None


def parse_tencent_fund_nav(text: str) -> dict[str, dict]:
    """解析腾讯基金净值批量响应（GBK 文本）

    格式: v_jj009033="009033~建信上海金ETF联接A~0.0000~0.0000~~1.8062~1.8062~1.2330~2026-11-26~";
    字段: [0]代码 [1]名称 [5]单位净值 [6]累计净值 [7]日涨跌幅% [8]净值日期

    与 fundgz 的差别（重要）：这是**官方净值**（收盘后公布），不是盘中估算。
    fundgz 下线后盘中估算无处可取，官方净值是当下最可靠的替代——
    至少能保证「名称/净值/涨跌」三件事正确，而不是留空或给假数字。
    """
    out: dict[str, dict] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("v_jj") or '"' not in line:
            continue
        try:
            body = line.split('"', 2)[1]
        except IndexError:
            continue
        parts = body.split("~")
        if len(parts) < 9:
            continue
        code = parts[0].strip()
        if not code:
            continue

        def _num(idx: int) -> Optional[float]:
            try:
                v = float(parts[idx])
            except (ValueError, IndexError):
                return None
            # 0.0 在腾讯表示"无数据"（盘中字段恒为 0），不能当真实净值
            return v if v != 0.0 else None

        nav = _num(5)
        if nav is None:
            continue
        out[code] = {
            "fundcode": code,
            "name": parts[1].strip(),
            "dwjz": nav,                      # 单位净值（对齐 fundgz 字段名）
            "ljjz": _num(6),                  # 累计净值
            "gszzl": _num(7),                 # 日涨跌幅%（对齐 fundgz 字段名）
            "jzrq": parts[8].strip() or None,  # 净值日期（对齐 fundgz 字段名）
            "source": "tencent_nav",
        }
    return out


def is_fundgz_dead() -> bool:
    """fundgz 是否已被判定永久下线（供健康快照与测试读取）"""
    return _fundgz_dead


def looks_like_html_error(text: str) -> bool:
    """fundgz 下线后的响应特征：HTTP 200 但内容是**东方财富的 404 页**

    判据要精确，不能「见到 HTML 就判下线」（2026-11-26）：
      · 下线页：`<title>页面未找到 - 东方财富网</title>`（所有代码一致，实测 3924 字节）
      · 反爬页：可能是别的拦截页（"blocked"/验证页），那属于风控，
        仍应走「盘中反爬 → 冷却」的既有逻辑，不能误判成永久下线。

    **编码坑**（实测踩到）：该响应是 GBK，而 requests 的 `r.text` 按
    UTF-8 猜测解码 → 中文变成 `é¡µé¢æªæ¾å°`，`"页面未找到"` 永远匹配不上，
    于是判定失效、每轮仍白打 24 次请求。这里同时认：
      · 解码后的中文（若调用方已正确解码）
      · GBK 原文的字节特征（UTF-8 误解码后的乱码前缀）
      · 结构特征（doctype html + title 标签 + 非 JSONP）
    """
    t = text or ""
    if not t.strip():
        return False
    # 1) 已正确解码：直接认中文
    if "页面未找到" in t:
        return True
    low = t[:600].lower()
    is_html = "<!doctype html" in low or "<html" in low
    if not is_html:
        return False
    # 2) GBK 被按 UTF-8 误解码：中文变成不可打印字节混杂的乱码，
    #    字面量匹配不可靠（实测 'é¡µé\x9d¢' 里夹着 \x9d）。
    #    改用**字节级**判据：东方财富 404 页的 GBK 原文必含「页面未找到」，
    #    其 GBK 字节为 b'\xd2\xb3\xc3\xe6\xce\xb4\xd5\xd2\xb5\xbd'。
    try:
        raw = t.encode("utf-8", "surrogateescape")
    except (UnicodeEncodeError, ValueError):
        raw = b""
    if b"\xd2\xb3\xc3\xe6\xce\xb4\xd5\xd2\xb5\xbd" in raw:
        return True
    # 兜底：乱码里若出现「页面未找到」经 UTF-8 误解码后的可打印片段
    for frag in ("é¡µé", "æªæ¾å", "ä¸æ¹è´¢å"):
        if frag in t:
            return True
    # 3) 结构特征兜底：东方财富 404 页同时满足「HTML + 无 JSONP + 无验证/风控特征」。
    #    不能只看 "有 title 就判下线"——那会把「请完成验证」这类反爬页也误判，
    #    导致真正的风控被当成永久失效、整条链路自己关掉。
    if "jsonpgz" in low:
        return False
    for bot_kw in ("验证", "captcha", "blocked", "访问频繁", "安全检测"):
        if bot_kw in t:
            return False
    return "<title" in low and ("404" in low or "not found" in low)


def compute_holdings_growth(
    holdings: list[tuple[str, Optional[float]]],
    stock_pct: dict[str, float],
    index_pct: Optional[float] = None,
    stock_position_ratio: Optional[float] = None,
) -> tuple[Optional[float], float, str]:
    """按持仓权重估算场外基金盘中涨跌幅

    Args:
        holdings: [(stock_code, 占净值百分比), ...] 最新季报持仓
        stock_pct: {stock_code: 今日涨跌幅%}
        index_pct: 沪深300 今日实时涨跌幅%（未披露股票部分的跟随）
        stock_position_ratio: 最新已生效季报的股票仓位（%），来自 fund_quarterly。
            有值时走仓位感知模型，取代原先"高覆盖归一 / 低覆盖按 60% 拍股票仓位"
            两个硬假设分支。

    Returns:
        (growth_pct, coverage, est_model)
        - "position_aware"：Σ(已披露权重×涨跌) + max(0, 股票仓位 − 覆盖率)×指数涨跌
          即未披露的股票部分跟随指数，债券/现金记零波动
        - 归一法 "normalized"（无季度仓位数据且 coverage ≥ 0.5）
        - 指数混合法 "index_blend"（无季度仓位数据且 coverage < 0.5 且指数可用）
        - 覆盖率 < MIN_VIABLE_COVERAGE → (None, coverage, "")  # 不产生假数字
        - 无可用持仓/行情 → (None, 0.0, "")
    """
    weighted_sum = 0.0
    weight_total = 0.0
    for code, ratio in holdings:
        if ratio is None or ratio <= 0:
            continue
        pct = stock_pct.get(code)
        if pct is None:
            continue
        weighted_sum += ratio * pct
        weight_total += ratio

    if weight_total <= 0:
        return None, 0.0, ""

    coverage = weight_total / 100.0
    # 覆盖率过低时不估值：结果实质是沪深300涨跌，与基金本身无关（假数字）
    if coverage < MIN_VIABLE_COVERAGE:
        return None, coverage, ""

    r_stock = (stock_position_ratio or 0.0) / 100.0
    if r_stock > 0 and index_pct is not None:
        # 覆盖率超过季报披露的股票仓位时残差取 0（该部分已全在 top10 里），
        # 不再外推，避免把整只基金放大成纯股票组合
        residual = max(0.0, r_stock - coverage)
        return weighted_sum / 100.0 + residual * index_pct, coverage, "position_aware"

    if coverage >= LOW_COVERAGE_THRESHOLD:
        return weighted_sum / weight_total, coverage, "normalized"

    # 低覆盖：未披露部分 60% 视为股票跟随指数，40% 视为债券/现金零波动
    if index_pct is not None:
        growth = weighted_sum / 100.0 + (1 - coverage) * INDEX_EQUITY_SHARE * index_pct
        return growth, coverage, "index_blend"

    # 低覆盖且指数涨跌不可用（东财熔断日）→ 返回不可用而非归一法。
    # 2026-11-12 实测教训：coverage=0.102 时归一法输出 = 唯一有行情的那只
    # 重仓股自身跌幅（如中际旭创 -7.1%），当日基金实际 -1.16%，偏差 5.9pp——
    # "宁可粗估"在单边大跌日会产出误导操作的假数字，比没有更有害。
    return None, coverage, ""


class FundRealtimeService:
    """基金实时净值预估 — OTC 主路径(fundgz→持仓自算) + ETF 透明分支"""

    # 类级共享缓存（一次快照服务全部基金）
    # 2026-09-12 复查：原四类缓存共用一个 _spot_ts，繁忙的 stock 流量
    # 会把 ETF/HK/指数缓存的"新鲜度"无限续期——分缓存时间戳
    _stock_spot_cache: Optional[dict[str, float]] = None
    _etf_spot_cache: Optional[dict[str, dict]] = None
    _hk_spot_cache: Optional[dict[str, float]] = None
    _index_pct_cache: Optional[float] = None
    _stock_ts: float = 0.0
    _etf_ts: float = 0.0
    _hk_ts: float = 0.0
    _index_ts: float = 0.0
    # A 股个股主力净流入（评审团资金面维度，2026-11-22）：东财全市场快照
    # 自带"主力净流入-净额"列——同一请求的衍生数据，零新增上游请求。
    # 腾讯/新浪降级源无此列，过期后不补（调用方如实降级为"资金面不可用"）。
    _stock_inflow_cache: Optional[dict[str, float]] = None
    _stock_inflow_ts: float = 0.0
    # 补锁：四类快照原来共用一把 _spot_lock，东财全市场刷新（60s+）期间
    # ETF/港股/指数全部排在同一把锁上；按快照类型分锁后互不阻塞
    # （每个方法只取自己的一把，无嵌套，不存在锁序问题）
    _spot_locks: dict[str, asyncio.Lock] = {}

    @classmethod
    def _spot_lock_for(cls, name: str) -> asyncio.Lock:
        """惰性建锁：类属性求值时事件循环尚未创建，不能在 class body 里 new"""
        lock = cls._spot_locks.get(name)
        if lock is None:
            lock = cls._spot_locks[name] = asyncio.Lock()
        return lock

    # 单基金估值缓存 {code: (ts, result_dict)}
    _estimate_cache: dict[str, tuple[float, dict]] = {}
    # fundgz 连续失败冷却时间戳
    _fundgz_fail_until: float = 0.0
    # 补缺代码的独立新鲜度时间戳 {"etf"/"stock"/"hk": {code: ts}}
    # 2026-09-29 审查 P0：腾讯按需补缺原样把全量快照的 _*_ts 续期，
    # 全市场其余 ~980 只被视作"刚刷新"，快路径能拿到 120s+ 老数据
    _spot_entry_ts: dict[str, dict[str, float]] = {}
    # 数据源熔断冷却 {source: fail_until_ts}
    _source_fail_until: dict[str, float] = {}
    # 最近一次快照的行情时点（"哪一天的涨跌"），随快照成功更新
    _spot_quote_time: str = ""
    _spot_quote_time_ts: Optional[datetime] = None

    # ── 熔断器 ──────────────────────────────────────────────────────────

    @staticmethod
    def _source_available(name: str) -> bool:
        return time.time() >= FundRealtimeService._source_fail_until.get(name, 0.0)

    @staticmethod
    def _mark_source_fail(name: str, reason: str = "") -> None:
        until = time.time() + SOURCE_FAIL_COOLDOWN
        prev = FundRealtimeService._source_fail_until.get(name, 0.0)
        FundRealtimeService._source_fail_until[name] = max(prev, until)
        logger.warning(
            f"数据源 [{name}] 熔断 {SOURCE_FAIL_COOLDOWN:.0f}s（防封禁）"
            + (f": {reason}" if reason else "")
        )
        # 2026-08-31 埋点：数据源熔断=被限流的最直接信号
        try:
            from backend.services.error_log_service import log_source_failure
            log_source_failure(
                module=f"realtime.{name}",
                message=f"数据源熔断 {SOURCE_FAIL_COOLDOWN:.0f}s" + (f": {reason}" if reason else ""),
                category="rate_limit",
                # 熔断是**防护机制按设计生效**，不是故障：标 warning 而非 error。
                # 原实现沿用默认 severity=error，线上 41 条 error 里绝大多数是这类
                # 「熔断 600s」，真正的故障反而被淹（2026-10-27 告警疲劳）。
                severity="warning",
            )
        except Exception:
            pass

    @staticmethod
    def _mark_source_ok(name: str) -> None:
        FundRealtimeService._source_fail_until.pop(name, None)

    # ── 行情时点（"涨跌是哪一天的"）────────────────────────────────────

    @staticmethod
    def _update_quote_time(raw: str = "", trusted: bool = False) -> None:
        """记录最近一次快照的行情时点

        raw 支持: 腾讯 14 位时间戳(20260828161437) / "YYYY-MM-DD HH:MM[:SS]"；
        trusted=True 表示行情源自带时间（可信，取更新者，周末不回退）；
        trusted=False 为服务器拉取时间（近似，仅在无记录时填写）。
        """
        raw = (raw or "").strip()
        ts = None
        if len(raw) == 14 and raw.isdigit():
            try:
                ts = datetime.strptime(raw, "%Y%m%d%H%M%S")
            except ValueError:
                ts = None
        elif raw:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    ts = datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    continue

        if ts is not None and trusted:
            cur = FundRealtimeService._spot_quote_time_ts
            if cur is None or ts > cur:
                FundRealtimeService._spot_quote_time = ts.strftime("%Y-%m-%d %H:%M")
                FundRealtimeService._spot_quote_time_ts = ts
        elif not FundRealtimeService._spot_quote_time:
            FundRealtimeService._spot_quote_time = now_beijing().strftime(
                "%Y-%m-%d %H:%M"
            )

    @staticmethod
    def get_spot_quote_time() -> str:
        return FundRealtimeService._spot_quote_time

    def __init__(self, db) -> None:
        self.db = db

    # ── 主入口 ──────────────────────────────────────────────────────────

    async def get_realtime(
        self,
        funds: list[Fund],
        force: bool = False,
    ) -> dict[str, dict]:
        """获取一批基金的实时估值（OTC 优先走 fundgz，失败持仓自算）

        Returns:
            {code: {code,name,source,nav_date,nav,estimated_nav,
                    growth_pct,quote_time,coverage,est_model}}
        """
        now = time.time()
        results: dict[str, dict] = {}
        pending: list[Fund] = []

        for f in funds:
            hit = FundRealtimeService._estimate_cache.get(f.code)
            if not force and hit and now - hit[0] < ESTIMATE_CACHE_TTL:
                # 副本返回：hints 会在缓存之后被 OTC 分支重写，共享同一
                # dict/list 会让上一轮的提示漏进这一轮（审查 P1）
                results[f.code] = FundRealtimeService._copy_estimate(hit[1])
            else:
                pending.append(f)

        if not pending:
            return results

        # ── OTC 场外（主路径）──
        otc_funds = [f for f in pending if guess_fund_type(f.code) != "etf"]
        if otc_funds:
            # 2026-08-30 修复：原逐只串行（60 只=60 次串行往返，页面请求
            # 等待数十秒），改并发（信号量 10，fundgz 为轻量接口）
            gz_sem = asyncio.Semaphore(10)

            async def _gz_one(fund: Fund):
                async with gz_sem:
                    return fund, await self._fetch_fundgz(fund.code)

            for fut in asyncio.as_completed([_gz_one(f) for f in otc_funds]):
                f, est = await fut
                if est is not None:
                    results[f.code] = {
                        "code": f.code,
                        "name": f.name or est.get("name", ""),
                        "source": "fundgz",
                        "nav_date": est.get("jzrq", ""),
                        "nav": _to_float(est.get("dwjz")),
                        "estimated_nav": _to_float(est.get("gsz")),
                        "growth_pct": _to_float(est.get("gszzl")),
                        "quote_time": est.get("gztime", ""),
                        "coverage": None,
                        "est_model": "official",
                    }
                    self._cache_estimate(f.code, results[f.code])

        # ── 腾讯官方净值（fundgz 下线后的主替代，2026-11-26）──
        # fundgz 已因监管要求下线（对所有代码返回 HTML 404 页），
        # 它拿不到的基金先走腾讯官方净值：这是**确定的官方数字**，
        # 比持仓自算的近似估值更可信，所以排在持仓自算之前。
        otc_missing = [f for f in otc_funds if f.code not in results]
        if otc_missing:
            nav_map = await self._fetch_tencent_nav([f.code for f in otc_missing])
            for f in otc_missing:
                est = nav_map.get(f.code)
                if not est:
                    continue
                results[f.code] = {
                    "code": f.code,
                    "name": f.name or est.get("name", ""),
                    "source": "tencent_nav",
                    "nav_date": est.get("jzrq") or "",
                    "nav": est.get("dwjz"),
                    # 官方净值没有「估算净值」，字段留空以区分数据性质
                    "estimated_nav": None,
                    "growth_pct": est.get("gszzl"),
                    "quote_time": est.get("jzrq") or "",
                    "coverage": None,
                    "est_model": "official_nav",
                }
                self._cache_estimate(f.code, results[f.code])

        # 仍未覆盖的场外基金 → 持仓自算（近似估值，兜底）
        otc_missing = [f for f in otc_funds if f.code not in results]
        if otc_missing:
            await self._fill_from_holdings(otc_missing, results)

        # ── 模块 A'/C'：场外交易提示 + 高低估区间（受 otc_hints_enabled 开关控制）──
        otc_hints_on = await _feature_flag(self.db, "otc_hints_enabled", default=True)
        if otc_hints_on:
            # 全部 OTC 基金（含 fundgz 命中的）都附加申购/赎回可执行性与估值区间提示
            try:
                from backend.services.index_valuation_service import (
                    IndexValuationService, OtcTradeStatusService,
                )
                # 无场外基金时跳过全量状态拉取（省资源）
                status_map = (
                    await OtcTradeStatusService.get_status_map() if otc_funds else {}
                )
                # 近似映射依赖估值缓存（1h TTL，乐咕日频数据日内一次）
                await IndexValuationService.get_valuations()
                in_trading_hours = _in_trading_hours()
                for f in otc_funds:
                    r = results.get(f.code)
                    if r is None:
                        continue
                    # 每轮重算并整体替换：旧实现 setdefault + extend 是在
                    # （可能命中缓存的）同一列表上追加 → 申购提示/择时提示
                    # 逐轮累积、且带着上一轮的交易时点（2026-09-29 审查 P1）
                    hints: list = []
                    r["hints"] = hints
                    # A': 申购/赎回可执行性 + 手续费
                    hints.extend(OtcTradeStatusService.trade_hints(f.code, status_map.get(f.code)))
                    # C': 高低估区间（直接映射 / 主动基金基准近似；固收+ 排除）
                    # 直接取调用方已传入的 ORM 字段，避免在异步路径内旁路同步读库
                    is_fixed_income = "固收+/偏债" in (getattr(f, "tags", None) or "")
                    v_hint = IndexValuationService.match_fund_hint(
                        f.name or "", getattr(f, "benchmark_text", None) or "",
                        is_fixed_income=is_fixed_income,
                    )
                    if v_hint:
                        hints.append(v_hint)
                    # A' 进阶：盘中估值显著偏离时的 15 点择时提示（未知价原则）
                    gp = r.get("growth_pct")
                    if in_trading_hours and gp is not None and abs(gp) >= 1.0:
                        if gp <= -1.0:
                            hints.append({
                                "type": "timing", "level": "info",
                                "message": f"盘中估算 {gp:+.2f}%——15:00 前申购按今日较低净值成交",
                            })
                        else:
                            hints.append({
                                "type": "timing", "level": "info",
                                "message": f"盘中估算 {gp:+.2f}%——15:00 前赎回按今日较高净值成交",
                            })
            except Exception as e:
                logger.warning(f"场外提示生成失败（不影响估值结果）: {e}")

        # ── ETF 场内（透明分支，真实价格非估算）──
        etf_funds = [f for f in pending if guess_fund_type(f.code) == "etf"]
        if etf_funds:
            spot = await self._get_etf_spot(codes=[f.code for f in etf_funds])
            if spot is not None:
                # 模块 A：场内交易提示（受 etf_hints_enabled 开关控制，估值行情保留）
                from backend.services.etf_signal_service import evaluate_etf_hints
                etf_hints_on = await _feature_flag(self.db, "etf_hints_enabled", default=True)
                for f in etf_funds:
                    row = spot.get(f.code)
                    if row:
                        results[f.code] = {
                            "code": f.code,
                            "name": f.name or row.get("name", ""),
                            "source": "etf_spot",
                            "nav_date": row.get("date", ""),
                            "nav": None,
                            "estimated_nav": row.get("price"),
                            "growth_pct": row.get("pct"),
                            "quote_time": row.get("time", ""),
                            "coverage": 1.0,
                            "est_model": "market_price",
                            "hints": evaluate_etf_hints(row) if etf_hints_on else [],
                        }
                        self._cache_estimate(f.code, results[f.code])

        return results

    # ── 数据源实现 ──────────────────────────────────────────────────────

    @staticmethod
    def _mark_spot_entries(ns: str, codes, ts: float) -> None:
        """记录腾讯按需补缺代码的独立新鲜度时间戳（分快照命名空间）"""
        bucket = FundRealtimeService._spot_entry_ts.setdefault(ns, {})
        for c in codes:
            bucket[c] = ts

    @staticmethod
    def _codes_fresh(ns: str, cache, ts_attr: str, codes, now: float) -> bool:
        """快路径判定：全局快照新鲜，或所需代码是被单独续期过的补缺项

        全量快照时间戳（_etf_ts/_stock_ts/_hk_ts）只描述整张快照，按需补缺
        不得替它续期；否则全市场旧数据会被当成"刚刷新"（审查 P0）。
        """
        if cache is None:
            return False
        if now - getattr(FundRealtimeService, ts_attr) < SPOT_CACHE_TTL:
            return True
        bucket = FundRealtimeService._spot_entry_ts.get(ns) or {}
        return bool(codes) and all(
            c in cache and now - bucket.get(c, 0.0) < SPOT_CACHE_TTL for c in codes
        )

    async def _get_etf_spot(
        self, codes: Optional[list[str]] = None
    ) -> Optional[dict[str, dict]]:
        """ETF 快照 → {code: {name,price,pct,time,date}}

        降级链: 东财 fund_etf_spot_em（全市场）→ 腾讯按需批量（场内基金
        行情与股票同接口，实测 sh510300 可用）。

        缓存口径（2026-09-29 审查 P0）：`_etf_ts` 只代表**全市场快照**的
        刷新时刻，腾讯按需补缺只给自己写入的代码记分代码时间戳；否则
        按需补 20 只就把其余 ~980 只的老数据标成"刚刷新"。
        """
        now = time.time()
        _cache = FundRealtimeService._etf_spot_cache
        # 快路径：全量快照新鲜且覆盖所需代码（codes=None 需全市场，
        # 腾讯按需写入的部分缓存不得冒充）；或所需代码全是未过期的补缺项
        if _cache is not None and (
            (
                now - FundRealtimeService._etf_ts < SPOT_CACHE_TTL
                and (codes is None and len(_cache) >= 1000
                     or codes is not None and all(c in _cache for c in codes))
            )
            or self._codes_fresh("etf", _cache, "_etf_ts", codes, now)
        ):
            return _cache

        async with FundRealtimeService._spot_lock_for("etf"):
            now = time.time()
            _cache = FundRealtimeService._etf_spot_cache
            if _cache is not None:
                missing = [c for c in (codes or []) if c not in _cache]
                # codes=None 要的是全市场快照：部分缓存无法靠按需补缺凑齐，
                # 直接落到下面的东财全量刷新分支
                if codes is None and len(_cache) < 1000:
                    missing = []
                if missing and self._source_available(TENCENT_SOURCE):
                    quotes = await self._get_tencent_quotes(missing)
                    if quotes:
                        for c, q in quotes.items():
                            _cache[c] = {
                                "name": q.get("name", ""), "price": q.get("price"),
                                "pct": q.get("pct"), "time": q.get("time", ""),
                                "date": "",
                                "iopv": None, "premium_discount": None,
                                "turnover_rate": None, "volume_ratio": None,
                                "main_inflow_pct": None, "amount": None,
                            }
                        # 只续期补缺项，不动全量快照时间戳
                        self._mark_spot_entries("etf", quotes.keys(), now)
                        logger.info(f"ETF 行情(腾讯补缺): +{len(quotes)} 只")
                    if all(c in _cache for c in (codes or [])):
                        return _cache
                elif not missing and (codes is not None or len(_cache) >= 1000):
                    return _cache

            if not self._source_available(EM_SOURCE):
                # 东财熔断 → 腾讯兜底（2026-10-19 修复）：榜单需要量价字段，
                # 腾讯按需只给 name/pct 不含量价 → codes=None 时原实现直接
                # 返回 None 是"东财挂了整个扫描就不可能"的死锁。
                # 按调用形态分流：codes=None（榜单要全市场量价）必须全链路；
                # codes=[少量]（仪表盘估值只要价和涨幅）走单批按需，别为 5 只
                # 基金付 34 批全市场扫描的代价。见 _get_etf_spot_degraded。
                return await self._get_etf_spot_degraded(codes, now)

            try:
                import akshare as ak
                from backend.data_sources.akshare_adapter import AKShareAdapter
                adapter = AKShareAdapter()
                df = await adapter._call(ak.fund_etf_spot_em, _max_attempts=2)
                if df is None or df.empty:
                    return None
                spot: dict[str, dict] = {}
                for _, row in df.iterrows():
                    code = str(row.get("代码", ""))
                    if not code:
                        continue
                    spot[code] = {
                        "name": str(row.get("名称", "")),
                        "price": _to_float(row.get("最新价")),
                        "pct": _to_float(row.get("涨跌幅")),
                        "time": str(row.get("更新时间", "")),
                        "date": str(row.get("数据日期", "")),
                        # 场内特有字段（2026-08-31 模块 A/B：折溢价/流动性/资金面）
                        "iopv": _to_float(row.get("IOPV实时估值")),
                        "premium_discount": _to_float(row.get("基金折价率")),
                        "turnover_rate": _to_float(row.get("换手率")),
                        "volume_ratio": _to_float(row.get("量比")),
                        "main_inflow_pct": _to_float(row.get("主力净流入-净占比")),
                        "amount": _to_float(row.get("成交额")),
                    }
                self._mark_source_ok(EM_SOURCE)
                FundRealtimeService._etf_spot_cache = spot
                FundRealtimeService._etf_ts = now
                logger.info(f"ETF 实时快照刷新: {len(spot)} 只")
                return spot
            except Exception as e:
                self._mark_source_fail(EM_SOURCE, str(e)[:80])

            # 东财刷新失败(非熔断,比如临时 RemoteDisconnected) → 与熔断分支
            # 同口径的腾讯兜底（按调用形态分流优先级）
            return await self._get_etf_spot_degraded(codes, now)

    async def _get_etf_spot_degraded(
        self, codes: Optional[list[str]], now: float
    ) -> Optional[dict[str, dict]]:
        """东财不可用时的腾讯兜底：按调用形态决定先走哪条链路

        为什么要分流（审查发现的性能回归）:
          - codes=None  → 榜单扫描，需要全市场量价字段 → 必须走全链路（34 批）
          - codes=[N 只] → 仪表盘估值只要 name/price/pct/time → 单批按需即可

        修复前两处失败分支都是"先全链路再按需"，导致东财熔断时仪表盘为了
        3~10 只 ETF 也要付一次全市场扫描（实测 5.2s → 按需 ~0.2s）。
        这里反过来：codes 给定时先按需，按需失败才退全链路（宁可慢也要有数）。
        """
        if codes:
            spot = await self._get_etf_spot_tencent_on_demand(codes, now)
            if spot:
                return spot
        if self._source_available(TX_ALL_SOURCE):
            full = await self._get_etf_spot_tencent_full()
            if full:
                return full
        # 腾讯两条链路都不通 → 末级雪球：只按代码补少量 ETF。
        # 全市场扫描（codes=None）不接雪球：那要几十个请求，风险与收益不对等，
        # 仍按下面的口径诚实返回 None。
        if codes and len(codes) <= XQ_MAX_CODES:
            spot = await self._get_etf_spot_xueqiu(codes, now)
            if spot:
                return spot
        # 全部不可用（或全链路覆盖不足）→ 诚实返回 None，
        # 由调用方出"快照不可用"提示，不做半张快照冒充全市场
        return None

    async def _get_etf_spot_tencent_on_demand(
        self, codes: list[str], now: float
    ) -> Optional[dict[str, dict]]:
        """腾讯按需报价：只取给定代码，**不**续期全量快照时间戳

        只填 name/price/pct/time（腾讯按需链路不含量价字段），够仪表盘估值
        用；榜单扫描必须走 _get_etf_spot_tencent_full。
        """
        if not codes or not self._source_available(TENCENT_SOURCE):
            return None
        quotes = await self._get_tencent_quotes(codes)
        if not quotes:
            return None
        spot = {
            c: {
                "name": q.get("name", ""),
                "price": q.get("price"),
                "pct": q.get("pct"),
                "time": q.get("time", ""),
                "date": "",
            }
            for c, q in quotes.items()
        }
        base = FundRealtimeService._etf_spot_cache or {}
        base.update(spot)
        FundRealtimeService._etf_spot_cache = base
        self._mark_spot_entries("etf", spot.keys(), now)
        logger.info(f"ETF 实时行情(腾讯按需): {len(spot)}/{len(codes)} 只")
        return spot

    async def _get_etf_spot_xueqiu(
        self, codes: list[str], now: float
    ) -> Optional[dict[str, dict]]:
        """雪球按需报价（降级链末级，2026-12-13）：东财、腾讯都不通时才用

        一个批量请求（≤50 只）。雪球批量行情没有 IOPV / 折溢价 / 量比，这几个
        字段留空，相关提示自动跳过。失败由 xueqiu_source 记 error_logs 并冷却
        600s，这里只返回 None，不碰东财 / 腾讯的熔断器。
        """
        from backend.data_sources import xueqiu_source

        if not codes or not xueqiu_source.available():
            return None
        try:
            quotes = await xueqiu_source.get_quotes(codes)
        except Exception:
            return None
        want = set(codes)
        spot = {
            c: {
                "name": q.get("name") or "",
                "price": q.get("price"),
                "pct": q.get("pct"),
                "time": q.get("time") or "",
                "date": q.get("date") or "",
                "iopv": None,
                "premium_discount": None,
                "turnover_rate": q.get("turnover_rate"),
                "volume_ratio": None,
                "main_inflow_pct": None,
                "amount": q.get("amount"),
                "source": XQ_SOURCE,
            }
            for c, q in quotes.items() if c in want
        }
        if not spot:
            return None
        base = FundRealtimeService._etf_spot_cache or {}
        base.update(spot)
        FundRealtimeService._etf_spot_cache = base
        # 只续期补缺项，不动全量快照时间戳（与腾讯按需同口径）
        self._mark_spot_entries("etf", spot.keys(), now)
        logger.info(f"ETF 实时行情(雪球): {len(spot)}/{len(codes)} 只")
        return base

    async def _get_etf_spot_tencent_full(self) -> Optional[dict[str, dict]]:
        """腾讯全市场 ETF 快照（2026-10-19 根因修复）→ 与 _get_etf_spot 同 schema

        数据源:
          清单: akshare fund_etf_fund_daily_em（fund.eastmoney.com 族，
                与被封禁的 push2delay 不同集群，实测可用）→ 全市场 1686 只
          行情: 腾讯 qt.gtimg.cn 批量 50/批 → name/price/pct/换手(f38)/
                量比(f49)/成交额(f37万→元)/主买占比((外盘−内盘)/总量)

        口径注记（数值细节见 backend/services/etf_spot_tencent.py 模块头）:
          - f38/f49 与东财口径一致（4 样本逐一相等）；
          - main_inflow_pct 实为主买占比，绝对值偏高 ~20pp，相对排名持平；
            前端「资金流入榜」文案相应改为「主买占优榜」；
          - iopv/premium_discount 恒 None → 折溢价提示自动跳过。

        熔断: TX_ALL_SOURCE 独立键——清单或行情单批失败率 > 50% 才熔断
              （共享 TENCENT_SOURCE 不动，防级联故障）。
        缓存: 成功时写入 _etf_spot_cache 且续期 _etf_ts（它就是一张完整的
              全市场快照，语义与东财版相同，可直接参与 60s TTL 共享）。
        """
        if not self._source_available(TX_ALL_SOURCE):
            return None

        import akshare as ak
        from backend.data_sources.akshare_adapter import AKShareAdapter
        from backend.services.etf_spot_tencent import (
            TX_BATCH_GAP, TX_BATCH_SIZE, TX_FAIL_RATIO, TX_TIMEOUT,
            parse_tencent_etf_batch, to_tencent_etf_code,
        )

        # 1. 全市场清单（fund.eastmoney.com 族未封禁）
        try:
            adapter = AKShareAdapter()
            df = await adapter._call(
                ak.fund_etf_fund_daily_em, _max_attempts=1, _timeout=25.0,
            )
        except Exception as e:
            self._mark_source_fail(TX_ALL_SOURCE, f"清单失败: {str(e)[:60]}")
            return None
        if df is None or df.empty:
            self._mark_source_fail(TX_ALL_SOURCE, "清单为空")
            return None
        codes = [c for c in df["基金代码"].astype(str) if c.isdigit()]
        names = dict(zip(df["基金代码"].astype(str), df["基金简称"]))
        if not codes:
            self._mark_source_fail(TX_ALL_SOURCE, "清单无可识别代码")
            return None

        # 2. 腾讯批量行情（批内独立容错，失败率过半才熔断）
        def _do_batch(codes_chunk: list[str]) -> dict[str, dict]:
            url = TENCENT_URL.format(
                codes=",".join(to_tencent_etf_code(c) for c in codes_chunk)
            )
            resp = requests.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
                timeout=TX_TIMEOUT,
            )
            resp.encoding = "gbk"
            return parse_tencent_etf_batch(resp.text)

        batches = [
            codes[i:i + TX_BATCH_SIZE]
            for i in range(0, len(codes), TX_BATCH_SIZE)
        ]
        spot: dict[str, dict] = {}
        failed = 0
        for chunk in batches:
            try:
                # 阻塞请求放线程，不卡事件循环
                rows = await asyncio.to_thread(_do_batch, chunk)
                if rows:
                    spot.update(rows)
            except Exception:
                failed += 1
            if len(chunk) == TX_BATCH_SIZE:   # 仅整批之间留间隔
                await asyncio.sleep(TX_BATCH_GAP)
        if not spot:
            self._mark_source_fail(TX_ALL_SOURCE, "行情全部批次失败")
            return None
        if failed / len(batches) > TX_FAIL_RATIO:
            # 有数据但过半失败：先交付可用部分，同时熔断下一轮的自动重试
            self._mark_source_fail(TX_ALL_SOURCE, f"{failed}/{len(batches)} 批失败")
        coverage = {c: v for c, v in spot.items() if c in names}
        rows_out = coverage or spot
        # 清单里给的名称优先（腾讯对某些 ETF 名称带后缀差异）
        for c, row in rows_out.items():
            nm = names.get(c)
            if nm:
                row["name"] = nm
            row["date"] = ""
            row["source"] = TX_ALL_SOURCE
        if len(rows_out) >= 1000:
            self._mark_source_ok(TX_ALL_SOURCE)
            FundRealtimeService._etf_spot_cache = rows_out
            FundRealtimeService._etf_ts = time.time()
            self._update_quote_time(
                next(iter(rows_out.values())).get("time", ""), trusted=True,
            )
            logger.info(
                f"ETF 实时快照刷新(腾讯全链路): {len(rows_out)}"
                f"/{len(codes)} 只 (batches={len(batches)} failed={failed})"
            )
            return rows_out
        # 覆盖太少（<1000）当部分失败处理，不冒充全市场快照
        self._mark_source_fail(
            TX_ALL_SOURCE, f"覆盖过少 {len(rows_out)}/{len(codes)}"
        )
        return None

    async def _get_stock_spot(
        self, codes: Optional[list[str]] = None
    ) -> Optional[dict[str, float]]:
        """A 股涨跌幅 → {code: 今日涨跌幅%}

        数据源降级链（2026-08-29 实测）:
        1. 东财 stock_zh_a_spot_em（快，一次请求全市场）
        2. 腾讯 qt.gtimg.cn 按需批量（codes 已知时，10 只一次请求，最轻量）
        3. 新浪 stock_zh_a_spot（全市场 70 页分页，最重，放最后）
        腾讯按需结果并入 60s 缓存。
        """
        now = time.time()
        # 快路径：缓存新鲜且覆盖全部所需代码（腾讯按需缓存是部分市场，
        # 必须做覆盖检查，否则 60s 内第二只基金会拿到不完整的 map）；
        # 全量快照过期时，仅当所需代码都是未过期的补缺项才直接命中
        cache = FundRealtimeService._stock_spot_cache
        if (
            cache is not None
            and all(c in cache for c in (codes or []))
            and (
                now - FundRealtimeService._stock_ts < SPOT_CACHE_TTL
                or self._codes_fresh("stock", cache, "_stock_ts", codes, now)
            )
        ):
            return cache

        async with FundRealtimeService._spot_lock_for("stock"):
            now = time.time()
            cache = FundRealtimeService._stock_spot_cache
            if cache is not None:
                missing = [c for c in (codes or []) if c not in cache]
                if not missing:
                    return cache
                # 缓存部分覆盖 → 腾讯按需补缺失代码
                if self._source_available(TENCENT_SOURCE):
                    tmap = await self._get_tencent_pct(missing)
                    if tmap:
                        cache.update(tmap)
                        # 只续期补缺项：全量快照时间戳 _stock_ts 不动
                        # （2026-09-29 审查 P0，与 ETF 路径同口径）
                        self._mark_spot_entries("stock", tmap.keys(), now)
                        logger.info(f"A 股行情(腾讯补缺): +{len(tmap)} 只")
                if not missing or now - FundRealtimeService._stock_ts < SPOT_CACHE_TTL:
                    return cache
                # 补缺后仍有缺口且全量快照已过期 → 继续走东财全量刷新

            import akshare as ak
            from backend.data_sources.akshare_adapter import AKShareAdapter
            adapter = AKShareAdapter()

            pct_map: Optional[dict[str, float]] = None

            # 1. 东财快照（首选；熔断中直接跳过不发请求）
            if self._source_available(EM_SOURCE):
                try:
                    df = await adapter._call(ak.stock_zh_a_spot_em, _max_attempts=2)
                    if df is not None and not df.empty:
                        pct_map = {}
                        for _, row in df.iterrows():
                            code = str(row.get("代码", ""))
                            pct = _to_float(row.get("涨跌幅"))
                            if code and pct is not None:
                                pct_map[code] = pct
                        self._mark_source_ok(EM_SOURCE)
                        # 东财 A 股快照无时间列，用服务器拉取时间近似（仅空时填）
                        self._update_quote_time()
                        # 顺带解析主力净流入（同一份 df，零新增请求；列缺失时置 None
                        # 让下游走"资金面不可用"而不是拿旧值当新值）
                        inflow: dict[str, float] = {}
                        for _, row in df.iterrows():
                            code = str(row.get("代码", ""))
                            v = _to_float(row.get("主力净流入-净额"))
                            if code and v is not None:
                                inflow[code] = v
                        FundRealtimeService._stock_inflow_cache = (
                            inflow if inflow else None
                        )
                        FundRealtimeService._stock_inflow_ts = (
                            now if inflow else 0.0
                        )
                        logger.info(f"A 股实时快照刷新(东财): {len(pct_map)} 只")
                except Exception as e:
                    self._mark_source_fail(EM_SOURCE, str(e)[:80])

            # 2. 腾讯按需批量（codes 已知时优先于新浪全市场：快且轻）
            if not pct_map and codes and self._source_available(TENCENT_SOURCE):
                tencent_map = await self._get_tencent_pct(codes)
                if tencent_map:
                    pct_map = tencent_map
                    logger.info(f"A 股实时行情(腾讯按需): {len(pct_map)}/{len(codes)} 只")

            # 3. 新浪全市场层已移除（2026-09-12 复查）：stock_zh_a_spot 需
            # 顺序抓 ~68 页，25s 上限下必超时——锁内空耗 25s + 孤儿线程
            # 继续对封禁敏感的新浪翻页。腾讯按需是有效末端层。

            if pct_map:
                FundRealtimeService._stock_spot_cache = pct_map
                FundRealtimeService._stock_ts = now
            return pct_map

    # 资金面只读接口（评审团/提示用，2026-11-22）——零新增请求：
    # A 股个股走东财快照衍生缓存，ETF 走已有 ETF 快照的 main_inflow_pct。
    # 缓存不可用时返回 None，调用方必须如实降级（不给假数字）。
    STOCK_INFLOW_TTL = 600.0  # 盘中资金流噪音大，10 分钟内有效

    @classmethod
    def get_stock_inflow(cls, codes: list[str]) -> Optional[dict[str, float]]:
        """A 股个股主力净流入（元）→ {code: net_inflow}；只读缓存不发请求"""
        cache = cls._stock_inflow_cache
        if not cache or time.time() - cls._stock_inflow_ts > cls.STOCK_INFLOW_TTL:
            return None
        out = {c: cache[c] for c in codes if c in cache}
        return out or None

    @classmethod
    def get_etf_inflow(cls, codes: list[str]) -> Optional[dict[str, float]]:
        """ETF 主力净流入占比（%）→ {code: pct}；只读 ETF 快照缓存不发请求"""
        cache = cls._etf_spot_cache
        if not cache:
            return None
        out: dict[str, float] = {}
        for c in codes:
            row = cache.get(c)
            v = row.get("main_inflow_pct") if row else None
            if v is not None:
                out[c] = v
        return out or None

    async def _get_hk_spot(
        self, codes: Optional[list[str]] = None
    ) -> Optional[dict[str, float]]:
        """港股涨跌幅（60s 缓存，尽力而为）→ {code: 今日涨跌幅%}

        降级链: 东财 stock_hk_spot_em（全市场）→ 腾讯按需批量（实测 hk00981 可用）。
        东财限连时腾讯按需只查所需港股（top10 场景 1~2 只一次请求）。
        """
        now = time.time()
        # 快路径：缓存新鲜且覆盖全部所需代码（腾讯按需缓存是部分市场）；
        # 全量快照过期时仅当所需代码都是未过期补缺项才命中
        cache = FundRealtimeService._hk_spot_cache
        if (
            cache is not None
            and all(c in cache for c in (codes or []))
            and (
                now - FundRealtimeService._hk_ts < SPOT_CACHE_TTL
                or self._codes_fresh("hk", cache, "_hk_ts", codes, now)
            )
        ):
            return cache

        async with FundRealtimeService._spot_lock_for("hk"):
            now = time.time()
            cache = FundRealtimeService._hk_spot_cache
            if cache is not None:
                missing = [c for c in (codes or []) if c not in cache]
                fresh = now - FundRealtimeService._hk_ts < SPOT_CACHE_TTL
                if fresh and not missing:
                    return cache
                if missing and self._source_available(TENCENT_SOURCE):
                    tmap = await self._get_tencent_pct(missing)
                    if tmap:
                        cache.update(tmap)
                        # 只续期补缺项，不替全量快照续期（审查 P0）
                        self._mark_spot_entries("hk", tmap.keys(), now)
                        logger.info(f"港股行情(腾讯补缺): +{len(tmap)} 只")
                still_missing = [c for c in (codes or []) if c not in cache]
                if not still_missing and (fresh or codes is not None):
                    return cache

            if not self._source_available(EM_SOURCE):
                # 东财熔断 → 腾讯按需
                if codes and self._source_available(TENCENT_SOURCE):
                    tencent_map = await self._get_tencent_pct(codes)
                    if tencent_map:
                        FundRealtimeService._hk_spot_cache = tencent_map
                        FundRealtimeService._hk_ts = time.time()
                        logger.info(f"港股实时行情(腾讯按需): {len(tencent_map)}/{len(codes)} 只")
                        return tencent_map
                return None

            try:
                import akshare as ak
                from backend.data_sources.akshare_adapter import AKShareAdapter
                adapter = AKShareAdapter()
                df = await adapter._call(ak.stock_hk_spot_em, _max_attempts=1)
                if df is None or df.empty:
                    return None
                hk_map: dict[str, float] = {}
                for _, row in df.iterrows():
                    code = str(row.get("代码", "")).zfill(5)
                    pct = _to_float(row.get("涨跌幅"))
                    if code and pct is not None:
                        hk_map[code] = pct
                self._mark_source_ok(EM_SOURCE)
                FundRealtimeService._hk_spot_cache = hk_map
                FundRealtimeService._hk_ts = now
                logger.info(f"港股实时快照刷新: {len(hk_map)} 只")
                return hk_map
            except Exception as e:
                self._mark_source_fail(EM_SOURCE, str(e)[:80])
                # 东财失败 → 腾讯按需
                if codes and self._source_available(TENCENT_SOURCE):
                    tencent_map = await self._get_tencent_pct(codes)
                    if tencent_map:
                        FundRealtimeService._hk_spot_cache = tencent_map
                        FundRealtimeService._hk_ts = time.time()
                        logger.info(f"港股实时行情(腾讯按需): {len(tencent_map)}/{len(codes)} 只")
                        return tencent_map
                return None

    async def _get_index_pct(self) -> Optional[float]:
        """沪深300 实时涨跌幅%（60s 缓存，低覆盖混合法用）"""
        now = time.time()
        if (
            FundRealtimeService._index_pct_cache is not None
            and now - FundRealtimeService._index_ts < SPOT_CACHE_TTL
        ):
            return FundRealtimeService._index_pct_cache

        async with FundRealtimeService._spot_lock_for("index"):
            now = time.time()
            if (
                FundRealtimeService._index_pct_cache is not None
                and now - FundRealtimeService._index_ts < SPOT_CACHE_TTL
            ):
                return FundRealtimeService._index_pct_cache

            if not self._source_available(EM_SOURCE):
                # 东财熔断 → 腾讯
                if self._source_available(TENCENT_SOURCE):
                    # 指数必须显式指定沪市：tencent_code 按首位 "0" 会判成 sz，
                    # 腾讯对 sz000300 返回 v_pv_none_match。同时 trip_breaker=False，
                    # 指数取不到只降低混合法精度，不该熔断共享源连累个股行情。
                    pct_map = await self._get_tencent_pct(
                        ["000300"], market="sh", trip_breaker=False
                    )
                    if "000300" in pct_map:
                        FundRealtimeService._index_pct_cache = pct_map["000300"]
                        FundRealtimeService._index_ts = time.time()
                        return pct_map["000300"]
                return None

            try:
                import akshare as ak
                from backend.data_sources.akshare_adapter import AKShareAdapter
                adapter = AKShareAdapter()
                df = await adapter._call(ak.stock_zh_index_spot_em, symbol="沪深重要指数", _max_attempts=2)
                if df is None or df.empty:
                    return None
                # 按代码精确取沪深300（000300）：名称模糊匹配会命中"沪深300指数ETF"
                # 等一堆同名前缀条目，iloc[0] 取到谁是运气
                row = df[df["代码"].astype(str).str.strip() == "000300"]
                if row.empty:
                    row = df[df["名称"].astype(str).str.strip() == "沪深300"]
                if row.empty:
                    return None
                pct = _to_float(row.iloc[0].get("涨跌幅"))
                self._mark_source_ok(EM_SOURCE)
                FundRealtimeService._index_pct_cache = pct
                FundRealtimeService._index_ts = now
                return pct
            except Exception as e:
                self._mark_source_fail(EM_SOURCE, str(e)[:80])
                if self._source_available(TENCENT_SOURCE):
                    # 指数必须显式指定沪市：tencent_code 按首位 "0" 会判成 sz，
                    # 腾讯对 sz000300 返回 v_pv_none_match。同时 trip_breaker=False，
                    # 指数取不到只降低混合法精度，不该熔断共享源连累个股行情。
                    pct_map = await self._get_tencent_pct(
                        ["000300"], market="sh", trip_breaker=False
                    )
                    if "000300" in pct_map:
                        FundRealtimeService._index_pct_cache = pct_map["000300"]
                        FundRealtimeService._index_ts = time.time()
                        return pct_map["000300"]
                return None

    async def _get_tencent_quotes(
        self, codes: list[str], market: Optional[str] = None,
        trip_breaker: bool = True,
    ) -> dict[str, dict]:
        """腾讯行情按需批量查询（熔断保护）→ {纯数字code: {name,price,pct,...}}

        market: 显式市场前缀（指数等首位数字无法区分归属时必须传）
        trip_breaker: 失败时是否熔断整个腾讯源。可选指标（如沪深300）
            应传 False —— 它取不到只影响低覆盖混合法精度，若因此熔断
            共享源会连累 ETF/个股行情（2026-09-02 实测的级联故障）。

        稳定源：无需鉴权、单次请求、覆盖 A股/ETF/港股/指数（2026-08-29 实测）。
        按需模式只查所需代码（top10 场景 10 只一次请求），比全市场分页轻量得多。
        """
        if not codes:
            return {}
        if not self._source_available(TENCENT_SOURCE):
            return {}

        batches = [
            codes[i:i + TENCENT_BATCH_SIZE]
            for i in range(0, len(codes), TENCENT_BATCH_SIZE)
        ]

        def _do_request(url: str) -> str:
            # 腾讯接口无 UA 时是 python-requests 指纹，易被封
            resp = requests.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
                timeout=FUNDGZ_TIMEOUT,
            )
            resp.encoding = "gbk"
            return resp.text

        async def _fetch_batch(batch: list[str]) -> dict[str, dict]:
            """单批取数：失败重试，全败返回空 dict（不向外抛异常）

            关键：异常必须在批内终结。若抛到外层，56 批中的一次抖动
            会让调用方把整个腾讯源熔断 600s → 全池基金无估值。
            """
            url = TENCENT_URL.format(
                codes=",".join(tencent_code(c, market) for c in batch)
            )
            for attempt in range(TENCENT_BATCH_RETRY):
                try:
                    text = await asyncio.to_thread(_do_request, url)
                    return parse_tencent_quotes(text)
                except Exception:
                    if attempt == TENCENT_BATCH_RETRY - 1:
                        return {}
                    await asyncio.sleep(0.3 * (attempt + 1))
            return {}

        sem = asyncio.Semaphore(TENCENT_MAX_CONCURRENCY)

        async def _guarded(batch: list[str]) -> dict[str, dict]:
            async with sem:
                return await _fetch_batch(batch)

        gathered = await asyncio.gather(
            *[_guarded(b) for b in batches], return_exceptions=True
        )

        all_quotes: dict[str, dict] = {}
        failed = 0
        for item in gathered:
            if isinstance(item, Exception) or not item:
                failed += 1
                continue
            all_quotes.update(item)

        # 熔断判定改为"失败批次占比"：仅全败或过半失败才熔断。
        # 部分批次失败属正常网络抖动，其余批次数据照常可用，
        # 不应因此把稳定源封 600s（原策略：一批异常即整体熔断）。
        if batches and (
            failed == len(batches)
            or failed / len(batches) > TENCENT_FAIL_RATIO
        ):
            if trip_breaker:
                self._mark_source_fail(TENCENT_SOURCE, f"{failed}/{len(batches)} 批失败")
            else:
                # 可选路径（如指数指标）取数失败：只告警，绝不熔断共享源。
                # 否则一次指数查询失败会连累 ETF/个股行情（2026-09-02 级联故障）。
                logger.warning(
                    f"腾讯行情 {failed}/{len(batches)} 批失败（可选路径，不熔断共享源）"
                )
        else:
            self._mark_source_ok(TENCENT_SOURCE)

        if all_quotes:
            # 腾讯响应自带行情时间（14 位），是"涨跌是哪天的"最可信来源
            first = next(iter(all_quotes.values()), None)
            if first:
                self._update_quote_time(first.get("time", ""), trusted=True)
        return all_quotes

    async def _get_tencent_pct(
        self, codes: list[str], market: Optional[str] = None,
        trip_breaker: bool = True,
    ) -> dict[str, float]:
        """腾讯行情涨跌幅简化版 → {code: pct%}

        market/trip_breaker 透传给 _get_tencent_quotes，语义见其文档。
        """
        quotes = await self._get_tencent_quotes(
            codes, market=market, trip_breaker=trip_breaker
        )
        return {c: q["pct"] for c, q in quotes.items() if q.get("pct") is not None}

    async def _fetch_tencent_nav(self, codes: list[str]) -> dict[str, dict]:
        """批量取腾讯官方净值（fundgz 下线后的主数据源，2026-11-26）

        与 fundgz 的本质差别：这是**收盘后的官方净值**，不是盘中估算。
        fundgz 因监管下线后，盘中估算无处可取；官方净值是当下最可靠的替代，
        至少保证「名称 / 净值 / 净值日期 / 日涨跌」四件事正确，
        而不是留空或拿持仓自算出个近似值。

        批量查询（单次 ≤50 个代码），比逐只请求省 98% 的往返，
        也大幅降低被限流的概率。
        """
        if not codes:
            return {}
        out: dict[str, dict] = {}
        for i in range(0, len(codes), TENCENT_FUND_BATCH):
            chunk = codes[i:i + TENCENT_FUND_BATCH]
            query = ",".join(f"jj{c}" for c in chunk)
            url = "https://qt.gtimg.cn/q=" + query

            def _do() -> str:
                resp = requests.get(
                    url,
                    headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                      "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
                        "Referer": "https://fund.eastmoney.com/",
                    },
                    timeout=TENCENT_TIMEOUT,
                )
                # 腾讯返回 GBK 编码
                return resp.content.decode("gbk", "replace")

            try:
                text = await asyncio.to_thread(_do)
                out.update(parse_tencent_fund_nav(text))
            except Exception as e:  # noqa: BLE001 - 单批失败不影响其它批
                logger.warning(f"腾讯基金净值批量取数失败({len(chunk)} 只): {e}")
        return out

    async def _fetch_fundgz(self, code: str) -> Optional[dict]:
        """天天基金估值 JSONP（失败进入 5 分钟冷却，防反爬穿透）

        只在冷却期外逐基金请求；全池 OTC 基金由调用方在冷却时整批跳过。

        2026-11-26：fundgz 已被监管下线（对任意代码返回 HTML 404 页），
        探测到后置 _fundgz_dead，本进程内不再请求。
        """
        global _fundgz_dead
        now = time.time()
        # 已判定接口下线 → 一次都不再请求（2026-11-26）。
        # 否则 24 只基金每轮都要打 24 次必然失败的请求，纯属浪费且增加
        # 被上游风控记住的风险。下线是政策性的，本进程内不会自己恢复。
        if _fundgz_dead:
            return None
        # 冷却只在盘中生效：收盘后 fundgz 本就不给估值，没必要拦，也不该让
        # 上一交易时段残留的冷却挡住次日开盘（2026-10-21）
        if _in_trading_hours() and now < FundRealtimeService._fundgz_fail_until:
            return None
        try:
            url = FUNDGZ_URL.format(code=code)

            def _do_request_full() -> tuple[str, Optional[dict]]:
                resp = requests.get(
                    url,
                    headers={
                        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
                        "Referer": "https://fund.eastmoney.com/",
                    },
                    timeout=FUNDGZ_TIMEOUT,
                )
                return resp.text, parse_fundgz_jsonp(resp.text)

            text, data = await asyncio.to_thread(_do_request_full)
            if data and data.get("gszzl") is not None:
                return data
            if "jsonpgz" in text:
                # 有效 JSONP 但无估值（货基/暂停估值/QDII）→ 不冷却，仅跳过该基金
                # 2026-08-30 修复：原先任何空数据都触发整池冷却，
                # 一只特殊基金会把全池官方估值关停一整天
                logger.info(f"fundgz 无估值数据(code={code})，跳过该基金")
                return None
            # 无 jsonpgz 标记的三种情况必须区分（2026-11-26 重新定性）：
            #
            # ① **接口已永久下线**（真实情况）：HTTP 200 + HTML「页面未找到」。
            #    天天基金应监管要求下线「基金实时估值」，对任意代码都返回这个页。
            #    原实现把它当成「反爬拦截」，于是每天刷一条 category=rate_limit
            #    的误导日志，排查时方向全错（会去查代理/换 UA，实际是政策下线）。
            #    → 置 _fundgz_dead，本进程内不再请求，日志降级为 info 且只说一次。
            #
            # ② 收盘后正常无估值：按收盘常态跳过，不冷却。
            #
            # ③ 盘中真被反爬：才进冷却。
            if looks_like_html_error(text):
                if not _fundgz_dead:
                    _fundgz_dead = True
                    logger.warning(
                        "fundgz 接口已下线（返回 HTML 404 页）——"
                        "天天基金应监管要求下线基金实时估值，"
                        "后续改用腾讯官方净值，本进程内不再请求 fundgz"
                    )
                    try:
                        from backend.services.error_log_service import log_source_failure
                        log_source_failure(
                            module="realtime.fundgz",
                            message="fundgz 实时估值接口已下线（监管要求），已降级为腾讯官方净值",
                            category="dependency", severity="info",
                            detail=f"first_code={code}; 返回 HTML 404 页而非 JSONP",
                        )
                    except Exception:
                        pass
                return None

            if not _in_trading_hours():
                logger.info(
                    f"fundgz 非盘中返回无估值页(code={code})——按收盘常态跳过，不冷却"
                )
                return None
            # 盘中无 jsonpgz 标记 → 判为反爬，进入冷却；check-and-set 保证并发 10 路里
            # 只有首个触发者进入冷却并埋点（消息不含 code，命中 store 节流），
            # 一次触发不再刷 10 条重复日志
            if now >= FundRealtimeService._fundgz_fail_until:
                FundRealtimeService._fundgz_fail_until = time.time() + FUNDGZ_FAIL_COOLDOWN
                logger.info(f"fundgz 反爬拦截(code={code})，进入 {FUNDGZ_FAIL_COOLDOWN}s 冷却")
                try:
                    from backend.services.error_log_service import log_source_failure
                    log_source_failure(
                        module="realtime.fundgz",
                        message="fundgz 反爬拦截，进入冷却",
                        category="rate_limit", severity="warning",
                        detail=f"first_code={code}",
                    )
                except Exception:
                    pass
            return None
        except Exception as e:
            # 非盘中（收盘/周末/节假日）的失败不续期冷却：fundgz 此时本就没有估值，
            # 反复续期会让次日开盘后仍被冷却挡住（2026-10-21 线上问题）
            if _in_trading_hours() and now >= FundRealtimeService._fundgz_fail_until:
                FundRealtimeService._fundgz_fail_until = now + FUNDGZ_FAIL_COOLDOWN
            logger.warning(f"fundgz 请求失败(code={code}): {e}")
            return None

    async def _fill_from_holdings(
        self, funds: list[Fund], results: dict[str, dict]
    ) -> None:
        """持仓×个股快照自算估值（OTC 主力兜底路径）

        一次查询所有待估基金的最新季度持仓 + 一份全市场个股快照，
        避免 N+1 网络请求。持仓同时覆盖 A 股（6 位代码）与港股（5 位代码），
        两个行情源分别取数后合并，任一源熔断时另一个仍可用于估算。
        """
        from sqlalchemy import select
        from backend.models.fund_holding import FundHolding

        fund_ids = [f.id for f in funds]
        quarter_stmt = (
            select(FundHolding.fund_id, FundHolding.quarter_label)
            .where(FundHolding.fund_id.in_(fund_ids))
            .distinct()
        )
        rows = (await self.db.execute(quarter_stmt)).all()

        latest_q: dict[int, str] = {}
        for fid, qlabel in rows:
            if fid not in latest_q or qlabel > latest_q[fid]:
                latest_q[fid] = qlabel

        if not latest_q:
            # 2026-09-12 复查：新导入基金（未跑 refresh-details）原静默缺失，
            # 用户无法区分"估算不可用"与"漏算"——返回占位标注原因
            # 2026-10-21：区分「没有持仓」与「非盘中本就没有估值」两种情况，
            # 收盘后提示用户去刷新详情是误导（刷新也刷不出盘中估值）
            reason = (
                "暂无持仓数据——请先在基金池页执行「刷新详情」"
                if _in_trading_hours()
                else "非盘中时段：无实时估值（收盘后 fundgz 不提供估值，"
                     "且本地无季度持仓可用于自算）"
            )
            for f in funds:
                results[f.code] = {
                    "code": f.code, "name": f.name or "",
                    "source": "unavailable", "nav_date": "", "nav": None,
                    "estimated_nav": None, "growth_pct": None,
                    "quote_time": "", "coverage": None, "est_model": None,
                    "error": reason,
                }
            logger.info(f"持仓自算: {len(funds)} 只基金无持仓数据，返回占位")
            return

        hold_stmt = select(FundHolding).where(
            FundHolding.fund_id.in_(list(latest_q.keys()))
        )
        holdings_rows = (await self.db.execute(hold_stmt)).scalars().all()

        by_fund: dict[int, list[tuple[str, Optional[float]]]] = {}
        # 每只基金最新季度的持仓抓取时间（判定陈旧用）
        holdings_created: dict[int, object] = {}
        for h in holdings_rows:
            if latest_q.get(h.fund_id) == h.quarter_label:
                by_fund.setdefault(h.fund_id, []).append((h.stock_code, h.ratio))
                prev = holdings_created.get(h.fund_id)
                if prev is None or (h.created_at and h.created_at > prev):
                    holdings_created[h.fund_id] = h.created_at

        if not by_fund:
            return

        positions = await self._latest_stock_positions(list(by_fund.keys()))

        # 收集所需个股代码 → 快照降级链可用腾讯按需（只查所需，轻量）。
        # 5 位纯数字代码为港股（A 股 6 位），需走港股行情接口；
        # 与 get_top10_changes 的口径保持一致，否则含港股的基金覆盖率被拉低、
        # 纯港股基金直接返回 None。
        needed_codes = sorted({c for holdings in by_fund.values() for c, _ in holdings})
        hk_codes = [c for c in needed_codes if len(c) == 5 and c.isdigit()]
        a_codes = [c for c in needed_codes if c not in hk_codes]

        # 合并 A 股 + 港股行情：任一源熔断时另一个仍可用，
        # 不再因 A 股源失败而整批放弃（原逻辑 `if not stock_pct: return`）
        pct_map: dict[str, float] = {}
        if a_codes:
            stock_pct = await self._get_stock_spot(codes=a_codes)
            if stock_pct:
                pct_map.update(stock_pct)
        if hk_codes:
            hk_pct = await self._get_hk_spot(codes=hk_codes)
            if hk_pct:
                pct_map.update(hk_pct)
        if not pct_map:
            logger.info(
                f"持仓自算: 行情快照为空（A股 {len(a_codes)} 只 / "
                f"港股 {len(hk_codes)} 只均取不到），跳过"
            )
            return
        index_pct = await self._get_index_pct()

        for f in funds:
            holdings = by_fund.get(f.id)
            if not holdings:
                continue
            growth, coverage, model = compute_holdings_growth(
                holdings, pct_map, index_pct,
                stock_position_ratio=positions.get(f.id),
            )
            if growth is None:
                # 2026-11-12：低覆盖且无指数不再出归一假数字——给 unavailable 占位，
                # 前端能区分"估算不可用"与"这只基金被漏算"
                results[f.code] = {
                    "code": f.code, "name": f.name or "",
                    "source": "unavailable", "nav_date": "", "nav": None,
                    "estimated_nav": None, "growth_pct": None,
                    "quote_time": FundRealtimeService._spot_quote_time,
                    "coverage": round(coverage, 3), "est_model": None,
                    "error": (
                        f"持仓行情覆盖不足（{coverage:.0%}）且指数涨跌不可用，"
                        "估算会产生误导性数字——今日不提供该基金盘中估值"
                    ),
                }
                continue
            row = {
                "code": f.code,
                "name": f.name or "",
                "source": "holdings_est",
                "nav_date": "",
                "nav": None,
                "estimated_nav": None,
                "growth_pct": round(growth, 2),
                "quote_time": FundRealtimeService._spot_quote_time,
                "coverage": round(coverage, 3),
                "est_model": model,
            }
            # 持仓数据陈旧要显式告知：季报持仓本身是季度快照，若抓取时间已过去
            # 多日（长时间没跑「刷新详情」），估算失真会明显放大（2026-10-21）
            stale_days = _holdings_stale_days(latest_q.get(f.id), holdings_created)
            if stale_days is not None and stale_days > HOLDINGS_STALE_DAYS:
                row["stale_days"] = stale_days
                row["error"] = (
                    f"持仓数据已 {stale_days} 天未更新，估算可能有偏差——"
                    f"建议在基金池页执行「刷新详情」"
                )
            results[f.code] = row
            self._cache_estimate(f.code, results[f.code])
        # 行情时点兜底填充（腾讯路径已在快照成功时记录可信时间）
        FundRealtimeService._update_quote_time()

    async def _latest_stock_positions(self, fund_ids: list[int]) -> dict[int, float]:
        """各基金最新「已生效」季报的股票仓位（%）—— 仓位感知估值的输入

        生效判定与第零层质量过滤一致（effective_date <= 今天）：季报要等披露后
        才能用，否则盘中估值会引用尚未公开的数据。取不到返回空 dict，
        compute_holdings_growth 自动退回原归一/混合法。
        """
        from sqlalchemy import select
        from backend.models.fund_quarterly import FundQuarterly

        if not fund_ids:
            return {}
        today = now_beijing().date().isoformat()
        rows = (await self.db.execute(
            select(
                FundQuarterly.fund_id,
                FundQuarterly.report_date,
                FundQuarterly.stock_position_ratio,
            )
            .where(
                FundQuarterly.fund_id.in_(fund_ids),
                FundQuarterly.stock_position_ratio.isnot(None),
                FundQuarterly.effective_date <= today,
            )
            .order_by(FundQuarterly.fund_id, FundQuarterly.report_date)
        )).all()
        out: dict[int, float] = {}
        for fid, _report_date, ratio in rows:  # 升序遍历，最后一条即最新
            out[fid] = ratio
        return out

    # ── 缓存 ────────────────────────────────────────────────────────────

    @staticmethod
    def _snapshot_estimate(data: dict) -> dict:
        """估值结果入缓存前的独立快照

        入缓存的是 results[code] 本身，而 OTC 提示分支随后仍会在同一个 dict
        上挂 hints —— 共享引用会让缓存与本轮输出互相改写（审查 P1）。
        """
        snap = dict(data)
        if isinstance(snap.get("hints"), list):
            snap["hints"] = list(snap["hints"])
        return snap

    @staticmethod
    def _copy_estimate(data: dict) -> dict:
        out = dict(data)
        if isinstance(out.get("hints"), list):
            out["hints"] = list(out["hints"])
        return out

    @staticmethod
    def _cache_estimate(code: str, data: dict) -> None:
        FundRealtimeService._estimate_cache[code] = (
            time.time(),
            FundRealtimeService._snapshot_estimate(data),
        )

    @classmethod
    def peek_cached_nav(cls, codes: list[str],
                        max_age_seconds: Optional[float] = None) -> dict[str, dict]:
        """只读估值缓存 —— **绝不触发上游请求**（Q10 权重口径的红线）

        调仓权重需要"最新净值"来反映浮盈浮亏，但为权重逐只拉净值等于给每轮分析
        凭空加 N 次上游调用，与防封禁预算直接冲突。所以这里只取已经算好的缓存：
        仪表盘/详情页刚看过的那只命中，没看过就落空，由调用方回退到成本市值。

        Args:
            codes: 基金代码列表
            max_age_seconds: 新鲜度上限，None = 不限（权重不需要 180s 精度）。
                过老的条目多半说明估值链路已断，回退成本市值更诚实。
        Returns:
            {code: 估值副本} — 未命中或超龄的代码不出现在结果里
        """
        now = time.time()
        out: dict[str, dict] = {}
        for code in codes:
            hit = cls._estimate_cache.get(str(code))
            if not hit:
                continue
            if max_age_seconds is not None and now - hit[0] > max_age_seconds:
                continue
            out[str(code)] = cls._copy_estimate(hit[1])
        return out

    # ── 报告项：前十大持仓涨跌 ──────────────────────────────────────────

    async def get_top10_changes(self, fund_id: int) -> list[dict]:
        """最新季报前十大持仓的当日涨跌（供报告 top10_change 项使用）

        Returns:
            [{"stock_name","stock_code","ratio","pct"}] — pct 为 None 表示
            行情未取到（停牌/港股/数据缺失）
        """
        from backend.services.fund_holding_service import get_latest_holdings

        holdings = await get_latest_holdings(self.db, fund_id, limit=10)
        if not holdings:
            return []

        # 5 位纯数字代码视为港股（A股为 6 位）
        hk_codes = [
            h.stock_code for h in holdings
            if len(h.stock_code) == 5 and h.stock_code.isdigit()
        ]
        a_codes = [h.stock_code for h in holdings if h.stock_code not in hk_codes]

        stock_pct = (await self._get_stock_spot(codes=a_codes)) or {}

        hk_pct: dict[str, float] = {}
        if hk_codes:
            hk_spot = await self._get_hk_spot(codes=hk_codes)
            if hk_spot:
                hk_pct = hk_spot

        def _lookup(code: str) -> Optional[float]:
            if code in stock_pct:
                return stock_pct[code]
            return hk_pct.get(code)

        result = []
        for h in holdings:
            result.append({
                "stock_name": h.stock_name,
                "stock_code": h.stock_code,
                "ratio": h.ratio,
                "pct": _lookup(h.stock_code),
            })
        # 行情时点兜底填充（腾讯路径已在快照成功时记录）
        FundRealtimeService._update_quote_time()
        return result


def _to_float(v) -> Optional[float]:
    """安全转 float（''/'—'/None/NaN → None）"""
    if v is None:
        return None
    try:
        f = float(v)
        return f if f == f else None  # NaN 检查
    except (ValueError, TypeError):
        return None


def _holdings_stale_days(quarter_label, created_at) -> Optional[int]:
    """持仓抓取时间距今天数（取不到返回 None，不误报）"""
    if created_at is None:
        return None
    try:
        from backend.utils.timezone import now_beijing
        ts = created_at
        ref = now_beijing()
        # 库里 created_at 是 naive 北京时间；若带时区则统一去掉再比，
        # 避免 naive/aware 相减直接抛 TypeError（2026-10-21）
        if ts.tzinfo is not None:
            ts = ts.replace(tzinfo=None)
        if ref.tzinfo is not None:
            ref = ref.replace(tzinfo=None)
        return max(0, (ref - ts).days)
    except Exception:
        return None


def _in_trading_hours() -> bool:
    """A 股盘中（周一~周五 09:30-11:30 / 13:00-15:00，按北京时间）"""
    from datetime import datetime, timezone, timedelta
    bj = datetime.now(timezone(timedelta(hours=8)))
    if bj.weekday() >= 5:
        return False
    mins = bj.hour * 60 + bj.minute
    return (570 <= mins < 690) or (780 <= mins < 900)


async def _feature_flag(db, key: str, default: bool = True) -> bool:
    """读 system_config 功能开关（缺省开）"""
    try:
        from sqlalchemy import select as _select
        from backend.models.system_config import SystemConfig as _SC
        row = (await db.execute(
            _select(_SC).where(_SC.config_key == key)
        )).scalars().first()
        if row is None:
            return default
        return (row.config_value or "").lower() == "true"
    except Exception:
        return default
