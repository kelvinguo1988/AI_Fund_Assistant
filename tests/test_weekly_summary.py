"""周报「本周摘要」回归 — LLM 不可用时由事实数据直接拼摘要（零网络零 LLM）"""

import sys, os
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.services.weekly_calendar import build_calendar
from backend.services.weekly_report_render import render_html, render_summary
from backend.services.weekly_summary import build_summary

_REL = {"days": [{"date": "2026-12-14", "count": 19, "value_yi": 103.65}],
        "total_count": 19, "total_value": 103.65, "note": "n"}
_CALENDAR = build_calendar(date(2026, 12, 13), release=_REL)


def _facts():
    return {
        "week_range": ["2026-12-07", "2026-12-13"],
        "indices": [
            {"name": "上证综指", "weekly_pct": 0.29},
            {"name": "沪深300", "weekly_pct": -0.40},
            {"name": "创业板指", "weekly_pct": 1.0},
            {"name": "科创50", "weekly_pct": 2.0},
            {"name": "中证1000", "weekly_pct": 3.0},
        ],
        "us_indices": [{"name": "纳斯达克", "weekly_pct": -0.5},
                       {"name": "标普500", "weekly_pct": -0.2},
                       {"name": "道琼斯", "weekly_pct": 0.1}],
        "turnover": {"days": [], "week_total_yi": 77000.0, "avg_yi": 15500.0,
                   "prev_avg_yi": 18000.0, "wow_pct": -13.89},
        "macro": {
            "cn10y": {"date": "2026-12-11", "value": 1.85, "prev_value": 1.9, "chg": -5.0},
            "us10y": {"date": "2026-12-11", "value": 4.2, "prev_value": 4.1, "chg": 10.0},
            "usdcny": {"date": "2026-12-11", "value": 7.1, "prev_value": 7.2, "chg": -1.39},
        },
        "sectors": {
            "top": [{"name": "元件", "pct": 13.82, "net_flow": 30.0}],
            "bottom": [{"name": "银行", "pct": -1.2, "net_flow": -5.0}],
            "up_count": 60, "down_count": 30,
            "flow_top": [{"name": "元件", "net_flow": 30.0}],
            "flow_bottom": [{"name": "电力", "net_flow": -20.0}],
            "flow_in_count": 20, "flow_out_count": 70, "net_total": -651.19,
        },
        "sentiment": {"limit_up_count": 76, "prev_limit_up_avg_pct": 1.2},
        "valuation": {"pb": 2.23, "pb_pct_all": 16.5},
        "pool": {
            "rows": [{"code": "017103", "name": "大摩数字经济混合C", "weekly_pct": 18.56},
                     {"code": "510300", "name": "沪深300ETF", "weekly_pct": -0.4}],
            "top": [{"name": "大摩数字经济混合C", "weekly_pct": 18.56}],
            "bottom": [{"name": "沪深300ETF", "weekly_pct": -0.4}],
            "stats": {"n": 2, "up": 1, "down": 1, "avg": 9.08, "median": 9.08,
                      "bench": -0.4, "excess": 9.48},
        },
        "sector_map": [{"code": "017103", "name": "大摩数字经济混合C", "fund_weekly_pct": 18.56,
                        "sectors": [{"name": "消费电子", "side": "强",
                                  "exposure_pct": 6.8, "sector_pct": 9.1}]}],
    }


