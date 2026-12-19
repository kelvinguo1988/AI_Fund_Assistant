"""同花顺接入前验证脚本的自测（2026-12-19，docs/HITHINK_BORROW_PLAN.md 第 0 步）

## 为什么需要
脚本本身要发真实请求，但它的判断逻辑必须能离线验证 —— 否则拿到 Key 再跑时，
分不清是"接口和文档不符"还是"脚本写错了"。

## 怎么做到零出网
用录下来的两份真实响应（不带 Key / 无效 Key，见 tests/fixtures/hithink_*.json）
和一个假的传输层把整条路径走一遍；禁网闸会抓住任何漏网的真实请求。
"""

import importlib.util
import io
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))


def _load():
    spec = importlib.util.spec_from_file_location(
        "verify_hithink_source", _ROOT / "scripts" / "verify_hithink_source.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


v = _load()
FIXTURES = _ROOT / "tests" / "fixtures"


class _Resp(io.BytesIO):
    def __init__(self, status, payload):
        super().__init__(payload)
        self.status = status


class _Opener:
    """替身传输层：按顺序返回预置响应，并记下每个请求的 URL 和是否带了 Key。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.seen = []

    def open(self, req, timeout=0):
        self.seen.append((req.full_url, req.get_header("X-api-key")))
        status, payload = self.responses.pop(0)
        if isinstance(payload, Exception):
            raise payload
        return _Resp(status, payload)


@pytest.fixture
def fake(monkeypatch):
    def install(responses):
        opener = _Opener(responses)
        monkeypatch.setattr(v.request, "build_opener", lambda *a, **k: opener)
        monkeypatch.setattr(v, "MIN_GAP", 0.0)
        return opener
    return install


def _envelope(code, message="x"):
    return json.dumps({"code": code, "message": message, "data": None,
                       "request_id": "req-1"}).encode()


class TestHelpers:
    def test_envelope_code_accepts_int_and_numeric_string(self):
        assert v.envelope_code({"code": 0}) == 0
        assert v.envelope_code({"code": 2003}) == 2003
        assert v.envelope_code({"code": "2003"}) == 2003

    def test_envelope_code_rejects_garbage(self):
        assert v.envelope_code({"code": "oops"}) is None
        assert v.envelope_code({"code": None}) is None
        assert v.envelope_code(None) is None

    def test_to_thscode_by_exchange_prefix(self):
        assert v.to_thscode("510300") == "510300.SH"
        assert v.to_thscode("159915") == "159915.SZ"

    @pytest.mark.parametrize("when, expected", [
        ((2026, 12, 19, 10, 0), "closed"),    # 周六
        ((2026, 12, 22, 10, 0), "open"),      # 周二 10:00
        ((2026, 12, 22, 12, 0), "closed"),    # 午间休市
        ((2026, 12, 22, 14, 59), "open"),
        ((2026, 12, 22, 15, 0), "closed"),    # 收盘后两边都是定稿数 → 容差应收紧
    ])
    def test_market_phase(self, when, expected):
        assert v.market_phase(datetime(*when, tzinfo=v.BJ)) == expected

    def test_parse_tencent_amount_converted_to_yuan(self):
        fields = [""] * 50
        fields[1], fields[2], fields[3] = "沪深300ETF", "510300", "4.753"
        fields[30], fields[37] = "20261219150003", "790923.41"
        text = 'v_pv_none_match="1";\n v_sh510300="' + "~".join(fields) + '";\n'
        rows = v.parse_tencent(text)
        assert rows["510300"]["price"] == 4.753
        assert rows["510300"]["amount"] == pytest.approx(790923.41e4)
        assert rows["510300"]["time"] == "20261219150003"
        assert list(rows) == ["510300"]      # v_pv_none_match 不是行情行


class TestRunner:
    def test_rate_limit_latches_and_sends_nothing_more(self, fake):
        fake([(429, _envelope(4001, "rate_limited")), (200, _envelope(0))])
        r = v.Runner("k", None)
        with pytest.raises(v.Stop) as e:
            r.call("first", "/api/fund/market/snapshot", {})
        assert e.value.exit_code == 3
        assert r.count == 1
        with pytest.raises(v.Stop):
            r.call("second", "/api/a-share/calendar/trading-days", {})
        assert r.count == 1                 # 上锁后连传输层都没碰

    def test_auth_rejection_only_stops_in_strict_mode(self, fake):
        fake([(200, _envelope(2003, "Invalid or revoked API key"))] * 2)
        r = v.Runner("bad", None)
        status, body = r.call("contract", "/api/fund/market/snapshot", {})
        assert status == 200 and v.envelope_code(body) == 2003    # 契约检查阶段：这就是预期
        r.strict_auth = True
        with pytest.raises(v.Stop) as e:
            r.call("auth", "/api/fund/market/snapshot", {})
        assert e.value.exit_code == 4

    def test_business_errors_are_not_retried(self, fake):
        """1xxx/3xxx 是调用方能修的错：返回给调用方，不重试、不上锁。"""
        fake([(200, _envelope(3001, "not found")), (200, _envelope(0))])
        r = v.Runner("k", None)
        r.strict_auth = True
        _, body = r.call("unknown", "/api/fund/market/snapshot", {"thscode": "000000.SH"})
        assert v.envelope_code(body) == 3001
        assert r.stopped is None and r.count == 1
        assert r.call("next", "/api/x", {})[0] == 200

    def test_network_error_latches(self, fake):
        fake([OSError("connection reset")])
        r = v.Runner("k", None)
        with pytest.raises(v.Stop) as e:
            r.call("x", "/api/x", {})
        assert e.value.exit_code == 1 and r.count == 0

    def test_key_goes_only_in_header(self, fake):
        opener = fake([(200, _envelope(0))])
        v.Runner("sk-test", None).call("x", "/api/meta/tickers/search", {"q": "510300"})
        [(url, header)] = opener.seen
        assert header == "sk-test"
        assert url == "https://fuyao.aicubes.cn/api/meta/tickers/search?q=510300"


class TestFixtureSaving:
    def test_response_echoing_key_is_not_written(self, tmp_path):
        r = v.Runner("sk-secret", tmp_path)
        r._save("leaky", b'{"code":0,"echo":"sk-secret"}')
        assert list(tmp_path.iterdir()) == []
        r._save("clean", b'{"code":0}')
        assert [p.name for p in tmp_path.iterdir()] == ["00_clean.json"]

    def test_no_key_mode_still_saves(self, tmp_path):
        v.Runner("", tmp_path)._save("noauth", b'{"code":2003}')
        assert [p.name for p in tmp_path.iterdir()] == ["00_noauth.json"]


class TestNoAuthFlow:
    def test_recorded_responses_pass_with_exactly_two_requests(self, fake):
        noauth = (FIXTURES / "hithink_noauth_snapshot.json").read_bytes()
        badauth = (FIXTURES / "hithink_badauth_snapshot.json").read_bytes()
        opener = fake([(200, noauth), (200, badauth)])
        r = v.Runner("", None)
        v.check_no_auth(r)
        assert [state for _, state, _ in r.results] == ["通过"] * 4
        assert [key for _, key in opener.seen] == [None, "invalid-key-for-contract-check"]
        assert r.key == ""                      # 检查完把 Key 还原，不影响后面的鉴权检查
        assert r.count == 2 and r.stopped is None

    def test_live_contract_change_is_reported(self, fake):
        """线上若改成文档写的 2001 仍算通过；改成别的必须报不符，不能悄悄放过。"""
        fake([(200, _envelope(2001)), (200, _envelope(2001))])
        r = v.Runner("", None)
        v.check_no_auth(r)
        assert "不符" not in [state for _, state, _ in r.results]

        fake([(200, _envelope(4003)), (200, _envelope(4003))])
        r = v.Runner("", None)
        v.check_no_auth(r)
        assert [state for _, state, _ in r.results].count("不符") >= 2

    def test_main_without_auth_exits_0(self, fake, monkeypatch):
        noauth = (FIXTURES / "hithink_noauth_snapshot.json").read_bytes()
        badauth = (FIXTURES / "hithink_badauth_snapshot.json").read_bytes()
        opener = fake([(200, noauth), (200, badauth)])
        monkeypatch.setattr(v, "load_key", lambda: "")
        assert v.main([]) == 0
        assert len(opener.seen) == 2

    def test_auth_without_key_exits_2_before_any_request(self, fake, monkeypatch, capsys):
        opener = fake([])
        monkeypatch.setattr(v, "load_key", lambda: "")
        assert v.main(["--auth"]) == 2
        assert opener.seen == []
        assert "credentials.env" in capsys.readouterr().out

    def test_auth_never_prints_the_key(self, fake, monkeypatch, capsys):
        """即使上游在 message 里回显了 Key，中止原因和结果表里也只能看到 ***。"""
        noauth = (FIXTURES / "hithink_noauth_snapshot.json").read_bytes()
        badauth = (FIXTURES / "hithink_badauth_snapshot.json").read_bytes()
        echoed = json.dumps({"code": 2003, "message": "Invalid key sk-do-not-print",
                             "data": None, "request_id": "sk-do-not-print"}).encode()
        fake([(200, noauth), (200, badauth), (200, echoed)])
        monkeypatch.setattr(v, "load_key", lambda: "sk-do-not-print")
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        assert v.main(["--auth"]) == 4
        assert "sk-do-not-print" not in out.getvalue()
        assert "***" in out.getvalue()
