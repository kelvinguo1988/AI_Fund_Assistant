"""周度复盘 — HTML 渲染（纯数据无 LLM）

版式沿用外部周报样例（红涨绿跌 / KPI 卡 / 条形排行），内容结构不同：
本报告落到**自选基金池**——池内表现放在最前，核心是"我的池子这周怎么样、
是什么在驱动"，不做方向推荐。

三条取舍（2026-12-12 对照外部周报重做）：
1. **拿不到的数字不占位**：KPI 缺的卡片直接不出现，整块没数据就不出这个
   卡片——不摆「—」、不写"数据不可用"。
2. **说明只留会影响读数的口径**（行业是近 5 个交易日、资金是同花顺口径、
   赛道暴露来自季报）；实现细节留在代码注释里，不进报告。
3. 所有数字直接来自 facts（事实层），本层不计算任何行情数字，只做格式化。
"""

import html as _html
from datetime import date
from typing import Optional

from backend.services.weekly_calendar import IMPACT_STARS
from backend.services.weekly_summary import build_summary

_BENCH = "沪深300"
_CN = "一二三四五六七八九十"
_WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_SIGNAL_LABEL = {"buy": ("加仓", "b"), "hold": ("持有", "h"), "sell": ("减仓", "s")}

_CSS = """body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#f4f5f7;color:#1f2329;margin:0;padding:24px 12px}
.wrap{max-width:1000px;margin:0 auto}
h1{font-size:24px;margin:0 0 4px}
h2{font-size:17px;margin:0 0 14px;padding-left:10px;border-left:4px solid #d9453c}
.sub{color:#86909c;font-size:13px;margin-bottom:20px;line-height:1.7}
.card{background:#fff;border-radius:12px;padding:20px 24px;margin-bottom:16px;box-shadow:0 1px 4px rgba(0,0,0,.06)}
table{width:100%;border-collapse:collapse;font-size:14px}
th{background:#f7f8fa;text-align:left;padding:9px 10px;font-weight:600;border-bottom:1px solid #e5e6eb;font-size:13px}
td{padding:9px 10px;border-bottom:1px solid #f2f3f5;vertical-align:top;line-height:1.65}
.num{font-variant-numeric:tabular-nums;text-align:right}
.up{color:#d9453c}.down{color:#2e9e5b}.flat{color:#86909c}
.barwrap{background:#f0f1f3;border-radius:3px;height:14px;overflow:hidden}
.cellbar{display:flex;align-items:center;gap:10px;justify-content:flex-end}
.cellbar .barwrap{flex:1;max-width:220px}
.brow{display:flex;align-items:center;gap:10px;margin:7px 0;font-size:13px}
.bname{width:130px;flex-shrink:0;text-align:right;color:#4e5969}
.brow .barwrap{flex:1}
.bnum{width:92px;text-align:right}
.dim{color:#98a2b3;font-size:12px}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.note{font-size:12.5px;color:#6b7280;margin-top:12px;line-height:1.8;background:#fafbfc;padding:10px 12px;border-radius:8px}
.kpi{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:16px}
.kpi .card{margin:0;padding:14px 16px}
.kpi .v{font-size:19px;font-weight:700;margin-top:4px}
.kpi .l{font-size:12px;color:#86909c}
.kpi .s{font-size:12px;color:#6b7280;margin-top:2px}
.chip{display:inline-block;font-size:11px;padding:1px 7px;border-radius:9px;margin-right:4px;background:#f2f3f5;color:#4e5969}
.chip .dim{color:inherit;opacity:.75}
.chip.s{background:#fdecea;color:#c0392b}.chip.w{background:#e8f5ee;color:#2e9e5b}
.sig{display:inline-block;font-size:12px;font-weight:600;padding:1px 8px;border-radius:9px}
.sig.b{background:#fdecea;color:#c0392b}.sig.s{background:#e8f5ee;color:#1e8e50}.sig.h{background:#f2f3f5;color:#6b7280}
.na{color:#98a2b3;font-style:italic}
.stars{color:#e8851a;letter-spacing:1px;font-size:13px}
.sum{margin:0;padding-left:18px;font-size:14.5px;line-height:1.95}
.foot{color:#98a2b3;font-size:12px;line-height:1.8;text-align:center;margin-top:8px}
@media(max-width:760px){.cols{grid-template-columns:1fr}}"""


def esc(v) -> str:
    return _html.escape(str(v if v is not None else ""))


