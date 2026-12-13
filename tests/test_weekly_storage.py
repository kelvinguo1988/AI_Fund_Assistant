"""周度 facts 历史落库回归 — 精简 / 存取 / 相似周 / 上限（零网络）"""

import sys, os

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.services import weekly_report_service as wrs


def _facts(week_end, pb_pct, hs300, limit_up):
    return {
        "week_end": week_end,
        "indices": [{"name": "沪深300", "weekly_pct": hs300, "last_close": 4000.0,
                   "daily": [{"date": week_end, "pct": 1.0}]},
                  {"name": "cyb", "weekly_pct": 3.0, "last_close": 2400.0}],
        "us_indices": [{"name": "纳斯达克", "weekly_pct": -0.5,
                      "daily": [{"date": week_end, "pct": -0.1}]}],
        "turnover": {"days": [{"date": week_end, "total_yi": 15000.0}],
                   "week_total_yi": 15000.0, "avg_yi": 15000.0,
                   "prev_avg_yi": 18000.0, "wow_pct": -16.67},
        "macro": {"cn10y": {"date": week_end, "value": 1.85, "prev_value": 1.9, "chg": -5.0},
                "us10y": None, "usdcny": None},
        "valuation": {"date": week_end, "pb": 2.2, "pb_pct_all": pb_pct,
                   "pb_pct_10y": 10.0},
        "sentiment": {"date": week_end, "limit_up_count": limit_up,
                   "prev_limit_up_avg_pct": 1.0, "note": "x"},
        "pool": {"top": [{"code": "1", "name": "a", "weekly_pct": 9.0, "error": None}],
               "bottom": [], "count": 1, "unavailable": 0,
               "stats": {"total": 1, "n": 1, "unavailable": 0, "up": 1, "down": 0,
                         "flat": 0, "avg": 9.0, "median": 9.0, "bench": None,
                         "excess": None}},
        "sectors": {"top": [{"name": "s", "pct": 5.0, "net_flow": 1.0}],
                 "bottom": [], "count": 90, "all_up": False,
                 "up_count": 60, "down_count": 30, "net_total": -651.19},
    }


class TestSlim:
    def test_strips_daily_and_noise(self):
        slim = wrs.slim_facts_for_storage(_facts("2026-11-29", 16.5, 2.74, 417))
        assert slim["week_end"] == "2026-11-29"
        assert "daily" not in slim["indices"][0]          # 逐日明细不落库
        assert "daily" not in slim["us_indices"][0]
        assert "days" not in slim["turnover"] and "prev_avg_yi" not in slim["turnover"]
        assert "note" not in slim["sentiment"]            # 文案不落库
        assert "error" not in slim["pool"]["top"][0]
        assert slim["valuation"]["pb_pct_all"] == 16.5
        assert slim["indices"][0]["weekly_pct"] == 2.74
        # 下周的成交额环比从历史取上周日均（省掉回补上周的 10 个请求）
        assert slim["turnover"]["avg_yi"] == 15000.0 and slim["turnover"]["wow_pct"] == -16.67
        assert slim["macro"]["cn10y"]["value"] == 1.85
        assert slim["pool"]["stats"]["avg"] == 9.0
        assert "net_total" not in slim["sectors"]    # 落库也去掉误导性的绝对净额


class TestStore:
    @pytest.mark.asyncio
    async def test_save_load_and_overwrite(self, db_session):
        r = await wrs.save_weekly_facts(db_session, _facts("2026-11-15", 20.0, 1.0, 100))
        assert r == {"weeks": 1, "saved_week": "2026-11-15"}
        await wrs.save_weekly_facts(db_session, _facts("2026-11-22", 18.0, -1.0, 200))
        # 同周重存 = 覆盖，不重复
        r = await wrs.save_weekly_facts(db_session, _facts("2026-11-22", 17.0, -1.0, 200))
        assert r["weeks"] == 2
        hist = await wrs.load_weekly_history(db_session)
        assert [h["week_end"] for h in hist] == ["2026-11-15", "2026-11-22"]
        assert hist[1]["valuation"]["pb_pct_all"] == 17.0

    @pytest.mark.asyncio
    async def test_empty_history(self, db_session):
        assert await wrs.load_weekly_history(db_session) == []
        assert await wrs.save_weekly_facts(db_session, {}) == {"weeks": 0, "saved_week": None}

    @pytest.mark.asyncio
    async def test_same_week_filed_once_whatever_date_is_passed(self, db_session):
        """回归：三个入口传进来的 end 不同（生成当天 / 本周周日 / 调用方指定日期），
        历史里同一周只能有一条——归档键归到所在周的周日"""
        await wrs.save_weekly_facts(db_session, _facts("2026-12-12", 20.0, 1.0, 100))   # 周六
        r = await wrs.save_weekly_facts(db_session, _facts("2026-12-09", 18.0, -1.0, 200))  # 同周周三
        assert r == {"weeks": 1, "saved_week": "2026-12-13"}
        hist = await wrs.load_weekly_history(db_session)
        assert [h["week_end"] for h in hist] == ["2026-12-13"]
        assert hist[0]["valuation"]["pb_pct_all"] == 18.0            # 后存的覆盖

    @pytest.mark.asyncio
    async def test_unparseable_week_is_not_stored(self, db_session):
        assert await wrs.save_weekly_facts(
            db_session, _facts("not-a-date", 20.0, 1.0, 100)) == {"weeks": 0, "saved_week": None}
        assert await wrs.load_weekly_history(db_session) == []


class TestSimilarWeek:
    def _hist(self):
        return [wrs.slim_facts_for_storage(f) for f in [
            _facts("2026-10-25", 50.0, 1.0, 100),
            _facts("2026-11-01", 30.0, 2.0, 150),
            _facts("2026-11-08", 40.0, -1.0, 120),
            _facts("2026-11-15", 17.2, 3.0, 300),
            _facts("2026-11-29", 16.5, 2.74, 417),
        ]]

    def test_finds_nearest_prior_week(self):
        sw = wrs.valuation_history_note(self._hist())
        assert sw["week_end"] == "2026-11-15"      # 17.2 最接近 16.5
        assert sw["pb_pct_all"] == 17.2
        assert sw["hs300_weekly_pct"] == 3.0
        assert sw["sample_weeks"] == 4

    def test_never_matches_current_week(self):
        """当周不能匹配到自己（否则是平常恒真）"""
        h = self._hist()
        h[-1]["valuation"]["pb_pct_all"] = 0.0
        sw = wrs.valuation_history_note(h)
        assert sw["week_end"] != "2026-11-29"

    def test_too_few_weeks_no_conclusion(self):
        h = self._hist()[:3]
        assert wrs.valuation_history_note(h) is None

    def test_missing_current_pb(self):
        h = self._hist()
        h[-1]["valuation"]["pb_pct_all"] = None
        assert wrs.valuation_history_note(h) is None


class TestCap:
    @pytest.mark.asyncio
    async def test_oldest_weeks_trimmed(self, db_session, monkeypatch):
        monkeypatch.setattr(wrs, "WEEKLY_FACTS_MAX_WEEKS", 3)
        for wk, pb in (("2026-11-01", 30.0), ("2026-11-08", 28.0),
                    ("2026-11-15", 20.0), ("2026-11-22", 18.0)):
            r = await wrs.save_weekly_facts(db_session, _facts(wk, pb, 1.0, 100))
        assert r["weeks"] == 3                       # 不超上限
        hist = await wrs.load_weekly_history(db_session)
        assert [h["week_end"] for h in hist] == ["2026-11-08", "2026-11-15", "2026-11-22"]
