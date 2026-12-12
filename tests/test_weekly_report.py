"""基金池周度复盘回归 — 纯函数/赛道映射/渲染降级/endpoint（零网络）

conftest 已屏蔽重网络；采集器本身用 monkeypatch stub，只测编排与降级逻辑。
"""

import sys, os
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.services import weekly_report_service as wrs
from backend.services.weekly_report_render import render_html, fmt_pct, esc


# ── 周窗口 ───────────────────────────────────────────────────────────

class TestWeekWindow:
    def test_monday_to_sunday(self):
        # 2026-11-29 是周日
        assert wrs.week_window(date(2026, 11, 29)) == (date(2026, 11, 23), date(2026, 11, 29))
        # 周中任意一天都归同一周
        assert wrs.week_window(date(2026, 11, 25)) == (date(2026, 11, 23), date(2026, 11, 29))

    def test_week_close_dates(self):
        dates = ["2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24",
                 "2026-11-25", "2026-11-26", "2026-11-27"]
        # 周日看：上周最后交易日 11-20 → 本周最后 11-27
        assert wrs.week_close_dates(dates, date(2026, 11, 29)) == ("2026-11-20", "2026-11-27")
        # 周中（周三）看：本周至今最后一天 11-25
        assert wrs.week_close_dates(dates, date(2026, 11, 25)) == ("2026-11-20", "2026-11-25")

    def test_midweek_truncates_future_dates(self):
        """周三生成周报：不得把周五收盘算进"本周涨跌"（单测抓出的真 bug）"""
        dates = ["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25",
                 "2026-11-26", "2026-11-27"]
        # 截至 11-25：本周最后一天是 11-25，不是 11-27
        assert wrs.week_close_dates(dates, date(2026, 11, 25)) == ("2026-11-20", "2026-11-25")
        s = wrs.weekly_series(dates, [3954.68, 3958.14, 3963.67, 3898.24, 3900.55, 4063.06],
                              date(2026, 11, 25))
        assert s["last_date"] == "2026-11-25"
        assert [d["date"] for d in s["daily"]] == ["2026-11-23", "2026-11-24", "2026-11-25"]

    def test_week_without_trading_days(self):
        """整周假期（周一到 end 无交易日）：this=None，不给假周涨跌"""
        # 2026-10-05~10-11 整周在国庆假期内（09-30 休市前最后交易日，10-12 复市）
        dates = ["2026-09-30", "2026-10-12"]
        assert wrs.week_close_dates(dates, date(2026, 10, 7)) == ("2026-09-30", None)


# ── 周涨跌（用沪深300 真实收盘锁定：与外部周报逐位一致）────────────

class TestWeeklySeries:
    DATES = ["2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24",
             "2026-11-25", "2026-11-26", "2026-11-27"]
    CLOSES = [3932.35, 3954.68, 3958.14, 3963.67, 3898.24, 3900.55, 4063.06]

    def test_hs300_matches_external_report(self):
        s = wrs.weekly_series(self.DATES, self.CLOSES, date(2026, 11, 29))
        assert s["weekly_pct"] == 2.74          # 外部周报：沪深300 +2.74%
        assert s["prev_date"] == "2026-11-20" and s["last_date"] == "2026-11-27"
        daily = [(d["date"][5:], d["pct"]) for d in s["daily"]]
        # 外部周报逐日：+0.09 +0.14 -1.65 +0.06 +4.17
        assert daily == [("11-23", 0.09), ("11-24", 0.14), ("11-25", -1.65),
                         ("11-26", 0.06), ("11-27", 4.17)]

    def test_insufficient_data_gives_none(self):
        s = wrs.weekly_series(["2026-11-27"], [4063.06], date(2026, 11, 29))
        assert s["weekly_pct"] is None

    def test_pct_change_guards(self):
        assert wrs.pct_change(100.0, 102.0) == 2.0
        assert wrs.pct_change(0, 1.0) is None       # 除零
        assert wrs.pct_change(None, 1.0) is None
        assert wrs.pct_change(100.0, None) is None