def fmt_pct(v: Optional[float], signed: bool = True) -> str:
    """百分比着色：>0 红 / <0 绿 / None 灰斜体"—"（不给假 0）"""
    if v is None:
        return '<span class="na">—</span>'
    cls = "up" if v > 0 else "down" if v < 0 else "flat"
    sign = "+" if (signed and v > 0) else ""
    return f'<span class="{cls}">{sign}{v:.2f}%</span>'


def fmt_num(v: Optional[float], unit: str = "", signed: bool = False) -> str:
    if v is None:
        return '<span class="na">—</span>'
    cls = "up" if v > 0 else "down" if v < 0 else "flat"
    sign = "+" if (signed and v > 0) else ""
    return f'<span class="{cls}">{sign}{v:,.2f}{unit}</span>'


def fmt_yi(v: Optional[float], signed: bool = False) -> str:
    """亿元 → 展示串；满一万亿用「万亿」"""
    if v is None:
        return '<span class="na">—</span>'
    cls = "up" if v > 0 else "down" if v < 0 else "flat"
    sign = "+" if (signed and v > 0) else ""
    txt = f"{v / 10000:.2f} 万亿" if abs(v) >= 10000 else f"{v:,.2f} 亿"
    return f'<span class="{cls}">{sign}{txt}</span>'


def fmt_pp(v: Optional[float]) -> str:
    """百分点差（超额 / 风格利差）：只给正负号数字，单位由表头或上下文交代"""
    if v is None:
        return '<span class="na">—</span>'
    cls = "up" if v > 0 else "down" if v < 0 else "flat"
    return f'<span class="{cls}">{v:+.2f}</span>'


def _bar(value: Optional[float], max_abs: float) -> str:
    """条形：宽度按 |value| / max_abs"""
    width = 0 if (value is None or max_abs <= 0) else min(100.0, abs(value) / max_abs * 100)
    color = "#d9453c" if (value or 0) >= 0 else "#2e9e5b"
    return (f'<div class="barwrap"><div style="height:100%;width:{width:.0f}%;'
            f'background:{color};border-radius:3px"></div></div>')


def bar_row(name: str, value: Optional[float], max_abs: float, fmt=fmt_pct) -> str:
    """排行条形行"""
    return (
        f'<div class="brow"><span class="bname">{esc(name)}</span>'
        f'{_bar(value, max_abs)}<span class="bnum">{fmt(value)}</span></div>'
    )


def max_abs(rows: list[dict]) -> float:
    vals = [abs(r["pct"]) for r in rows if r.get("pct") is not None]
    return max(vals) if vals else 0.0


def _kpi(label: str, value_html: str, sub: str = "") -> str:
    return (f'<div class="card"><div class="l">{esc(label)}</div>'
            f'<div class="v">{value_html}</div>'
            + (f'<div class="s">{sub}</div>' if sub else "") + "</div>")


def _card(title: str, body: str) -> str:
    return f'<div class="card"><h2>{esc(title)}</h2>{body}</div>'


def _weekday(iso: str) -> str:
    try:
        return _WEEKDAY_CN[date.fromisoformat(iso).weekday()]
    except (ValueError, TypeError):
        return ""


def _when(d: str, d_end: Optional[str]) -> str:
    s = f'{d[5:]} {_weekday(d)}'
    if d_end and d_end != d:
        s += f' ~ {d_end[5:]} {_weekday(d_end)}'
    return s


# ── KPI ──────────────────────────────────────────────────────────────

def render_kpi(facts: dict) -> str:
    """顶部 KPI：沪深300 / 基金池等权 / 日均成交 / 行业主力资金 / 全A PB 分位

    只放拿得到的数字——缺的卡片直接不出现。
    """
    by_name = {i.get("name"): i for i in facts.get("indices") or []}
    hs300 = (by_name.get(_BENCH) or {}).get("weekly_pct")
    st = (facts.get("pool") or {}).get("stats") or {}
    sec = facts.get("sectors") or {}
    val = facts.get("valuation") or {}
    cards = []
    if hs300 is not None:
        cards.append(_kpi(_BENCH, fmt_pct(hs300), "本周涨跌"))
    if st.get("avg") is not None:
        sub = (f'较{_BENCH} {fmt_pp(st["excess"])} 个百分点'
               if st.get("excess") is not None else f'{st.get("n", 0)} 只可比')
        cards.append(_kpi("基金池等权平均", fmt_pct(st["avg"]), sub))
    t = facts.get("turnover") or {}
    if t.get("avg_yi") is not None:
        sub = ""
        if t.get("wow_pct") is not None:
            sub = f'较上周{"放量" if t["wow_pct"] > 0 else "缩量"} {abs(t["wow_pct"]):.1f}%'
        cards.append(_kpi("日均成交额", fmt_yi(t["avg_yi"]), sub))
    # 不再用 net_total 当 KPI：同花顺双边累计口径，量级比东财/数据宝大近 10 倍，
    # 单独摆一个大数会被用户当成算错（2026-12-13 反馈）。改报结构信息。
    if sec.get("flow_in_count") is not None and sec.get("flow_out_count") is not None:
        cards.append(_kpi("行业资金（5 日）",
                          f'{sec["flow_in_count"]} 进 / {sec["flow_out_count"]} 出',
                          "同花顺行业口径，行业间可比"))
    if val.get("pb_pct_all") is not None:
        sub = (f'近10年 {val["pb_pct_10y"]:.1f}%' if val.get("pb_pct_10y") is not None else "")
        cards.append(_kpi("全A PB 历史分位", f'{val["pb_pct_all"]:.1f}%', sub))
    return '<div class="kpi">' + "".join(cards) + "</div>" if cards else ""