class TestBuildSummary:
    def test_empty_facts_no_lines(self):
        assert build_summary({}) == []
        assert render_summary({}) == ""                       # 整块不出现

    def test_full_facts_one_sentence_per_block(self):
        assert build_summary(_facts(), _CALENDAR) == [
            "市场：上证综指 +0.29%、沪深300 -0.40%、创业板指 +1.00%、科创50 +2.00%、"
            "中证1000 +3.00%，中小盘跑赢沪深300。",
            "成交：本周日均 1.55 万亿，较上周缩量 13.9%。",
            "行业：60 涨 30 跌；元件 +13.82% 领涨；银行 -1.20% 领跌。"
            "主力资金（近 5 个交易日，同花顺行业口径，各行业横向可比）："
            "净流入 20 个行业、净流出 70 个，元件净流入最多（+30.00 亿），"
            "电力净流出最多（-20.00 亿）。",
            "海外与利率：纳斯达克 -0.50%，标普500 -0.20%，"
            "美元兑人民币 7.1000（本周 -1.39%），"
            "中国 10 年期国债 1.85%（-5.0bp），美国 10 年期国债 4.20%（+10.0bp）。",
            "基金池：2 只可比基金 1 涨 1 跌，等权平均 +9.08%，中位数 +9.08%，"
            "跑赢沪深300 9.48 个百分点，大摩数字经济混合C +18.56% 领涨，"
            "沪深300ETF -0.40% 落后。",
            "赛道：吃到本周强势行业的是 大摩数字经济混合C（消费电子 +9.10%）。",
            "情绪与估值：涨停 76 家，昨涨停股今日平均 +1.20%；全A PB 2.23、全历史分位 16.5%。",
            "下周：12-14 G20 领导人峰会（美国迈阿密）；"
            "12-15 月度经济数据（11 月：工业增加值 / 社零 / 固定资产投资）；"
            "解禁 19 家、约 103.65 亿元。",
        ]

    def test_missing_block_means_no_sentence(self):
        """哪块没数据就跳过那句——不写"数据不可用"之类的占位话"""
        facts = {"indices": [{"name": "上证综指", "weekly_pct": 0.29}],
                 "turnover": {"avg_yi": 12000.0, "wow_pct": None}}
        assert build_summary(facts) == ["市场：上证综指 +0.29%。", "成交：本周日均 1.20 万亿。"]

    def test_tracks_grouped_by_fund(self):
        """同一只基金暴露几个行业只出现一次（线上实测：一只基金被重复了三遍）"""
        facts = {"sector_map": [
            {"name": "基金甲", "sectors": [
                {"name": "小家电", "side": "强", "sector_pct": 4.15},
                {"name": "黑色家电", "side": "强", "sector_pct": 2.74},
                {"name": "白色家电", "side": "强", "sector_pct": 1.71},
                {"name": "消费电子", "side": "弱", "sector_pct": -4.09}]},
            {"name": "基金乙", "sectors": [{"name": "军工", "side": "弱", "sector_pct": -5.56}]},
        ]}
        assert build_summary(facts) == [
            "赛道：吃到本周强势行业的是 基金甲（小家电 +4.15%、黑色家电 +2.74%）；"
            "暴露在弱势行业的是 基金甲（消费电子 -4.09%）、基金乙（军工 -5.56%）。"]

    def test_no_calendar_no_next_week_line(self):
        lines = build_summary(_facts())
        assert len(lines) == 7 and not lines[-1].startswith("下周")

    def test_calendar_without_big_events(self):
        cal = {"events": [{"date": "2026-12-15", "title": "LPR 报价", "impact": "mid"}]}
        assert build_summary({}, cal) == []                    # 三星事件不进摘要

    def test_small_cap_wording(self):
        same = {"indices": [{"name": "沪深300", "weekly_pct": -0.4},
                            {"name": "中证1000", "weekly_pct": -0.4}]}
        assert build_summary(same) == ["市场：沪深300 -0.40%、中证1000 -0.40%，中小盘与大盘持平。"]
        behind = {"indices": [{"name": "沪深300", "weekly_pct": 1.0},
                              {"name": "中证1000", "weekly_pct": -0.5}]}
        assert build_summary(behind) == [
            "市场：沪深300 +1.00%、中证1000 -0.50%，中小盘跑输沪深300。"]
        # 两端缺一个就不做比较
        only = {"indices": [{"name": "中证1000", "weekly_pct": -0.5}]}
        assert build_summary(only) == []

    def test_pool_excess_wording(self):
        def _lines(excess, bench):
            return build_summary({"pool": {
                "stats": {"n": 3, "up": 3, "down": 0, "avg": 2.0, "median": 2.0,
                          "bench": bench, "excess": excess}}})
        assert _lines(None, None) == ["基金池：3 只可比基金 3 涨 0 跌，等权平均 +2.00%，中位数 +2.00%。"]
        assert "跑输沪深300 0.50 个百分点" in _lines(-0.5, 2.5)[0]
        assert "持平" not in _lines(0.0, 2.0)[0] and "跑赢" not in _lines(0.0, 2.0)[0]

    def test_every_summary_number_is_on_the_page(self):
        """摘要不引入页面上没有的数字：摘要里的每个数都能在本页某个块里对上
        （所以它不需要 LLM 那套数字回查）"""
        import re

        facts = _facts()
        page = render_html(facts, None, _CALENDAR).split("</style>")[1]
        numbers = [n for line in build_summary(facts, _CALENDAR)
                   for n in re.findall(r"[+-]?\d+(?:\.\d+)?", line)]
        assert len(numbers) > 30                          # 前提：确实检查到了数字
        assert [n for n in numbers if n not in page] == []

    def test_lhb_and_breadth_lines(self):
        """龙虎榜一行 + 市场宽度一行（2026-12-19）：有数据才出现，且数字与页面一致"""
        facts = {
            "lhb": {"trade_date": "2026-12-18",
                    "line": "龙虎榜（12-18）：上榜 83 只，机构净卖出 6.40 亿"
                            "（21 只净买、27 只净卖），活跃游资 12 个。"},
            "breadth": {"breadth": [
                {"trade_date": "2026-12-18", "up_1d_pct": 55.3, "above_ma20_pct": 61.2,
                 "above_ma60_pct": 48.7, "strong_trend_n": 320, "new_high_20": 45,
                 "new_low_20": 18, "liq_top10_share": 38.4, "n_turnover_ge_10y": 210,
                 "n_turnover_ge_1y": 1420}], "lines": []},
        }
        lines = build_summary(facts)
        assert lines[0].startswith("龙虎榜（12-18）：上榜 83 只")
        assert lines[1] == ("市场宽度（12-18）：上涨占比 55.3%，站上 20 日线 61.2%，"
                            "站上 60 日线 48.7%。")
        page = render_html(facts).split("</style>")[1]
        for line in lines:
            assert line in page

    def test_no_lhb_or_breadth_no_lines(self):
        assert build_summary({"lhb": {"trade_date": "2026-12-18", "status": "failed"},
                              "breadth": {"breadth": []}}) == []
        assert build_summary({"lhb": None, "breadth": None}) == []