# ── 赛道暴露解析（真实落库格式是字符串不是 JSON）─────────────────────

class TestParseExposure:
    def test_real_format(self):
        txt = "光模块/CPO×3 27.0%, 新能源×2 16.7%, AI服务器×1 14.5% (覆盖87%)"
        items = wrs.parse_exposure(txt)
        assert items[0] == ("光模块/CPO", 3, 27.0)
        assert len(items) == 3
        assert wrs.exposure_coverage(txt) == 87.0

    def test_empty_and_garbage(self):
        assert wrs.parse_exposure(None) == []
        assert wrs.parse_exposure("") == []
        assert wrs.parse_exposure("not a valid exposure") == []

    def test_label_with_slash_not_split(self):
        """赛道名含 '/' 不能被当分隔符"""
        assert wrs.parse_exposure("PCB/覆铜板×1 2.8% (覆盖10%)") == [("PCB/覆铜板", 1, 2.8)]


# ── 赛道-基金映射（纯函数）───────────────────────────────────────────

class TestSectorMap:
    SECTORS = [{"name": "半导体", "pct": 12.0}, {"name": "通信设备", "pct": 10.0},
               {"name": "消费电子", "pct": 8.0}, {"name": "银行", "pct": 0.5},
               {"name": "煤炭", "pct": -2.0}, {"name": "电力", "pct": -1.5},
               {"name": "医药", "pct": 3.0}, {"name": "汽车", "pct": 2.0},
               {"name": "钢铁", "pct": 1.0}, {"name": "传媒", "pct": 1.5}]

    def test_strong_sector_hit(self):
        funds = [{"code": "007491", "name": "信息创新", "weekly_pct": 9.0,
                  "exposure": [("半导体设备材料", 6, 55.3)]}]
        out = wrs.map_sectors_to_pool(funds, self.SECTORS)
        assert len(out) == 1
        assert out[0]["sectors"][0]["name"] == "半导体"
        assert out[0]["sectors"][0]["side"] == "强"

    def test_no_match_returns_empty(self):
        """概念赛道（光模块/CPO）在行业榜无对应 → 不映射，不硬凑"""
        funds = [{"code": "510300", "name": "沪深300ETF", "weekly_pct": 2.0,
                  "exposure": [("光模块/CPO", 2, 7.6)]}]
        assert wrs.map_sectors_to_pool(funds, self.SECTORS) == []

    def test_empty_sectors(self):
        assert wrs.map_sectors_to_pool([{"code": "x", "name": "y", "exposure": []}], []) == []
        assert wrs.map_sectors_to_pool([], self.SECTORS) == []


# ── 渲染降级（数据缺失必须显式"—"，不得出现假 0 或 None 字样）────────