# ── 基金池（本报告的核心差异，放在最前）──────────────────────────────

def _signal(sig: Optional[dict], week_start: str) -> tuple[str, bool]:
    """信号格：加仓/持有/减仓 + 建议仓位 + 分析日期。返回 (html, 是否过期)"""
    if not sig:
        return '<span class="na">—</span>', False
    label, cls = _SIGNAL_LABEL.get(sig.get("direction"), (sig.get("direction") or "—", "h"))
    d = sig.get("date") or ""
    stale = bool(week_start and d and d < week_start)
    ratio = sig.get("equity_ratio")
    ratio_txt = f' <span class="dim">仓位{int(round(ratio * 100))}%</span>' if ratio is not None else ""
    return (f'<span class="sig {cls}">{esc(label)}</span>{ratio_txt} '
            f'<span class="dim">{esc(d[5:])}{"†" if stale else ""}</span>'), stale


def render_pool(facts: dict) -> str:
    """池内全部基金本周表现 + 整体统计（等权平均、涨跌家数、相对基准）"""
    pool = facts.get("pool") or {}
    rows = pool.get("rows") or []
    st = pool.get("stats") or {}
    if not rows:
        return ""
    head = ""
    if st.get("n"):
        parts = [f'<b>{st["n"]} 只可比基金：{st["up"]} 涨 {st["down"]} 跌</b>',
                 f'等权平均 {fmt_pct(st.get("avg"))}',
                 f'中位数 {fmt_pct(st.get("median"))}']
        if st.get("bench") is not None:
            if st.get("excess"):
                word = "跑赢" if st["excess"] > 0 else "跑输"
                parts.append(f'{_BENCH} {fmt_pct(st["bench"])}，等权平均{word} '
                             f'<span class="{"up" if st["excess"] > 0 else "down"}">'
                             f'{abs(st["excess"]):.2f}</span> 个百分点')
            else:
                parts.append(f'与{_BENCH} {fmt_pct(st["bench"])}持平')
        head = ('<p class="note" style="margin-top:0;margin-bottom:14px">'
                + " · ".join(parts) + "</p>")

    week_start = (facts.get("week_range") or ["", ""])[0]
    ma = max([abs(r["weekly_pct"]) for r in rows if r.get("weekly_pct") is not None] or [0.0])
    out = (
        head
        + '<table><tr><th style="width:4%">#</th><th>基金</th>'
          '<th style="text-align:right;width:24%">周涨跌</th>'
          '<th class="num" style="width:16%">较沪深300（pct）</th>'
          '<th style="width:22%">信号</th></tr>'
    )
    rank, any_stale, missing = 0, False, 0
    for r in rows:
        name = f'{esc(r.get("name"))}<br><span class="dim">{esc(r.get("code"))}</span>'
        if r.get("weekly_pct") is None:
            missing += 1
            out += (f'<tr><td class="dim">—</td><td>{name}</td>'
                    '<td class="num"><span class="na">数据不足</span></td>'
                    '<td></td><td></td></tr>')
            continue
        rank += 1
        sig_html, stale = _signal(r.get("signal"), week_start)
        any_stale = any_stale or stale
        out += (
            f'<tr><td class="dim">{rank}</td><td>{name}</td>'
            f'<td><div class="cellbar">{_bar(r["weekly_pct"], ma)}{fmt_pct(r["weekly_pct"])}</div></td>'
            f'<td class="num">{fmt_pp(r.get("excess"))}</td><td>{sig_html}</td></tr>'
        )
    out += "</table>"
    notes = ["超额 = 基金周涨跌 − 沪深300 周涨跌（百分点）；QDII 净值披露晚一个交易日"]
    if any_stale:
        notes.append("† 该基金的最近一次分析早于本周，信号未在本周更新")
    if missing:
        notes.append(f"{missing} 只基金净值序列不足，未计入统计")
    out += '<p class="dim" style="margin:8px 0 0">' + "；".join(esc(n) for n in notes) + "</p>"
    return out