class TestRenderSummary:
    def test_prefers_llm_narrative(self):
        narr = {"text": "综述 <b>x</b>", "model": "m", "error": "",
                "audit": {"checked": 3, "verified": 3, "unverified": [], "coverage": 1.0}}
        html = render_summary({}, narr)
        assert "AI 综述" in html and "本周摘要" not in html
        assert "全部 3 个数字可在事实数据中对账" in html
        assert "<b>" not in html and "&lt;b&gt;" in html
        assert "由 m 基于本页事实数据生成" in html

    def test_partial_audit_badge(self):
        narr = {"text": "t", "model": "", "error": "",
                "audit": {"checked": 4, "verified": 2, "unverified": ["21", "0"], "coverage": 0.5}}
        html = render_summary({}, narr)
        assert "2/4 个数字可对账，2 个已标注「未经核实」" in html

    def test_llm_failed_shows_reason_then_facts(self):
        """叙事开启但失败：说明原因，再用事实数据拼摘要（不冒充 AI 综述）"""
        html = render_summary(_facts(), {"text": "", "audit": None, "model": "",
                                         "error": "模型调用失败: RuntimeError"})
        assert "本周摘要" in html and "AI 综述" in html
        assert "AI 综述未生成：模型调用失败: RuntimeError。以下由事实数据自动汇总。" in html
        assert "以下由事实数据自动汇总" in html
        assert "<li>市场：上证综指 +0.29%" in html

    def test_not_enabled_never_mentions_ai(self):
        html = render_summary(_facts())
        assert "AI" not in html and "本周摘要" in html
