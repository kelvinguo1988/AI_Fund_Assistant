"""雪球降级源回归 — 解析 / token 引导 / 失败冷却 / 请求串行（零网络，requests.get 全部打桩）

样本取自 2026-12-13 的真实返回形状：批量行情的 data 是 list、没有换手率与份额；
日线的列序是 timestamp, volume, open, high, low, close, chg, percent, turnoverrate, amount。
"""

import asyncio
import json
import sys
import os
import time
from datetime import datetime

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.data_sources import xueqiu_source as xq

_BJ = __import__("datetime").timezone(__import__("datetime").timedelta(hours=8))
_TS = int(datetime(2026, 12, 11, 14, 0, tzinfo=_BJ).timestamp() * 1000)


def _row(symbol="SH510300", **over):
    row = {"symbol": symbol, "current": 4.056, "percent": -0.64, "chg": -0.026,
           "timestamp": _TS, "volume": 1095000000, "amount": 4444856259.0,
           "market_capital": 0, "turnover_rate": None, "amplitude": 0.59, "open": 4.088,
           "last_close": 4.082, "high": 4.094, "low": 4.049, "avg_price": 4.059, "type": 13}
    row.update(over)
    return row


def _quotec(*rows):
    return {"data": list(rows), "error_code": 0, "error_description": ""}


def _day(y, m, d):
    return int(datetime(y, m, d, 15, 0, tzinfo=_BJ).timestamp() * 1000)


_KLINE = {"data": {
    "symbol": "SZ159915",
    "column": ["timestamp", "volume", "open", "high", "low", "close", "chg", "percent",
               "turnoverrate", "amount"],
    "item": [[_day(2026, 12, 11), 6.2e9, 2.22, 2.25, 2.18, 2.24, 0.05, 2.38, 0.0, 14453000000.0],
             [_day(2026, 12, 10), 5.1e9, 2.19, 2.21, 2.15, 2.19, 0.02, 0.96, 0.0, 11482000000.0]],
}}