def render_sector_map(facts: dict) -> str:
    """赛道-基金映射：本周强/弱行业 × 池内基金暴露（纯数据映射，不下判断）"""
    rows = facts.get("sector_map") or []
    if not rows:
        return ""

    def chips(lst: list[dict]) -> str:
        if not lst:
            return '<span class="dim">—</span>'
        return "".join(
            f'<span class="chip {"s" if s["side"] == "强" else "w"}">{esc(s["name"])} '
            f'{s["sector_pct"]:+.2f}%<span class="dim"> · 暴露{s["exposure_pct"]:.1f}%</span></span>'
            for s in lst
        )

    body = (
        '<table><tr><th>基金</th><th class="num">周涨跌</th>'
        '<th>暴露于本周强势行业</th><th>暴露于本周弱势行业</th></tr>'
    )
    for r in rows:
        body += (
            f'<tr><td>{esc(r["name"])}<br><span class="dim">{esc(r["code"])}</span></td>'
            f'<td class="num">{fmt_pct(r.get("fund_weekly_pct"))}</td>'
            f'<td>{chips([s for s in r["sectors"] if s["side"] == "强"])}</td>'
            f'<td>{chips([s for s in r["sectors"] if s["side"] == "弱"])}</td></tr>'
        )
    return body + (
        "</table>"
        '<p class="dim" style="margin:8px 0 0">季报前十大重仓的行业暴露 × 本周行业涨跌'
        '前 / 后 20%；持仓数据有报告期滞后，不代表当前实际仓位。</p>'
    )


# ── 市场层 ───────────────────────────────────────────────────────────

def _global_block(facts: dict) -> str:
    """美股指数 / 汇率 / 中美国债：本周最后一个值 vs 上周最后一个值"""
    rows = ""
    for i in facts.get("us_indices") or []:
        if i.get("weekly_pct") is not None:
            rows += (f'<tr><td>{esc(i["name"])}</td>'
                     f'<td class="num">{fmt_pct(i["weekly_pct"])}</td></tr>')
    macro = facts.get("macro") or {}
    fx = macro.get("usdcny") or {}
    if fx.get("value") is not None:
        chg = (f' <span class="dim">{fx["chg"]:+.2f}%</span>' if fx.get("chg") is not None else "")
        rows += f'<tr><td>美元兑人民币<span class="dim">（中间价）</span></td><td class="num">{fx["value"]:.4f}{chg}</td></tr>'
    for key, label in (("cn10y", "中国 10 年期国债"), ("us10y", "美国 10 年期国债")):
        m = macro.get(key) or {}
        if m.get("value") is not None:
            cls = "up" if (m.get("chg") or 0) > 0 else "down" if (m.get("chg") or 0) < 0 else "flat"
            chg = (f' <span class="{cls}">{m["chg"]:+.1f}bp</span>' if m.get("chg") is not None else "")
            rows += f'<tr><td>{label}</td><td class="num">{m["value"]:.2f}%{chg}</td></tr>'
    if not rows:
        return ""
    return ('<h2 style="font-size:15px">海外与利率</h2>'
            '<table><tr><th>标的</th><th class="num">本周</th></tr>' + rows + "</table>")


def _turnover_block(facts: dict) -> str:
    """两市成交额：合计 / 日均 / 环比 + 逐日"""
    t = facts.get("turnover") or {}
    if t.get("avg_yi") is None:
        return ""
    days = t.get("days") or []
    head = "".join(f'<th class="num">{esc(d["date"][5:])}</th>' for d in days)
    vals = "".join(f'<td class="num">{d["total_yi"] / 10000:.2f}</td>' for d in days)
    line = f'本周合计 {fmt_yi(t.get("week_total_yi"))} · 日均 {fmt_yi(t["avg_yi"])}'
    if t.get("wow_pct") is not None:
        line += (f' · 较上周{"放量" if t["wow_pct"] > 0 else "缩量"} '
                 f'<span class="{"up" if t["wow_pct"] > 0 else "down"}">{abs(t["wow_pct"]):.1f}%</span>')
    return (
        '<h2 style="font-size:15px">两市成交额（万亿元）</h2>'
        f'<p style="margin:0 0 10px;font-size:14px">{line}</p>'
        + (f'<table><tr><th></th>{head}</tr><tr><td class="dim">成交额</td>{vals}</tr></table>'
           if days else "")
        + '<p class="dim" style="margin:6px 0 0">上交所 + 深交所股票成交金额（交易所口径）</p>'
    )