class TestRenderDegrade:
    def test_empty_facts_render_without_crash(self):
        html = render_html({"week_range": ["2026-11-23", "2026-11-29"]})
        assert "基金池周度复盘" in html
        body = html.split("</style>")[1]
        assert "None" not in body and "nan" not in body

    def test_fmt_pct_none_is_dash(self):
        assert "—" in fmt_pct(None) and "0.00" not in fmt_pct(None)
        assert 'class="up"' in fmt_pct(1.5) and "+1.50%" in fmt_pct(1.5)
        assert 'class="down"' in fmt_pct(-2.0)

    def test_escapes_fund_name(self):
        assert esc("<script>x</script>") == "&lt;script&gt;x&lt;/script&gt;"

    def test_full_facts_render_has_all_cards(self):
        facts = {
            "week_range": ["2026-11-23", "2026-11-29"],
            "indices": [{"name": "上证综指", "weekly_pct": 2.06, "last_close": 3606.49,
                         "prev_date": "2026-11-20", "last_date": "2026-11-27",
                         "daily": [{"date": "2026-11-27", "pct": 3.73}]}],
            "sectors": {"top": [{"name": "元件", "pct": 13.82}], "bottom": [],
                        "count": 90, "all_up": False, "source_note": "同花顺"},
            "em_sectors": {"top": [{"name": "半导体设备", "pct": 17.6, "leader": "X"}],
                           "bottom": [], "count": 496, "all_up": False,
                           "source_note": "东财"},
            "fund_flow": {"days": [{"date": "2026-11-27", "主力净流入": 1076.73,
                                     "超大单净流入": 892.98, "大单净流入": 183.75,
                                     "中单净流入": -679.73, "小单净流入": -396.99}],
                          "weekly_total": 1076.73,
                          "weekly_by_tier": {"超大单净流入": 892.98, "小单净流入": -396.99,
                                             "大单净流入": 183.75, "中单净流入": -679.73,
                                             "主力净流入": 1076.73},
                          "source_note": "东财口径"},
            "sentiment": {"date": "2026-11-27", "limit_up_count": 417,
                          "prev_limit_up_avg_pct": 5.8, "note": ""},
            "valuation": {"date": "2026-11-27", "pb": 2.23, "pb_pct_all": 16.5,
                          "pb_pct_10y": 13.8},
            "pool": {"top": [{"code": "017103", "name": "大摩数字经济混合C",
                              "weekly_pct": 18.56}],
                     "bottom": [{"code": "019059", "name": "绿色电力ETF",
                                 "weekly_pct": -1.75}],
                     "count": 57, "unavailable": 1},
            "sector_map": [{"code": "017103", "name": "大摩数字经济混合C",
                            "fund_weekly_pct": 18.56,
                            "sectors": [{"name": "消费电子", "side": "强",
                                         "exposure_pct": 6.8, "sector_pct": 13.82}]}],
        }
        html = render_html(facts)
        for title in ("一、主要指数表现", "二、本周板块表现", "三、大盘资金流向",
                      "四、市场情绪与估值", "五、我的基金池本周表现",
                      "六、赛道映射"):
            assert title in html, title
        assert "+2.06%" in html and "417 只" in html and "+18.56%" in html
        # 大小单方向背离 → 结构观察出现
        assert "结构观察" in html


# ── 采集器编排（stub 掉网络）────────────────────────────────────────

@pytest.mark.asyncio
async def test_collect_facts_assembles_and_degrades(db_session, monkeypatch):
    """市场层任一采集器失败 → 对应块降级为空，其余照常；缓存生效"""
    wrs.reset_cache()
    calls = {"indices": 0}

    async def _fake_indices(end):
        calls["indices"] += 1
        return [{"name": "上证综指", "weekly_pct": 2.06, "last_close": 3606.49,
                 "prev_date": "2026-11-20", "last_date": "2026-11-27", "daily": []}]

    async def _boom():
        raise RuntimeError("上游挂了")

    async def _fake_pool(db, end):
        return [{"code": "017103", "name": "大摩数字经济混合C", "weekly_pct": 18.56,
                 "last_date": "2026-11-27", "error": None}]

    async def _fake_sectors():
        return {"rows": [{"name": "消费电子", "pct": 13.82, "net_flow": None}],
                "source_note": "同花顺"}

    monkeypatch.setattr(wrs, "fetch_indices", _fake_indices)
    monkeypatch.setattr(wrs, "fetch_sector_rank", _fake_sectors)
    monkeypatch.setattr(wrs, "fetch_sector_snapshot", _boom)      # 东财板块挂
    monkeypatch.setattr(wrs, "fetch_market_fund_flow", _boom)     # 资金流挂
    monkeypatch.setattr(wrs, "fetch_sentiment", _boom)            # 情绪挂
    monkeypatch.setattr(wrs, "fetch_market_valuation", _boom)     # 估值挂
    monkeypatch.setattr(wrs, "fetch_pool_weekly", _fake_pool)

    facts = await wrs.collect_facts(db_session, end=date(2026, 11, 29))
    assert facts["indices"][0]["weekly_pct"] == 2.06
    assert facts["sectors"]["top"][0]["name"] == "消费电子"
    assert facts["pool"]["count"] == 1 and facts["pool"]["unavailable"] == 0
    # 失败块降级为空结构（不抛、不留 None 顶层键）
    assert facts["fund_flow"]["days"] == []
    assert facts["em_sectors"]["count"] == 0
    assert facts["sentiment"]["limit_up_count"] is None
    assert facts["valuation"]["pb_pct_all"] is None
    assert facts["week_range"] == ["2026-11-23", "2026-11-29"]

    # 缓存：第二次不再触发采集
    facts2 = await wrs.collect_facts(db_session, end=date(2026, 11, 29))
    assert calls["indices"] == 1 and facts2 is facts
    # force 突破
    await wrs.collect_facts(db_session, end=date(2026, 11, 29), force=True)
    assert calls["indices"] == 2
    wrs.reset_cache()