class _Resp:
    def __init__(self, body=None, status=200, text=None, cookies=None):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body) if (text is None and body is not None) else (text or "")
        self.cookies = cookies or {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class _Net:
    """requests.get 替身：首页回匿名 cookie，接口按 responder 给响应，并记录每次调用"""

    def __init__(self):
        self.calls = []
        self.home_cookies = {"xq_a_token": "ANON", "u": "1"}
        self.responder = lambda call: _quotec(_row())

    def __call__(self, url, params=None, cookies=None, headers=None, timeout=None):
        call = {"url": url, "params": dict(params or {}), "cookies": dict(cookies or {}),
                "headers": dict(headers or {}), "timeout": timeout}
        self.calls.append(call)
        if url == xq.XQ_HOME:
            return _Resp({"home": 1}, cookies=dict(self.home_cookies))
        resp = self.responder(call)
        return resp if isinstance(resp, _Resp) else _Resp(resp)

    def api_calls(self):
        return [c for c in self.calls if c["url"] != xq.XQ_HOME]

    def home_count(self):
        return len(self.calls) - len(self.api_calls())


def _script(*responses):
    queue = list(responses)

    def _next(call):
        r = queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r if isinstance(r, _Resp) else _Resp(r)
    return _next


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    xq.reset_state()
    monkeypatch.setattr(xq, "MIN_GAP", 0.0)
    monkeypatch.setattr(xq, "GAP_JITTER", 0.0)
    yield
    xq.reset_state()


@pytest.fixture
def net(monkeypatch):
    n = _Net()
    monkeypatch.setattr(xq.requests, "get", n)
    return n


class TestSymbolAndTime:
    def test_prefix(self):
        assert xq.to_xq_symbol("510300") == "SH510300"
        assert xq.to_xq_symbol("159915") == "SZ159915"
        assert xq.to_xq_symbol("159919") == "SZ159919"
        # 588 开头的科创板归上交所（实测：映射成 SZ 拿不到数据）
        assert xq.to_xq_symbol("588080") == "SH588080"
        assert xq.to_xq_symbol("sh510300") == "SH510300"
        assert xq.to_xq_symbol("SH510300") == "SH510300"

    def test_ms_to_bj_ignores_container_tz(self):
        assert xq.ms_to_bj(_TS) == "2026-12-11 14:00:00"
        assert xq.ms_to_bj(None) == "" and xq.ms_to_bj("abc") == ""


class TestParse:
    def test_quotec_rows(self):
        rows = xq.parse_quotec([_row(), _row("SZ159915", amount=14453000000.0, percent=1.2)])
        assert set(rows) == {"510300", "159915"}
        r = rows["510300"]
        assert r["name"] == "" and r["price"] == 4.056 and r["pct"] == -0.64
        assert r["amount"] == 4444856259.0 and r["volume"] == 1095000000
        assert r["time"] == "2026-12-11 14:00:00" and r["date"] == "2026-12-11"
        assert r["turnover_rate"] is None            # ETF：雪球给 null

    def test_quotec_skips_non_standard_symbols_and_bad_numbers(self):
        rows = xq.parse_quotec([_row("BK1234"), {"symbol": "SH510500", "amount": float("nan")},
                               "junk", None, _row("SH510050", amount=0)])
        assert set(rows) == {"510500", "510050"}
        assert rows["510500"]["amount"] is None      # NaN 不能进结果
        assert rows["510050"]["amount"] == 0.0

    def test_kline_by_column_name_not_position(self):
        bars = xq.parse_kline(_KLINE["data"])
        assert [b["date"] for b in bars] == ["2026-12-10", "2026-12-11"]   # 降序输入 → 升序输出
        last = bars[1]
        assert last["amount"] == 14453000000.0       # 取的是 amount 那一列，不是 turnoverrate
        assert last["pct"] == 2.38 and last["close"] == 2.24 and last["volume"] == 6.2e9
        assert bars[0]["pct"] == 0.96

    def test_kline_tolerates_odd_shapes(self):
        assert xq.parse_kline(None) == [] and xq.parse_kline({}) == []
        # 列数对不上的行跳过，不抛错
        data = {"column": ["timestamp", "close", "amount"], "item": [[_day(2026, 12, 11), 1.0],
                                                                      [_day(2026, 12, 10), 1.0, 5.0]]}
        assert [b["amount"] for b in xq.parse_kline(data)] == [5.0]

    def test_quote_detail(self):
        quote = {"symbol": "SH510300", "name": "沪深300ETF华泰柏瑞", "current": 4.056,
                 "percent": -0.64, "amount": 4444856259.0, "volume": 1e9, "timestamp": _TS,
                 "turnover_rate": None, "total_shares": 59775787700, "volume_ratio": 1.88,
                 "iopv": 4.0578}
        row = xq.parse_quote_detail(quote)
        assert row["name"] == "沪深300ETF华泰柏瑞"
        assert row["total_shares"] == 59775787700 and row["volume_ratio"] == 1.88
        assert row["iopv"] == 4.0578 and row["date"] == "2026-12-11"
        assert xq.parse_quote_detail(None) == {} and xq.parse_quote_detail({"symbol": "X"}) == {}


class TestRequests:
    async def test_quotes_chunked_and_prefixed(self, net):
        codes = ["%06d" % (510300 + i) for i in range(65)]
        net.responder = lambda c: _quotec(*[_row(s) for s in c["params"]["symbol"].split(",")])
        out = await xq.get_quotes(codes)
        assert [c["params"]["symbol"].count(",") + 1 for c in net.api_calls()] == [30, 30, 5]
        assert len(out) == 65 and out["510364"]["price"] == 4.056
        assert net.calls[0]["url"] == xq.XQ_HOME            # 先引导一次，后面三个请求共用

    async def test_quotes_dedupes_codes(self, net):
        await xq.get_quotes(["510300", "510300", " ", "159915"])
        assert len(net.api_calls()) == 1
        assert net.api_calls()[0]["params"] == {"symbol": "SH510300,SZ159915"}

    async def test_headers_and_timeout_look_like_a_browser(self, net):
        await xq.get_quotes(["510300"])
        for call in net.calls:
            assert call["headers"]["Referer"] == "https://xueqiu.com/"
            assert "Mozilla/5.0" in call["headers"]["User-Agent"]
            assert 0 < call["timeout"] <= 20
        assert net.api_calls()[0]["cookies"]["xq_a_token"] == "ANON"

    async def test_quote_detail_and_null_quote(self, net):
        net.responder = _script({"data": {"quote": {
            "symbol": "SH510300", "name": "沪深300ETF华泰柏瑞", "amount": 4444856259.0,
            "timestamp": _TS, "total_shares": 59775787700, "volume_ratio": 1.88}}},
            {"data": {"quote": None}})
        row = await xq.get_quote_detail("510300")
        assert row["name"] == "沪深300ETF华泰柏瑞" and row["volume_ratio"] == 1.88
        assert net.api_calls()[0]["params"] == {"symbol": "SH510300", "extend": "detail"}
        # 多代码逗号拼接时雪球回 quote: null → 按「没拿到」处理，不抛错
        assert await xq.get_quote_detail("510300") == {}
        assert xq.available()

    async def test_kline_request_and_result(self, net):
        net.responder = lambda c: _KLINE
        bars = await xq.get_kline("159915", count=30)
        p = net.api_calls()[0]["params"]
        assert p["symbol"] == "SZ159915" and p["period"] == "day"
        assert p["count"] == -30 and p["type"] == "before" and p["begin"] > 0
        assert [b["date"] for b in bars] == ["2026-12-10", "2026-12-11"]
        assert bars[1]["amount"] == 14453000000.0

    async def test_empty_body_is_no_data_not_failure(self, net):
        # 2026-12-13 NAS 宿主机实测：HTTP 200 + 空正文
        net.responder = _script(_Resp(text=""))
        assert await xq.get_quotes(["510300"]) == {}
        assert xq.available()


class TestToken:
    async def test_invalid_token_refreshes_once_and_retries(self, net):
        net.responder = _script(_Resp({"error_code": 400016, "error_description": "token 失效"}),
                                _quotec(_row()))
        out = await xq.get_quotes(["510300"])
        assert out["510300"]["pct"] == -0.64
        assert net.home_count() == 2 and len(net.api_calls()) == 2
        assert xq.available()

    async def test_403_treated_as_token_and_retried(self, net):
        net.responder = _script(_Resp({}, status=403), _quotec(_row()))
        assert "510300" in await xq.get_quotes(["510300"])
        assert net.home_count() == 2

    async def test_invalid_twice_enters_cooldown(self, net):
        net.responder = _script(_Resp({"error_code": 400016}), _Resp({"error_code": 400016}))
        with pytest.raises(xq.XueqiuError) as e:
            await xq.get_quotes(["510300"])
        assert type(e.value) is xq.XueqiuError            # 对外只暴露基类
        assert not xq.available()
        left, note = xq.cooldown()
        assert 590 < left <= 600 and "XueqiuTokenInvalid" in note
        # 冷却期内：所有雪球调用直接抛错，一个请求都不发
        n = len(net.calls)
        with pytest.raises(xq.XueqiuError, match="冷却中"):
            await xq.get_kline("159915")
        with pytest.raises(xq.XueqiuError, match="冷却中"):
            await xq.get_quote_detail("510300")
        assert len(net.calls) == n

    async def test_cooldown_expires(self, net, monkeypatch):
        net.responder = _script(_Resp(text="<html>blocked</html>"))
        with pytest.raises(xq.XueqiuError):
            await xq.get_quotes(["510300"])
        assert not xq.available()
        monkeypatch.setattr(xq, "_fail_until", time.monotonic() - 1)
        assert xq.available() and xq.cooldown() == (0.0, "")
        net.responder = lambda c: _quotec(_row())
        assert "510300" in await xq.get_quotes(["510300"])

    async def test_failure_logged_with_fixed_message(self, net, monkeypatch):
        seen = []
        monkeypatch.setattr(xq, "log_source_failure", lambda **kw: seen.append(kw))
        net.responder = _script(_Resp(text="<html>blocked</html>"))
        with pytest.raises(xq.XueqiuError):
            await xq.get_kline("159915")
        assert seen[0]["module"] == "xueqiu.kline" and seen[0]["message"] == "雪球 kline 接口失败"
        assert "非 JSON" in seen[0]["detail"] and seen[0]["category"] == "other"

    async def test_network_error_also_cools_down(self, net, monkeypatch):
        seen = []
        monkeypatch.setattr(xq, "log_source_failure", lambda **kw: seen.append(kw))
        net.responder = _script(ConnectionError("connection aborted"))
        with pytest.raises(xq.XueqiuError):
            await xq.get_quotes(["510300"])
        assert not xq.available() and seen[0]["category"] == "rate_limit"
        assert "ConnectionError" in xq.cooldown()[1]

    async def test_home_without_token_is_failure(self, net):
        net.home_cookies = {"acw_tc": "x"}
        with pytest.raises(xq.XueqiuError, match="未下发"):
            await xq.get_quotes(["510300"])
        assert not xq.available()

    async def test_configured_token_overrides_homepage_token(self, net, monkeypatch):
        from backend.config import settings
        monkeypatch.setattr(settings, "XUEQIU_A_TOKEN", "MY_TOKEN", raising=False)
        await xq.get_quotes(["510300"])
        cookies = net.api_calls()[0]["cookies"]
        assert cookies["xq_a_token"] == "MY_TOKEN" and cookies["u"] == "1"


class TestPacing:
    async def test_requests_are_serial_and_spaced(self, net, monkeypatch):
        """防封：一次只放一个在途请求，上一个结束后至少 MIN_GAP 才发下一个"""
        events = []
        monkeypatch.setattr(xq, "MIN_GAP", 0.05)

        def slow(call):
            events.append(("enter", time.monotonic()))
            time.sleep(0.02)
            events.append(("exit", time.monotonic()))
            return _quotec(_row())
        net.responder = slow

        await asyncio.gather(xq.get_quotes(["510300"]), xq.get_quotes(["510500"]),
                             xq.get_quotes(["510050"]))
        assert [e[0] for e in events] == ["enter", "exit"] * 3
        # 没有嵌套：每个 enter 之前上一个已经 exit，且间隔够
        for (_, exit_at), (_, enter_at) in zip(events[1::2], events[2::2]):
            assert enter_at - exit_at >= 0.045