def render_indices(facts: dict) -> str:
    """A 股指数周涨跌 + 逐日；下方成交额与海外/利率并排"""
    idx = [i for i in facts.get("indices") or []
           if i.get("last_close") is not None or i.get("weekly_pct") is not None]
    body = ""
    if idx:
        ma = max_abs(idx)
        rows = "".join(
            f'<tr><td>{esc(i["name"])}</td>'
            f'<td class="num">{(i.get("last_close") or 0):,.2f}</td>'
            f'<td><div class="cellbar">{_bar(i.get("weekly_pct"), ma)}'
            f'{fmt_pct(i.get("weekly_pct"))}</div></td></tr>'
            for i in idx
        )
        body += ('<table><tr><th>A 股指数</th><th class="num">收盘</th>'
                 '<th style="text-align:right;width:30%">周涨跌</th></tr>' + rows + "</table>")
        all_dates = sorted({d["date"] for i in idx for d in i.get("daily") or []})
        if all_dates:
            head = "".join(f'<th class="num">{esc(d[5:])}</th>' for d in all_dates)
            body += ('<p style="margin:18px 0 8px;font-weight:600;font-size:14px">逐日涨跌（%）</p>'
                     f'<table><tr><th>指数</th>{head}</tr>')
            for i in idx:
                by_d = {d["date"]: d["pct"] for d in i.get("daily") or []}
                body += (f'<tr><td>{esc(i["name"])}</td>'
                         + "".join(f'<td class="num">{fmt_pct(by_d.get(d))}</td>' for d in all_dates)
                         + "</tr>")
            body += "</table>"
        pd, ld = idx[0].get("prev_date") or "", idx[0].get("last_date") or ""
        if pd and ld:
            body += (f'<p class="dim" style="margin:8px 0 0">周涨跌 = {esc(ld)} 收盘对 '
                     f'{esc(pd)} 收盘，由指数日线计算</p>')
    turn, glob = _turnover_block(facts), _global_block(facts)
    if turn or glob:
        body += (f'<div class="cols" style="margin-top:18px"><div>{turn}</div>'
                 f'<div>{glob}</div></div>')
    return body


def render_sectors(facts: dict) -> str:
    """行业涨跌榜 + 主力净流入榜（均为同花顺近 5 个交易日口径）"""
    sec = facts.get("sectors") or {}
    top, bottom = sec.get("top") or [], sec.get("bottom") or []
    flow_top, flow_bottom = sec.get("flow_top") or [], sec.get("flow_bottom") or []
    if not top and not flow_top:
        return ""

    def col(title: str, rows: list[dict], color: str, key: str, fmt) -> str:
        if not rows:
            return ""
        ma = max([abs(r.get(key) or 0.0) for r in rows] or [0.0])
        return (f'<h2 style="border-color:{color};font-size:15px">{esc(title)}</h2>'
                + "".join(bar_row(r["name"], r.get(key), ma, fmt) for r in rows))

    def fmt_flow(v: Optional[float]) -> str:
        return fmt_num(v, " 亿", signed=True)

    body = ""
    if sec.get("up_count") is not None and top:
        body += (f'<p class="note" style="margin-top:0;margin-bottom:14px">'
                 f'<b>{sec.get("count", 0)} 个行业：{sec["up_count"]} 涨 {sec["down_count"]} 跌</b>'
                 '<span class="dim"> · 同花顺行业，近 5 个交易日口径</span></p>')
    if top:
        body += (f'<div class="cols">{col("行业周度涨幅 TOP", top, "#d9453c", "pct", fmt_pct)}'
                 f'{col("行业周度跌幅榜", bottom, "#2e9e5b", "pct", fmt_pct)}</div>')
    if flow_top:
        line = ""
        if sec.get("flow_in_count") is not None and sec.get("flow_out_count") is not None:
            # 去掉"全部行业合计 XXX 亿"：同花顺双边累计口径，与东财/数据宝
            # 大单单边口径差近 10 倍，绝对额并列展示会误导（2026-12-13 反馈）。
            # 只报量级稳定的"流入/流出行业数"，行业间相对排行同口径可比、保留。
            line = (f'<p class="note">近 5 个交易日主力资金：净流入 '
                    f'<b>{sec.get("flow_in_count", 0)}</b> 个行业、净流出 '
                    f'<b>{sec.get("flow_out_count", 0)}</b> 个。'
                    '<span class="dim">同花顺行业口径（各行业间可比），与东财/新闻稿的'
                    '大单单边口径量级不同，勿直接对标其"全市场净流入"绝对值。</span></p>')
        body += (f'<div class="cols" style="margin-top:18px">'
                 f'{col("主力净流入 TOP", flow_top, "#d9453c", "net_flow", fmt_flow)}'
                 f'{col("主力净流出 TOP", flow_bottom, "#2e9e5b", "net_flow", fmt_flow)}</div>'
                 + line)
    return body


