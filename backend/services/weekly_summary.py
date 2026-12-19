"""周度复盘 — 自动摘要（LLM 不可用时的保底）

叙事层的 LLM 线上并不总是可用（2026-12-05、12-12 两期都因模型凭证失效
而失败，报告里只剩一句"未生成"）。这里用 facts 里的数字直接拼 4~7 句
事实摘要：不解释、不预测，每个数字都能在本页各块里对上，所以不需要
数字回查。哪块数据缺失就跳过那句，不写"数据不可用"之类的占位话。
"""

from typing import Optional

_BENCH = "沪深300"


def _pct(v: Optional[float]) -> str:
    return f"{v:+.2f}%"


def _bp(v: Optional[float]) -> str:
    return f"{v:+.1f}bp"


def _yi(v: Optional[float]) -> str:
    """亿元 → 展示串：过万溢出成「万亿」"""
    if v is None:
        return "—"
    if abs(v) >= 10000:
        return f"{v / 10000:.2f} 万亿"
    return f"{v:,.2f} 亿"


def _by_name(rows: list[dict], key: str = "name") -> dict:
    return {r.get(key): r for r in rows or []}


def _market(facts: dict) -> Optional[str]:
    idx = _by_name(facts.get("indices") or [])
    names = [n for n in ("上证综指", "沪深300", "创业板指", "科创50")
             if (idx.get(n) or {}).get("weekly_pct") is not None]
    if not names:
        return None
    parts = [f"{n} {_pct(idx[n]['weekly_pct'])}" for n in names]
    small = (idx.get("中证1000") or {}).get("weekly_pct")
    bench = (idx.get(_BENCH) or {}).get("weekly_pct")
    if small is not None:
        # 只给方向、不写差值：差值是摘要自己算的，页面上没有这个数可对
        tail = ""
        if bench is not None:
            if small > bench:
                tail = f"，中小盘跑赢{_BENCH}"
            elif small < bench:
                tail = f"，中小盘跑输{_BENCH}"
            else:
                tail = "，中小盘与大盘持平"
        parts.append(f"中证1000 {_pct(small)}{tail}")
    return "市场：" + "、".join(parts) + "。"


def _turnover(facts: dict) -> Optional[str]:
    t = facts.get("turnover") or {}
    avg, wow = t.get("avg_yi"), t.get("wow_pct")
    if avg is None:
        return None
    s = f"成交：本周日均 {_yi(avg)}"
    if wow is not None:
        s += f"，较上周{'放量' if wow > 0 else '缩量'} {abs(wow):.1f}%"
    return s + "。"


def _sectors(facts: dict) -> Optional[str]:
    sec = facts.get("sectors") or {}
    top, bottom = sec.get("top") or [], sec.get("bottom") or []
    if not top and not bottom:
        return None
    parts = []
    if sec.get("up_count") is not None and sec.get("down_count") is not None:
        parts.append(f"{sec['up_count']} 涨 {sec['down_count']} 跌")
    if top:
        parts.append(f"{top[0]['name']} {_pct(top[0].get('pct'))} 领涨")
    if bottom:
        parts.append(f"{bottom[0]['name']} {_pct(bottom[0].get('pct'))} 领跌")
    flow = []
    # 不再报"全部行业合计净流出 -1127 亿"这类绝对值：同花顺双边累计口径，
    # 量级比东财/数据宝大单单边口径大近 10 倍，直接报会被用户当成算错
    # （2026-12-13 反馈）。改为报"流入/流出行业数"这种量级稳定的结构信息，
    # 行业间相对排行（谁流入最多/谁流出最多）同口径可比，保留。
    if sec.get("flow_in_count") is not None and sec.get("flow_out_count") is not None:
        flow.append(f"净流入 {sec['flow_in_count']} 个行业、净流出 {sec['flow_out_count']} 个")
    if sec.get("flow_top"):
        ft = sec["flow_top"][0]
        flow.append(f"{ft['name']}净流入最多（{ft['net_flow']:+,.2f} 亿）")
    if sec.get("flow_bottom"):
        fb = sec["flow_bottom"][0]
        flow.append(f"{fb['name']}净流出最多（{fb['net_flow']:+,.2f} 亿）")
    s = "行业：" + "；".join(parts) + "。"
    if flow:
        s += "主力资金（近 5 个交易日，同花顺行业口径，各行业横向可比）：" + "，".join(flow) + "。"
    return s


def _overseas(facts: dict) -> Optional[str]:
    parts = []
    us = _by_name(facts.get("us_indices") or [])
    for n in ("纳斯达克", "标普500"):
        if (us.get(n) or {}).get("weekly_pct") is not None:
            parts.append(f"{n} {_pct(us[n]['weekly_pct'])}")
    macro = facts.get("macro") or {}
    fx = macro.get("usdcny") or {}
    if fx.get("value") is not None:
        s = f"美元兑人民币 {fx['value']:.4f}"
        if fx.get("chg") is not None:
            s += f"（本周 {_pct(fx['chg'])}）"
        parts.append(s)
    for key, label in (("cn10y", "中国 10 年期国债"), ("us10y", "美国 10 年期国债")):
        m = macro.get(key) or {}
        if m.get("value") is not None:
            s = f"{label} {m['value']:.2f}%"
            if m.get("chg") is not None:
                s += f"（{_bp(m['chg'])}）"
            parts.append(s)
    return "海外与利率：" + "，".join(parts) + "。" if parts else None