@pytest.mark.asyncio
async def test_weekly_report_endpoint(db_session, monkeypatch):
    from fastapi.responses import HTMLResponse

    from backend.routers.analysis import weekly_report

    seen = {}

    async def _fake(db, end=None, force=False, with_policy=False):
        seen["with_policy"] = with_policy
        return {"week_range": ["2026-11-23", "2026-11-29"], "indices": []}

    monkeypatch.setattr("backend.services.weekly_report_service.collect_facts", _fake)
    wrs.reset_cache()

    resp = await weekly_report(fmt="html", week_end="2026-11-29", force=False,
                               policy=False, narrate=False, calendar=False, save=False, db=db_session)
    assert isinstance(resp, HTMLResponse)
    assert "基金池周度复盘" in resp.body.decode()
    assert seen["with_policy"] is False, "默认不采政策信号（防封）"

    # JSON 结构：{facts, narrative}；未开叙事时 narrative 为 None
    resp = await weekly_report(fmt="json", week_end=None, force=False,
                               policy=True, narrate=False, calendar=False, save=False, db=db_session)
    assert resp.data["facts"]["week_range"] == ["2026-11-23", "2026-11-29"]
    assert resp.data["facts"]["generated_at"]   # 入口填北京时间
    assert resp.data["narrative"] is None
    assert resp.data["calendar"] is None   # 未开启日历
    assert seen["with_policy"] is True, "policy=true 应透传到采集层"

    import fastapi
    with pytest.raises(fastapi.HTTPException) as ei:
        await weekly_report(fmt="html", week_end="2026/11/29", force=False,
                            policy=False, narrate=False, calendar=False, save=False, db=db_session)
    assert ei.value.status_code == 400


@pytest.mark.asyncio
async def test_weekly_report_save_and_similar(db_session, monkeypatch):
    """save=true → 精简 facts 落库 + 历史足够时出相似周对照"""
    from backend.routers.analysis import weekly_report

    def _f(week_end, pb):
        return {"week_end": week_end, "week_range": ["2026-11-23", "2026-11-29"],
                "indices": [{"name": "沪深300", "weekly_pct": 2.74, "last_close": 4063.06,
                             "daily": []}],
                "valuation": {"pb_pct_all": pb},
                "fund_flow": {}, "sentiment": {}, "pool": {}, "sectors": {}}

    # 先存 4 周历史（不经 endpoint）
    for wk, pb in (("2026-11-01", 30.0), ("2026-11-08", 28.0),
                   ("2026-11-15", 17.2), ("2026-11-22", 25.0)):
        await wrs.save_weekly_facts(db_session, _f(wk, pb))

    async def _fake(db, end=None, force=False, with_policy=False):
        return _f("2026-11-29", 16.5)

    monkeypatch.setattr("backend.services.weekly_report_service.collect_facts", _fake)

    resp = await weekly_report(fmt="json", week_end="2026-11-29", force=False,
                               policy=False, narrate=False, calendar=False,
                               save=True, db=db_session)
    assert resp.data["saved"]["weeks"] == 5
    assert resp.data["saved"]["saved_week"] == "2026-11-29"
    assert resp.data["saved"]["history_weeks"] == 5
    sw = resp.data["facts"]["similar_week"]
    assert sw["week_end"] == "2026-11-15"          # 17.2 最接近 16.5
    assert sw["hs300_weekly_pct"] == 2.74             # 历史周的沪深300 周涨跌

    # 未开启 save 时不落库、不出对照
    resp = await weekly_report(fmt="json", week_end=None, force=False,
                               policy=False, narrate=False, calendar=False,
                               save=False, db=db_session)
    assert resp.data["saved"] is None
    assert "similar_week" not in resp.data["facts"]