def render_sentiment_valuation(facts: dict) -> str:
    """情绪与估值：一行指标（涨停 / 接力 / 全A PB 及分位）+ 龙虎榜一行"""
    sent, val = facts.get("sentiment") or {}, facts.get("valuation") or {}
    cols: list[tuple[str, str]] = []
    if sent.get("limit_up_count") is not None:
        cols.append((f'涨停家数（{(sent.get("date") or "")[5:]}）', f'{sent["limit_up_count"]} 家'))
    if sent.get("prev_limit_up_avg_pct") is not None:
        cols.append(("昨涨停股今日平均涨幅", fmt_pct(sent["prev_limit_up_avg_pct"])))
    if val.get("pb") is not None:
        cols.append((f'全A PB 中位数（{(val.get("date") or "")[5:]}）', f'{val["pb"]:.2f}'))
    if val.get("pb_pct_all") is not None:
        cols.append(("PB 全历史分位", f'{val["pb_pct_all"]:.1f}%'))
    if val.get("pb_pct_10y") is not None:
        cols.append(("PB 近 10 年分位", f'{val["pb_pct_10y"]:.1f}%'))
    body = ""
    if cols:
        head = "".join(f'<th>{esc(label)}</th>' for label, _ in cols)
        row = "".join(f'<td class="num">{html}</td>' for _, html in cols)
        body = f'<table><tr>{head}</tr><tr>{row}</tr></table>'
    # 龙虎榜一行（2026-12-19）：只反映上榜股票的席位交易，不代表机构整体动向
    line = (facts.get("lhb") or {}).get("line") if isinstance(facts.get("lhb"), dict) else ""
    if line:
        body += (f'<p class="note">{esc(line)}'
                 '<span class="dim">龙虎榜只反映上榜股票的席位交易，不代表机构整体动向，'
                 '不构成投资建议。</span></p>')
    return body


def render_breadth(facts: dict) -> str:
    """市场宽度与流动性分层（2026-12-19）：三行文字 + 最新一天的指标表"""
    block = facts.get("breadth") if isinstance(facts.get("breadth"), dict) else None
    if not block:
        return ""
    lines = block.get("lines") or []
    latest = (block.get("breadth") or [{}])[-1]
    cols: list[tuple[str, str]] = []
    if latest.get("up_1d_pct") is not None:
        cols.append(("上涨占比", f'{latest["up_1d_pct"]:.1f}%'))
    if latest.get("above_ma20_pct") is not None:
        cols.append(("站上 20 日线", f'{latest["above_ma20_pct"]:.1f}%'))
    if latest.get("above_ma60_pct") is not None:
        cols.append(("站上 60 日线", f'{latest["above_ma60_pct"]:.1f}%'))
    if latest.get("strong_trend_n") is not None:
        cols.append(("强势股", f'{latest["strong_trend_n"]} 只'))
    if latest.get("liq_top10_share") is not None:
        cols.append(("前 10% 成交额集中度", f'{latest["liq_top10_share"]:.1f}%'))
    if latest.get("n_turnover_ge_10y") is not None:
        cols.append(("成交额≥10 亿", f'{latest["n_turnover_ge_10y"]} 只'))
    body = ""
    if cols:
        head = "".join(f'<th>{esc(label)}</th>' for label, _ in cols)
        row = "".join(f'<td class="num">{html_}</td>' for _, html_ in cols)
        body += f'<table><tr>{head}</tr><tr>{row}</tr></table>'
    if lines:
        body += '<p class="note">' + "<br>".join(esc(s) for s in lines)
        date_s = (latest.get("trade_date") or "")[5:]
        body += (f'<br><span class="dim">样本：A 股当日有成交的股票（默认不含北交所），'
                 f'前复权口径，数据日期 {esc(date_s) or "—"}；只描述市场环境，不构成投资建议。</span></p>')
    return body


# ── 下周关注 / 政策 / 摘要 ───────────────────────────────────────────