def _pool(facts: dict) -> Optional[str]:
    pool = facts.get("pool") or {}
    st = pool.get("stats") or {}
    if not st.get("n"):
        return None
    word = "跑赢" if (st.get("excess") or 0) > 0 else "跑输"
    excess = st.get("excess")
    parts = [f"{st['n']} 只可比基金 {st['up']} 涨 {st['down']} 跌",
             f"等权平均 {_pct(st['avg'])}",
             f"中位数 {_pct(st['median'])}"]
    if excess is not None and excess != 0:
        parts.append(f"{word}{_BENCH} {abs(excess):.2f} 个百分点")
    top, bottom = pool.get("top") or [], pool.get("bottom") or []
    if top:
        parts.append(f"{top[0]['name']} {_pct(top[0].get('weekly_pct'))} 领涨")
    if bottom:
        parts.append(f"{bottom[0]['name']} {_pct(bottom[0].get('weekly_pct'))} 落后")
    return "基金池：" + "，".join(parts) + "。"


def _tracks(facts: dict) -> Optional[str]:
    """赛道映射 → 按基金归并：同一只基金暴露几个行业只出现一次（每侧最多列 2 个行业）"""
    groups = {"强": [], "弱": []}
    for r in facts.get("sector_map") or []:
        for side in ("强", "弱"):
            hits = [f"{s['name']} {_pct(s['sector_pct'])}"
                    for s in r.get("sectors") or [] if s.get("side") == side]
            if hits:
                groups[side].append(f"{r['name']}（{'、'.join(hits[:2])}）")
    if not groups["强"] and not groups["弱"]:
        return None
    parts = []
    if groups["强"]:
        parts.append("吃到本周强势行业的是 " + "、".join(groups["强"][:3]))
    if groups["弱"]:
        parts.append("暴露在弱势行业的是 " + "、".join(groups["弱"][:3]))
    return "赛道：" + "；".join(parts) + "。"


def _breadth(facts: dict) -> Optional[str]:
    """市场宽度一句（2026-12-19）：只报最新一天，不做推断"""
    block = facts.get("breadth") if isinstance(facts.get("breadth"), dict) else None
    rows = (block or {}).get("breadth") or []
    if not rows:
        return None
    last = rows[-1]
    if last.get("up_1d_pct") is None or last.get("above_ma20_pct") is None:
        return None
    s = (f"市场宽度（{str(last.get('trade_date') or '')[5:]}）："
         f"上涨占比 {last['up_1d_pct']:.1f}%，站上 20 日线 {last['above_ma20_pct']:.1f}%")
    if last.get("above_ma60_pct") is not None:
        s += f"，站上 60 日线 {last['above_ma60_pct']:.1f}%"
    return s + "。"


def _sentiment(facts: dict) -> Optional[str]:
    sent = facts.get("sentiment") or {}
    val = facts.get("valuation") or {}
    parts = []
    if sent.get("limit_up_count") is not None:
        s = f"涨停 {sent['limit_up_count']} 家"
        if sent.get("prev_limit_up_avg_pct") is not None:
            s += f"，昨涨停股今日平均 {_pct(sent['prev_limit_up_avg_pct'])}"
        parts.append(s)
    if val.get("pb_pct_all") is not None:
        s = f"全A PB 全历史分位 {val['pb_pct_all']:.1f}%"
        if val.get("pb") is not None:
            s = f"全A PB {val['pb']:.2f}、全历史分位 {val['pb_pct_all']:.1f}%"
        parts.append(s)
    return "情绪与估值：" + "；".join(parts) + "。" if parts else None


def _lhb(facts: dict) -> Optional[str]:
    """龙虎榜一句（2026-12-19）：只反映上榜股票的席位交易"""
    block = facts.get("lhb")
    line = (block or {}).get("line") if isinstance(block, dict) else None
    return line or None


def _next_week(calendar: Optional[dict]) -> Optional[str]:
    if not calendar:
        return None
    evs = [e for e in calendar.get("events") or [] if e.get("impact") in ("high", "mh")]
    parts = [f"{e['date'][5:]} {e['title']}" for e in evs[:4]]
    rel = calendar.get("release") or {}
    if rel.get("total_value") is not None:
        parts.append(f"解禁 {rel['total_count']} 家、约 {rel['total_value']:,.2f} 亿元")
    return "下周：" + "；".join(parts) + "。" if parts else None


def build_summary(facts: dict, calendar: Optional[dict] = None) -> list[str]:
    """facts → 摘要句列表（纯函数）。缺数据的句子整句不出现"""
    out = []
    if s := _market(facts):
        out.append(s)
    if s := _turnover(facts):
        out.append(s)
    if s := _sectors(facts):
        out.append(s)
    if s := _overseas(facts):
        out.append(s)
    if s := _pool(facts):
        out.append(s)
    if s := _tracks(facts):
        out.append(s)
    if s := _sentiment(facts):
        out.append(s)
    if s := _lhb(facts):
        out.append(s)
    if s := _breadth(facts):
        out.append(s)
    if s := _next_week(calendar):
        out.append(s)
    return out