@pytest.mark.asyncio
async def test_default_week_is_sunday_and_calendar_works_without_week_end(db_session, monkeypatch):
    """回归：不传 week_end 时 end 是本周周日（与定时任务、「立即生成」同键），
    且 calendar=true 不能因为 end 为 None 在 `end + timedelta` 上 TypeError"""
    from datetime import date as _date

    from backend.routers.analysis import weekly_report

    seen = {}

    def _f(week_end):
        return {"week_end": week_end, "week_range": [], "indices": [], "valuation": {},
                "fund_flow": {}, "sentiment": {}, "pool": {}, "sectors": {}}

    async def _fake(db, end=None, force=False, with_policy=False):
        seen["end"] = end
        # 与真实 collect_facts 一致：end 为 None 也能跑，保证用例走到日历那步
        return _f((end or _date.today()).isoformat())

    async def _no_release(*a, **k):
        return []

    monkeypatch.setattr("backend.services.weekly_report_service.collect_facts", _fake)
    monkeypatch.setattr("backend.services.weekly_calendar.release_events", _no_release)
    resp = await weekly_report(fmt="json", week_end=None, force=False, policy=False,
                               narrate=False, calendar=True, save=True, db=db_session)
    assert seen["end"].weekday() == 6
    assert resp.data["calendar"] is not None
    assert resp.data["saved"]["saved_week"] == seen["end"].isoformat()


@pytest.mark.asyncio
async def test_week_end_is_pure_date_with_policy(db_session, monkeypatch):
    """回归：开启政策采集时缓存键带 "|p" 后缀，
    week_end 不能被污染成 "2026-11-29|p"（否则历史落库同一周存两条）"""
    async def _none(*a, **k):
        return []
    async def _empty_flow(end):
        return {"days": [], "weekly_total": None}
    async def _empty_sent(end):
        return {"limit_up_count": None}
    async def _empty_val():
        return {"pb_pct_all": None}
    async def _empty_sector():
        return {"rows": [], "source_note": ""}
    async def _empty_policy(end):
        return {"items": [], "note": ""}

    monkeypatch.setattr(wrs, "fetch_indices", _none)
    monkeypatch.setattr(wrs, "fetch_pool_weekly", _none)
    monkeypatch.setattr(wrs, "fetch_sector_rank", _empty_sector)
    monkeypatch.setattr(wrs, "fetch_sector_snapshot", _empty_sector)
    monkeypatch.setattr(wrs, "fetch_market_fund_flow", _empty_flow)
    monkeypatch.setattr(wrs, "fetch_sentiment", _empty_sent)
    monkeypatch.setattr(wrs, "fetch_market_valuation", _empty_val)
    monkeypatch.setattr(wrs, "fetch_policy_signals", _empty_policy)
    wrs.reset_cache()

    facts = await wrs.collect_facts(db_session, end=date(2026, 11, 29), with_policy=True)
    assert facts["week_end"] == "2026-11-29"
    assert "|" not in facts["week_end"]
    # 落库键也是纯日期
    r = await wrs.save_weekly_facts(db_session, facts)
    assert r["saved_week"] == "2026-11-29"
    # 带不带政策是两份缓存，互不覆盖
    await wrs.collect_facts(db_session, end=date(2026, 11, 29), with_policy=False)
    assert facts["policy"] is not None       # 第二次调用没把第一份的政策块冲掉
    wrs.reset_cache()
