"""周度复盘 — HTML 渲染（P0，纯数据无 LLM）

版式沿用外部周报样例（红涨绿跌 / KPI 卡 / 条形排行），内容结构不同：
本报告落到**自选基金池**——池内周榜与赛道映射是核心，不做方向推荐。
所有数字直接来自 facts（事实层），本层不计算任何行情数字，
只做格式化与"不可用"降级展示。
"""

import html as _html
from typing import Optional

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
.bnum{width:78px;text-align:right}
.dim{color:#98a2b3;font-size:12px}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.note{font-size:12.5px;color:#6b7280;margin-top:12px;line-height:1.8;background:#fafbfc;padding:10px 12px;border-radius:8px}
.kpi{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:16px}
.kpi .card{margin:0;padding:14px 16px}
.kpi .v{font-size:19px;font-weight:700;margin-top:4px}
.kpi .l{font-size:12px;color:#86909c}
.chip{display:inline-block;font-size:11px;padding:1px 7px;border-radius:9px;margin-right:4px}
.chip.s{background:#fdecea;color:#c0392b}.chip.w{background:#e8f5ee;color:#2e9e5b}
.na{color:#98a2b3;font-style:italic}
.warn{background:#fff8f0;border:1px solid #f5d9b0}
@media(max-width:760px){.cols,.kpi{grid-template-columns:1fr}}"""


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


def bar_row(name: str, pct: Optional[float], max_abs: float) -> str:
    """排行条形行；宽度按 |pct| / max_abs"""
    width = 0 if (pct is None or max_abs <= 0) else min(100.0, abs(pct) / max_abs * 100)
    color = "#d9453c" if (pct or 0) >= 0 else "#2e9e5b"
    return (
        f'<div class="brow"><span class="bname">{esc(name)}</span>'
        f'<div class="barwrap"><div style="height:100%;width:{width:.0f}%;'
        f'background:{color};border-radius:3px"></div></div>'
        f'<span class="bnum">{fmt_pct(pct)}</span></div>'
    )


def max_abs(rows: list[dict]) -> float:
    vals = [abs(r["pct"]) for r in rows if r.get("pct") is not None]
    return max(vals) if vals else 0.0


def _kpi(label: str, value_html: str) -> str:
    return f'<div class="card"><div class="l">{esc(label)}</div><div class="v">{value_html}</div></div>'


def render_kpi(facts: dict) -> str:
    """顶部 KPI：上证 / 创业板 / 周累计主力 / 涨停数 / 全A PB 分位"""
    by_name = {i["name"]: i for i in facts.get("indices") or []}
    sh = by_name.get("上证综指", {}).get("weekly_pct")
    cyb = by_name.get("创业板指", {}).get("weekly_pct")
    flow = facts.get("fund_flow") or {}
    total = flow.get("weekly_total")
    sent = facts.get("sentiment") or {}
    val = facts.get("valuation") or {}
    pb_pct = val.get("pb_pct_all")
    if total is None:
        flow_html = '<span class="na">—</span>'
    else:
        flow_html = fmt_num(total, " 亿", signed=True)
    zt = sent.get("limit_up_count")
    zt_html = f'{zt} 只' if zt is not None else '<span class="na">—</span>'
    pb_html = (
        f'{pb_pct:.1f}%<span class="dim"> 分位</span>' if pb_pct is not None
        else '<span class="na">—</span>'
    )
    return (
        '<div class="kpi">'
        + _kpi("上证综指", fmt_pct(sh))
        + _kpi("创业板指", fmt_pct(cyb))
        + _kpi("周累计主力净流入", flow_html)
        + _kpi("涨停家数", zt_html)
        + _kpi("全A PB 历史分位", pb_html)
        + "</div>"
    )


def render_indices(facts: dict) -> str:
    """一、主要指数：周涨跌 + 逐日涨跌"""
    idx = facts.get("indices") or []
    if not idx:
        return _card("一、主要指数表现", '<p class="na">指数数据不可用</p>')
    ma = max_abs(idx)
    rows = "".join(
        f'<tr><td>{esc(i["name"])}</td>'
        f'<td class="num">{i["last_close"]:,.2f}</td>'
        f'<td><div class="cellbar"><div class="barwrap"><div style="height:100%;width:'
        f'{(abs(i["weekly_pct"]) / ma * 100 if i.get("weekly_pct") is not None and ma else 0):.0f}%;'
        f'background:{"#d9453c" if (i.get("weekly_pct") or 0) >= 0 else "#2e9e5b"}"></div></div>'
        f'{fmt_pct(i.get("weekly_pct"))}</div></td></tr>'
        for i in idx if i.get("last_close") is not None
    )
    body = (
        '<table><tr><th>指数</th><th class="num">收盘点位</th>'
        '<th style="text-align:right">周涨跌</th></tr>' + rows + "</table>"
    )
    # 逐日表：各指数本周逐日涨跌（列 = 交易日）
    all_dates = sorted({d["date"] for i in idx for d in i.get("daily") or []})
    if all_dates:
        head = "".join(f'<th class="num">{esc(d[5:])}</th>' for d in all_dates)
        body += (
            '<p style="margin:18px 0 8px;font-weight:600;font-size:14px">逐日涨跌（%）</p>'
            f'<table><tr><th>指数</th>{head}</tr>'
        )
        for i in idx:
            by_d = {d["date"]: d["pct"] for d in i.get("daily") or []}
            cells = "".join(
                f'<td class="num">{fmt_pct(by_d.get(d))}</td>' for d in all_dates
            )
            body += f'<tr><td>{esc(i["name"])}</td>{cells}</tr>'
        body += "</table>"
    pd = idx[0].get("prev_date") or ""
    ld = idx[0].get("last_date") or ""
    body += (
        f'<p class="note">口径：周涨跌 = {esc(ld)} 收盘对 {esc(pd)} 收盘'
        '（上周最后交易日 → 本周最后交易日），由指数日线自算。</p>'
    )
    return _card("一、主要指数表现", body)


def _card(title: str, body: str) -> str:
    return f'<div class="card"><h2>{esc(title)}</h2>{body}</div>'


# ── 市场层 ───────────────────────────────────────────────────────────

def render_sectors(facts: dict) -> str:
    """二、板块：同花顺行业周度（5日）+ 东财细分当日，两口径并存各自标注"""
    ths = facts.get("sectors") or {}
    em = facts.get("em_sectors") or {}
    top, bottom = ths.get("top") or [], ths.get("bottom") or []
    em_top, em_bottom = em.get("top") or [], em.get("bottom") or []

    def col(title: str, rows: list[dict], color: str) -> str:
        if not rows:
            return f'<h2 style="border-color:{color};font-size:15px">{esc(title)}</h2><p class="na">数据不可用</p>'
        ma = max_abs(rows)
        return (
            f'<h2 style="border-color:{color};font-size:15px">{esc(title)}</h2>'
            + "".join(bar_row(r["name"], r.get("pct"), ma) for r in rows)
        )

    body = ""
    if ths.get("count"):
        n_up = sum(1 for r in (top + bottom) if (r.get("pct") or 0) > 0)
        body += (
            f'<p class="note" style="margin-top:0;margin-bottom:14px">'
            f'<b>同花顺行业 {ths["count"]} 个</b>'
            + ("，本周全部上涨（极端普涨周特征）" if ths.get("all_up") else "")
            + f'。<span class="dim">{esc(ths.get("source_note") or "")}</span></p>'
        )
    left = (
        '<div>' + col("行业周度涨幅 TOP", top, "#d9453c")
        + col("行业周度跌幅榜", bottom, "#2e9e5b") + "</div>"
    )
    right = '<div>'
    if em.get("count"):
        right += (
            f'<h2 style="font-size:15px">东财细分板块 · 当日（{em["count"]} 个）</h2>'
            f'<p class="dim" style="margin:0 0 8px">{esc(em.get("source_note") or "")}</p>'
        )
        rows = "".join(
            f'<tr><td>{esc(r["name"])}</td><td class="num">{fmt_pct(r.get("pct"))}</td>'
            f'<td class="dim">{esc(r.get("leader") or "")}</td></tr>'
            for r in em_top
        )
        right += (
            '<table><tr><th>板块</th><th class="num">涨跌</th><th>领涨股</th></tr>'
            + rows + "</table>"
        )
    else:
        right += '<p class="na">东财板块快照不可用</p>'
    right += "</div>"
    return _card("二、本周板块表现", body + f'<div class="cols">{left}{right}</div>')


def render_fund_flow(facts: dict) -> str:
    """三、资金面：逐日四档 + 周累计（机构/散户行为分化可见）"""
    flow = facts.get("fund_flow") or {}
    days = flow.get("days") or []
    if not days:
        return _card("三、大盘资金流向", '<p class="na">资金流数据不可用</p>')
    tiers = [("主力净流入", "主力"), ("超大单净流入", "超大单"),
             ("大单净流入", "大单"), ("中单净流入", "中单"), ("小单净流入", "小单")]
    head = "<tr><th>日期</th>" + "".join(
        f'<th class="num">{lbl}</th>' for _, lbl in tiers) + "</tr>"
    rows = ""
    for d in days:
        rows += f'<tr><td>{esc(d["date"][5:])}</td>' + "".join(
            f'<td class="num">{fmt_num(d.get(col))}</td>' for col, _ in tiers) + "</tr>"
    by_tier = flow.get("weekly_by_tier") or {}
    total_row = '<tr><td><b>周累计</b></td>' + "".join(
        f'<td class="num"><b>{fmt_num(by_tier.get(col))}</b></td>'
        for col, _ in tiers) + "</tr>"
    # 结构性观察（纯规则，不预测）：超大单与小单方向是否背离
    big, small = by_tier.get("超大单净流入"), by_tier.get("小单净流入")
    obs = ""
    if big is not None and small is not None and big * small < 0:
        who_buy = "超大单（偏机构）净流入、小单净流出" if big > 0 \
            else "超大单净流出、小单净流入"
        obs = (
            f'<p class="note"><b>结构观察：</b>本周{who_buy}——大小单方向背离，'
            '说明买卖双方不是同一类资金（描述性观察，不代表后续走势）。</p>'
        )
    return _card(
        "三、大盘资金流向（亿元）",
        f'<table>{head}{rows}{total_row}</table>{obs}'
        f'<p class="note">{esc(flow.get("source_note") or "")}</p>',
    )


def render_sentiment_valuation(facts: dict) -> str:
    """四、情绪与估值：涨停数 / 昨涨停表现 / 全A PB 分位"""
    sent = facts.get("sentiment") or {}
    val = facts.get("valuation") or {}
    zt, prev_avg = sent.get("limit_up_count"), sent.get("prev_limit_up_avg_pct")
    pb, pb_all, pb_10y = val.get("pb"), val.get("pb_pct_all"), val.get("pb_pct_10y")
    left = (
        f'<h2 style="font-size:15px">情绪</h2><table>'
        f'<tr><td>统计日</td><td>{esc(sent.get("date") or "—")}</td></tr>'
        f'<tr><td>涨停家数</td><td>{zt if zt is not None else "—"}</td></tr>'
        f'<tr><td>昨日涨停股今日平均涨幅</td><td class="num">{fmt_pct(prev_avg)}</td></tr>'
        f'<tr><td colspan="2" class="dim">昨涨停股次日表现反映接力情绪强弱</td></tr></table>'
    )
    if sent.get("note"):
        left += f'<p class="note">{esc(sent["note"])}</p>'
    def _pct_line(label: str, v) -> str:
        return (f'<tr><td>{label}</td><td>{v:.1f}%</td></tr>' if v is not None
                else f'<tr><td>{label}</td><td class="na">—</td></tr>')
    right = (
        f'<h2 style="font-size:15px">全A估值（乐咕）</h2><table>'
        f'<tr><td>日期</td><td>{esc(val.get("date") or "—")}</td></tr>'
        f'<tr><td>全A PB（中位数）</td><td>{pb if pb is not None else "—"}</td></tr>'
        + _pct_line("PB 全历史分位", pb_all)
        + _pct_line("PB 近10年分位", pb_10y)
        + '<tr><td colspan="2" class="dim">仅 PB：同源 PE 接口的分位列实测为空，不展示</td></tr></table>'
    )
    return _card("四、市场情绪与估值", f'<div class="cols"><div>{left}</div><div>{right}</div></div>')


# ── 基金池层（本报告的核心差异）────────────────────────────────────

def render_pool(facts: dict) -> str:
    """五、池内基金本周表现榜（自选基金，按周涨跌排序）"""
    pool = facts.get("pool") or {}
    top, bottom = pool.get("top") or [], pool.get("bottom") or []
    if not pool.get("count"):
        return _card("五、我的基金池本周表现", '<p class="na">基金池为空或数据不可用</p>')

    def table(rows: list[dict], title: str) -> str:
        if not rows:
            return f'<h2 style="font-size:15px">{esc(title)}</h2><p class="na">—</p>'
        out = f'<h2 style="font-size:15px">{esc(title)}</h2><table><tr><th>基金</th><th>代码</th><th class="num">周涨跌</th></tr>'
        for r in rows:
            out += (
                f'<tr><td>{esc(r["name"])}</td><td class="dim">{esc(r["code"])}</td>'
                f'<td class="num">{fmt_pct(r.get("weekly_pct"))}</td></tr>'
            )
        return out + "</table>"

    body = (
        f'<p class="note" style="margin-top:0;margin-bottom:14px">'
        f'<b>池内 {pool["count"]} 只活跃基金</b>'
        + (f'，其中 {pool["unavailable"]} 只净值序列不足未计入' if pool.get("unavailable") else "")
        + "。周涨跌由各基金净值/收盘序列自算（上周最后交易日 → 本周最后交易日）。</p>"
    )
    return _card(
        "五、我的基金池本周表现",
        body + f'<div class="cols"><div>{table(top, "本周领涨")}</div>'
               f'<div>{table(bottom, "本周落后")}</div></div>',
    )


def render_sector_map(facts: dict) -> str:
    """六、赛道-基金映射：本周强/弱行业 × 池内基金暴露（纯数据映射，不下判断）"""
    rows = facts.get("sector_map") or []
    if not rows:
        return _card(
            "六、赛道映射：本周强弱行业与我池内基金",
            '<p class="na">本周无可映射的行业暴露（池内基金赛道与行业榜无交集，或板块数据不可用）</p>',
        )
    body = (
        '<p class="note" style="margin-top:0;margin-bottom:14px">'
        '把本周行业涨幅榜前/后 20% 与池内基金的季报赛道暴露做匹配。'
        '<b>这是持仓结构的事实映射，不是买卖建议</b>：'
        '"强"表示该基金持仓暴露于本周强势行业，"弱"反之。</p>'
        '<table><tr><th>基金</th><th class="num">基金周涨跌</th><th>暴露的强弱行业</th></tr>'
    )
    for r in rows:
        chips = "".join(
            f'<span class="chip {"s" if s["side"] == "强" else "w"}">{esc(s["name"])} '
            f'{s["side"]} · 暴露{s["exposure_pct"]:.1f}% · 行业{s["sector_pct"]:+.2f}%</span>'
            for s in r["sectors"]
        )
        body += (
            f'<tr><td>{esc(r["name"])}<br><span class="dim">{esc(r["code"])}</span></td>'
            f'<td class="num">{fmt_pct(r.get("fund_weekly_pct"))}</td><td>{chips}</td></tr>'
        )
    body += "</table>"
    return _card("六、赛道映射：本周强弱行业与我池内基金", body)


def render_html(facts: dict, narrative: Optional[dict] = None,
                calendar: Optional[dict] = None) -> str:
    """整页组装（唯一导出入口）

    narrative: 叙事层结果（weekly_narrative.narrate 的返回）；
    None = 未启用，整块不出现。
    """
    wr = facts.get("week_range") or ["", ""]
    gen = facts.get("generated_at") or ""
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>基金池周度复盘 {esc(wr[1])}</title><style>{_CSS}</style></head><body><div class="wrap">'
        f'<h1>📊 基金池周度复盘（{esc(wr[0])} ~ {esc(wr[1])}）</h1>'
        f'<div class="sub">生成时间：{esc(gen)} · 全部数字由数据源自算（指数日线 / 同花顺行业 / '
        '东财板块与资金流 / 乐咕估值 / 各基金净值序列）· 红涨绿跌 · 本报告为事实复盘，不构成投资建议</div>'
        + render_kpi(facts)
        + render_indices(facts)
        + render_sectors(facts)
        + render_fund_flow(facts)
        + render_sentiment_valuation(facts)
        + render_pool(facts)
        + render_sector_map(facts)
        + render_policy(facts)
        + render_narrative(narrative)
        + render_calendar(calendar)
        + render_similar_week(facts)
        + '<div class="card warn"><h2 style="border-color:#e8851a">说明与风险</h2>'
          '<ul style="margin:0;padding-left:18px;font-size:13.5px;line-height:1.8">'
          '<li>本报告只陈述已发生的事实，不预测涨跌、不给出买卖方向。</li>'
          '<li>行业周度口径为同花顺近 5 个交易日（长假周与自然周不完全对齐）；'
          '东财板块为当日快照。两者不可混比。</li>'
          '<li>赛道暴露来自季报前十大重仓，存在报告期滞后，不代表当前实际持仓。</li>'
          '<li>资金流为东方财富口径，与新闻稿常引的「沪深两市」口径数值不同。</li>'
          '</ul></div></div></body></html>'
    )


# ── P1：叙事层 + 政策信号 ────────────────────────────────────────────

def render_policy(facts: dict) -> str:
    """新闻联播政策信号（标题级事实摘录；未启用采集时整块不出现）"""
    pol = facts.get("policy")
    if not pol:
        return ""
    items = pol.get("items") or []
    if not items:
        return _card("七、本周政策信号（新闻联播）",
                     '<p class="na">本周新闻联播标题中未匹配到资本市场相关政策信号'
                     + (f'（{esc(pol.get("note") or "")}）' if pol.get("note") else "")
                     + '</p>')
    rows = "".join(
        f'<tr><td style="white-space:nowrap">{esc(it["date"][5:])}</td>'
        f'<td>{esc(it["title"])}</td></tr>'
        for it in items if it.get("date")
    )
    failed = pol.get("failed_days") or []
    note = (
        f'<p class="note">{esc(pol.get("note") or "")}'
        + (f'　另有 {len(failed)} 天取数失败未计入。' if failed else "")
        + "</p>"
    )
    return _card(
        "七、本周政策信号（新闻联播）",
        f'<table><tr><th style="width:14%">日期</th><th>标题</th></tr>{rows}</table>{note}',
    )


def render_narrative(narr: Optional[dict]) -> str:
    """LLM 叙事块——可信度与未核实数字必须同屏可见

    narr=None 表示未启用叙事；error 非空表示生成失败——两种情况都如实说明，
    绝不用占位文案冒充 AI 综述。
    """
    if not narr:
        return ""
    if narr.get("error"):
        return _card(
            "AI 综述",
            f'<p class="na">未生成：{esc(narr["error"])}。以上各块为事实层数据，不受影响。</p>',
        )
    text = (narr.get("text") or "").strip()
    if not text:
        return ""
    a = narr.get("audit") or {}
    checked, verified = a.get("checked", 0), a.get("verified", 0)
    cov = a.get("coverage")
    unv = a.get("unverified") or []
    if cov is None:
        badge = ""
    elif cov >= 0.999:
        badge = '<span class="chip w">数字回查：全部 %d 个数字可在事实数据中对账</span>' % checked
    else:
        badge = (
            f'<span class="chip s">数字回查：{verified}/{checked} 个数字可对账'
            + (f'，{len(unv)} 个已标注「未经核实」' if unv else "")
            + "</span>"
        )
    model = narr.get("model") or ""
    # 叙事文本里的换行转 <br>；全部转义防注入（LLM 输出不可信）
    safe = esc(text).replace("\n", "<br>")
    return _card(
        "AI 综述",
        f'<p style="margin:0 0 10px">{badge}</p>'
        f'<div style="line-height:1.95;font-size:14.5px">{safe}</div>'
        + (f'<p class="note">由 {esc(model)} 基于本页事实数据生成；仅组织与解释，'
           '不预测涨跌、不给出买卖方向。</p>' if model else ""),
    )


# ── P2：下周事件日历 ────────────────────────────────────────────────

_CONF_BADGE = {
    "rule": ('<span class="chip s">规律推算</span>',),
    "table": ('<span class="chip w">官方会议日历</span>',),
}


def render_calendar(cal: Optional[dict]) -> str:
    """下周事件日历 —— 每个事件标注来源（规律推算 / 人工维护表 / 数据源）

    cal=None 表示未启用。解禁来自数据源、事件来自规则或表，分别标注，
    不混为"都是确定会发生的事"。
    """
    if not cal:
        return ""
    rng = cal.get("range") or ["", ""]
    events = cal.get("events") or []
    rows = ""
    for e in events:
        badge = _CONF_BADGE.get(e.get("confidence"), ("",))[0]
        rows += (
            f'<tr><td style="white-space:nowrap">{esc(e["date"][5:])}</td>'
            f'<td><b>{esc(e["title"])}</b><br><span class="dim">{esc(e.get("detail") or "")}</span></td>'
            f'<td style="white-space:nowrap">{badge}</td></tr>'
        )
    body = ""
    if rows:
        body += (
            '<table><tr><th style="width:16%">日期（北京时间）</th><th>事件</th>'
            '<th style="width:20%">来源</th></tr>' + rows + '</table>'
        )
    else:
        body += '<p class="na">下周无规律可推算 / 日历内已知的宏观事件</p>'

    rel = cal.get("release")
    if rel and rel.get("total_count") is not None:
        days = "、".join(
            f'{d["date"][5:]} {d["count"]} 家' + (f'（{d["value_yi"]:.1f} 亿）' if d["value_yi"] else "")
            for d in rel["days"]
        )
        body += (
            f'<p class="note"><b>下周解禁（数据源）：</b>共 {rel["total_count"]} 家、'
            f'实际解禁市值约 {rel["total_value"]:.2f} 亿元。逐日：{esc(days)}。'
            f'<span class="dim">{esc(rel.get("note") or "")}</span></p>'
        )
    elif rel and rel.get("note"):
        body += f'<p class="note"><b>下周解禁：</b>{esc(rel["note"])}</p>'
    body += f'<p class="note">{esc(cal.get("note") or "")}</p>'
    return _card(f'八、下周事件日历（{esc(rng[0])} ~ {esc(rng[1])}）', body)


def render_similar_week(facts: dict) -> str:
    """历史上 PB 分位最接近的一周（只报事实，不推断之后走势）"""
    sw = facts.get("similar_week")
    if not sw:
        return ""
    pct = sw.get("hs300_weekly_pct")
    val = ('—' if pct is None
           else f'<span class="{"up" if pct > 0 else "down"}">{pct:+.2f}%</span>')
    return _card(
        "历史对照：上一次 PB 分位在这个位置是哪一周",
        f'<table><tr><th>周末日期</th><th class="num">全A PB 历史分位</th>'
        f'<th class="num">当周沪深300 周涨跌</th></tr>'
        f'<tr><td>{esc(sw.get("week_end") or "")}</td>'
        f'<td class="num">{sw.get("pb_pct_all")}%</td><td class="num">{val}</td></table>'
        f'<p class="note">在已有的 {sw.get("sample_weeks", 0)} 周历史里，'
        '分位与本周最接近的一周。<b>这只是事实对照，'
        '不是"之后会重演"的推断</b>；历史周数少时参考价值有限。</p>',
    )