_CONF_BADGE = {
    "table": '<span class="chip w">官方日程</span>',
    "rule": '<span class="chip s">规律推算</span>',
    "cal": '<span class="dim">日历推算</span>',
}


def render_calendar_body(cal: Optional[dict]) -> str:
    """下周事件表：日期 / 事件 / 星级 / 来源；美股相关事件标注关联的海外持仓"""
    if not cal:
        return ""
    overseas = cal.get("overseas_funds") or []
    rows = ""
    for e in cal.get("events") or []:
        info = esc(e.get("detail") or "")
        if e.get("related_us") and overseas:
            more = f' 等 {len(overseas)} 只' if len(overseas) > 3 else ""
            info += (f'<br><span class="dim">关联：{esc("、".join(overseas[:3]))}{more}</span>')
        rows += (
            f'<tr><td style="white-space:nowrap">{esc(_when(e["date"], e.get("date_end")))}</td>'
            f'<td><b>{esc(e["title"])}</b>'
            + (f'<br><span class="dim">{info}</span>' if info else "")
            + f'</td><td class="stars" style="white-space:nowrap">'
              f'{esc(IMPACT_STARS.get(e.get("impact"), ""))}</td>'
            f'<td style="white-space:nowrap">{_CONF_BADGE.get(e.get("confidence"), "")}</td></tr>'
        )
    body = ""
    if rows:
        body += ('<table><tr><th style="width:18%">日期（北京时间）</th><th>事件</th>'
                 '<th style="width:12%">星级</th><th style="width:14%">来源</th></tr>'
                 + rows + "</table>")
    else:
        body += '<p class="na">下周日历内没有已知的宏观事件</p>'

    rel = cal.get("release")
    if rel and rel.get("total_count") is not None:
        big = max(rel["days"], key=lambda d: d.get("value_yi") or 0) if rel.get("days") else None
        peak = (f'，{big["date"][5:]} 最高（{big["value_yi"]:,.1f} 亿）' if big else "")
        body += (f'<p class="note"><b>下周解禁：</b>共 {rel["total_count"]} 家、'
                 f'实际解禁市值约 {rel["total_value"]:,.2f} 亿元{peak}。'
                 '<span class="dim">东方财富口径。</span></p>')
    body += f'<p class="dim" style="margin:8px 0 0">{esc(cal.get("note") or "")}</p>'
    return body


def render_calendar(cal: Optional[dict]) -> str:
    """独立渲染「下周关注」卡片（整页组装走 render_calendar_body）"""
    body = render_calendar_body(cal)
    return _card("下周关注", body) if body else ""


def render_policy(facts: dict) -> str:
    """政策与产业要闻（新闻联播标题摘录）；没匹配到就整块不出现"""
    pol = facts.get("policy")
    if not pol:
        return ""
    items = [it for it in (pol.get("items") or []) if it.get("date")]
    if not items:
        return ""
    rows = ""
    for it in items:
        kind = it.get("kind") or ""
        if kind.startswith("产业:"):
            chip = f'<span class="chip s">产业 · {esc(kind[3:])}</span>'
        else:
            chip = f'<span class="chip">{esc(kind)}</span>'
        rows += (f'<tr><td class="dim" style="white-space:nowrap">{esc(it["date"][5:])}</td>'
                 f'<td style="white-space:nowrap">{chip}</td><td>{esc(it["title"])}</td></tr>')
    failed = pol.get("failed_days") or []
    note = "新闻联播标题摘录（关键词匹配，未做内容解读）" + (
        f"；另有 {len(failed)} 天取数失败" if failed else "")
    return ('<table><tr><th style="width:10%">日期</th><th style="width:16%">类别</th>'
            '<th>标题</th></tr>' + rows + f'</table><p class="dim" style="margin:8px 0 0">{esc(note)}</p>')


def _narrative_card(narr: dict) -> str:
    """LLM 叙事块——可信度与未核实数字必须同屏可见"""
    a = narr.get("audit") or {}
    checked, verified = a.get("checked", 0), a.get("verified", 0)
    cov = a.get("coverage")
    unv = a.get("unverified") or []
    if cov is None:
        badge = ""
    elif cov >= 0.999:
        badge = '<span class="chip w">数字回查：全部 %d 个数字可在事实数据中对账</span>' % checked
    else:
        badge = (f'<span class="chip s">数字回查：{verified}/{checked} 个数字可对账'
                 + (f'，{len(unv)} 个已标注「未经核实」' if unv else "") + "</span>")
    model = narr.get("model") or ""
    # 叙事文本里的换行转 <br>；全部转义防注入（LLM 输出不可信）
    safe = esc(narr.get("text") or "").replace("\n", "<br>")
    return _card(
        "AI 综述",
        f'<p style="margin:0 0 10px">{badge}</p>'
        f'<div style="line-height:1.95;font-size:14.5px">{safe}</div>'
        + (f'<p class="dim" style="margin:8px 0 0">由 {esc(model)} 基于本页事实数据生成，'
           '数字已回查；不预测涨跌。</p>' if model else ""),
    )


def render_summary(facts: dict, narrative: Optional[dict] = None,
                   calendar: Optional[dict] = None) -> str:
    """有可用的 LLM 叙事就用它；否则用事实数据拼「本周摘要」

    narrate 开启但失败时说明原因（不冒充 AI 综述）；未开启时不提 AI。
    """
    if narrative and not narrative.get("error") and (narrative.get("text") or "").strip():
        return _narrative_card(narrative)
    lines = build_summary(facts, calendar)
    if not lines:
        return ""
    items = "".join(f"<li>{esc(s)}</li>" for s in lines)
    head = ""
    if narrative and narrative.get("error"):
        # 冒号句式：原因本身常带括号（"模型凭证失效（…）"），再套一层会嵌套
        head = (f'<p class="dim" style="margin:0 0 8px">AI 综述未生成：'
                f'{esc(narrative["error"])}。以下由事实数据自动汇总。</p>')
    return _card("本周摘要", head + f'<ul class="sum">{items}</ul>')


# ── 整页组装 ─────────────────────────────────────────────────────────

def render_html(facts: dict, narrative: Optional[dict] = None,
                calendar: Optional[dict] = None) -> str:
    """整页组装（唯一导出入口）

    narrative: 叙事层结果（weekly_narrative.narrate 的返回）；None = 未启用。
    章节按出现顺序自动编号；没内容的章节不出现、不占编号。
    """
    wr = facts.get("week_range") or ["", ""]
    gen = facts.get("generated_at") or ""
    sections = [
        ("基金池本周表现", render_pool(facts)),
        ("指数、成交与海外", render_indices(facts)),
        ("市场宽度与流动性", render_breadth(facts)),
        ("行业与资金", render_sectors(facts)),
        ("赛道映射：谁受益、谁承压", render_sector_map(facts)),
        ("情绪与估值", render_sentiment_valuation(facts)),
        ("下周关注", render_calendar_body(calendar)),
        ("政策与产业要闻", render_policy(facts)),
    ]
    # 按出现顺序编号：没内容的章节不出现、也不占编号
    numbered, cards = 0, []
    for title, html in sections:
        if html:
            cards.append(_card(f"{_CN[numbered]}、{title}", html))
            numbered += 1
    body = "".join(cards)
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>基金池周度复盘 {esc(wr[1])}</title><style>{_CSS}</style></head><body><div class="wrap">'
        f'<h1>📊 基金池周度复盘（{esc(wr[0][5:])} ~ {esc(wr[1][5:])}）</h1>'
        f'<div class="sub">生成时间：{esc(gen)} · 数据由各来源自动计算 · 红涨绿跌</div>'
        + render_kpi(facts)
        + body
        + render_summary(facts, narrative, calendar)
        + render_similar_week(facts)
        + '<div class="foot">行业与资金为同花顺近 5 个交易日口径；成交额为沪深交易所股票口径；'
          '赛道暴露来自季报前十大重仓。本报告只陈述已发生的事实，不构成投资建议。</div>'
        + "</div></body></html>"
    )


def render_similar_week(facts: dict) -> str:
    """历史上 PB 分位最接近的一周（只报事实，不推断之后走势）"""
    sw = facts.get("similar_week")
    if not sw:
        return ""
    pct = sw.get("hs300_weekly_pct")
    val = ("—" if pct is None
           else f'<span class="{"up" if pct > 0 else "down"}">{pct:+.2f}%</span>')
    return _card(
        "历史对照：上一次 PB 分位在这个位置是哪一周",
        f'<table><tr><th>周末日期</th><th class="num">全A PB 历史分位</th>'
        f'<th class="num">当周沪深300 周涨跌</th></tr>'
        f'<tr><td>{esc(sw.get("week_end") or "")}</td>'
        f'<td class="num">{sw.get("pb_pct_all")}%</td><td class="num">{val}</td></table>'
        f'<p class="dim" style="margin:8px 0 0">在已有的 {sw.get("sample_weeks", 0)} 周历史里'
        '分位最接近的一周；只是事实对照，不代表之后会重演。</p>',
    )
