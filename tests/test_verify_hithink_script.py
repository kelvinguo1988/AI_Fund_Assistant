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
import time
from datetime import datetime, timedelta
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


# ── 带 Key 的检查（龙虎榜 / 全市场趋势研究要用的接口）──────────────────────────
# 响应形状取自对方接口文档的示例；预签名地址用明显是假的主机名。

DUMP = "https://bucket.example.invalid/{name}/2026-12-19T03-15-00Z.parquet?X-Amz-Credential=SECRET&Signature=SIG"


def _today_bj():
    return datetime.now(v.BJ).date()


def _ms(day, hour=0):
    return int(datetime(day.year, day.month, day.day, hour, tzinfo=v.BJ).timestamp() * 1000)


def _last_weekdays(n):
    out, day = [], _today_bj()
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day -= timedelta(days=1)
    return list(reversed(out))


def _signed(name):
    return json.dumps({"code": 0, "message": "success", "request_id": "r", "data": {
        "presigned_url": DUMP.format(name=name),
        "presigned_url_expires_at": "2026-12-19T10:00:00Z"}}).encode()


def _auth_responses(dump_denied=None):
    """按脚本发请求的顺序排列。dump_denied 取 '10d' 或 'full' 时，对应那个导出没有权限。"""
    now_ms = int(time.time() * 1000)
    ok = lambda data: json.dumps({"code": 0, "message": "success", "request_id": "r", "data": data}).encode()
    days = _last_weekdays(3)
    denied = _envelope(2004, "no permission")
    return [
        (200, (FIXTURES / "hithink_noauth_snapshot.json").read_bytes()),
        (200, (FIXTURES / "hithink_badauth_snapshot.json").read_bytes()),
        (200, ok({"item": [{"thscode": "510300.SH", "ticker": "510300", "asset_type": "fund-etf"}]})),
        (200, ok({"item": [{"thscode": "110022.OF", "ticker": "110022", "asset_type": "fund-otc"}]})),
        (200, ok({"timestamp": now_ms, "item": [
            {"thscode": "510300.SH", "ticker": "510300", "last_price": 4.753, "turnover": 1.0e10},
            {"thscode": "159915.SZ", "ticker": "159915", "last_price": 2.1, "turnover": 5.0e10}]})),
        (200, ok({"interval": "1d", "item": [
            {"thscode": "510300.SH", "item": [{"date_ms": _ms(d), "turnover": 3.6e9} for d in days]
             + [{"date_ms": _ms(_today_bj()), "turnover": 2.7e9}]},
            {"thscode": "159915.SZ", "item": [{"date_ms": _ms(d), "turnover": 7.0e9} for d in days]}]})),
        (200, ok({"item": [{"date_ms": _ms(d), "date": d.strftime("%Y%m%d")} for d in days]})),
        (200, _envelope(3001, "not found")),
        (200, ok({"trade_date": str(_today_bj()), "stock_count": 1,
                  "stock_items": [{"thscode": "000001.SZ", "org_net_value": 1.2e8}]})),
        (200, ok({"trade_date": str(_today_bj()), "hot_money_items": [
            {"name": "甲", "buying": 2.5e8, "rows": [{"thscode": "000001.SZ"}]}]})),
        (200, ok({"total": 5400, "timestamp": now_ms, "item": [{"thscode": "600000.SH"}] * 100})),
        (200, denied if dump_denied == "10d" else _signed("k10")),
        (200, denied if dump_denied == "full" else _signed("kfull")),
        (200, _signed("adj")),
        (200, ok({"item": [{"thscode": "600000.SH", "exchange": "SH"}] * 1500})),
        (200, ok({"item": [{"thscode": "000300.SH", "ticker": "000300", "name": "沪深300"}]})),
        (200, ok({"item": [{"thscode": "000300.SH", "item": [
            {"date_ms": _ms(d), "close_price": 4000.0} for d in days]}]})),
    ]


def _run_auth(fake, monkeypatch, argv, responses):
    opener = fake(responses)
    monkeypatch.setattr(v, "load_key", lambda: "sk-test-key")
    monkeypatch.setattr(v, "tencent_quotes", lambda codes: {
        "510300": {"price": 4.753, "amount": 1.0e10, "time": "20261218150003"},
        "159915": {"price": 2.1, "amount": 5.0e10, "time": "20261218150003"}})
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    code = v.main(argv)
    return code, opener, out.getvalue()


class _Remote(io.BytesIO):
    """假的远端文件：带响应头，可以当上下文管理器用。"""

    def __init__(self, payload, headers=None):
        super().__init__(payload)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def remote(monkeypatch, tmp_path):
    """假的文件服务器：带 Range 的请求只回 4 个字节和 Content-Range，否则回整个「文件」。
    返回一个列表，记录每次被请求的 (Range 头, 地址)。"""
    seen = []
    payload = b"PAR1" + b"\0" * (2 * 1048576)

    def fake_urlopen(req, timeout=0):
        rng = req.headers.get("Range") if hasattr(req, "headers") else None
        seen.append((rng, req.full_url if hasattr(req, "full_url") else req))
        if rng:
            return _Remote(b"PAR1", {"Content-Range": "bytes 0-3/2500000"})
        return _Remote(payload)

    monkeypatch.setattr(v.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(v, "describe_parquet", lambda path: "描述")
    monkeypatch.setattr(v.tempfile, "gettempdir", lambda: str(tmp_path))
    return seen


class TestAuthFlow:
    def test_full_run_passes_with_seventeen_requests(self, fake, monkeypatch, remote):
        code, opener, out = _run_auth(fake, monkeypatch, ["--auth"], _auth_responses())
        assert code == 0, out
        assert len(opener.seen) == 17
        paths = [url.split("?")[0] for url, _ in opener.seen]
        base = "https://fuyao.aicubes.cn/api/"
        for path in ("a-share/special-data/dragon-tiger-list", "a-share/prices/snapshot",
                     "dump/market-dumps/daily-k-10d/download-url",
                     "dump/market-dumps/daily-k/download-url",
                     "dump/market-dumps/adjustment-factors/download-url",
                     "meta/tickers/list", "a-share-index/prices/historical-batch"):
            assert base + path in paths, path
        assert "SECRET" not in out
        assert "[不符]" not in out                    # 汇总行里本来就有「不符 0 项」，只看逐项标记
        assert "Parquet 文件头正确，约 2.4 MB" in out
        assert "1500 只，交易所分布 {'SH': 1500}" in out
        assert "000300.SH 近 30 天 3 根" in out
        assert "文件发布标记 2026-12-19T03-15-00Z" in out

    def test_presigned_url_is_never_saved_or_printed(self, fake, monkeypatch, remote, tmp_path):
        fx = tmp_path / "fx"
        code, opener, out = _run_auth(fake, monkeypatch, ["--auth", "--save-fixtures", str(fx)],
                                      _auth_responses())
        assert code == 0
        saved = sorted(p.name for p in fx.iterdir())
        assert len(saved) == 14 and not any("dump" in n for n in saved)   # 三个导出签名都不落盘
        assert all("SECRET" not in p.read_text() for p in fx.iterdir())
        assert "SECRET" not in out and "X-Amz" not in out

    @pytest.mark.parametrize("which, title", [("10d", "近 10 个交易日"), ("full", "全量")])
    def test_dump_permission_denied_is_a_mismatch_not_a_crash(self, fake, monkeypatch, remote,
                                                              which, title):
        code, opener, out = _run_auth(fake, monkeypatch, ["--auth"], _auth_responses(dump_denied=which))
        assert code == 1
        assert title in out and "2004" in out
        assert len(opener.seen) == 17          # 2004 不中止，后面的检查照常完成

    def test_snapshot_page_cap_is_recorded_as_information(self, fake, monkeypatch, remote):
        code, _, out = _run_auth(fake, monkeypatch, ["--auth"], _auth_responses())
        assert code == 0
        assert "实得 100 行，代码表共 5400 只 → 每天约 54 个请求" in out

    def test_hot_money_board_empty_is_reported(self, fake, monkeypatch, remote):
        resp = _auth_responses()
        resp[9] = (200, json.dumps({"code": 0, "message": "success", "request_id": "r",
                                    "data": {"trade_date": "2026-12-18", "hot_money_items": []}}).encode())
        code, _, out = _run_auth(fake, monkeypatch, ["--auth"], resp)
        assert code == 1 and "游资榜 code=0 且有数据" in out

    def test_a_share_list_too_small_is_reported(self, fake, monkeypatch, remote):
        resp = _auth_responses()
        resp[14] = (200, json.dumps({"code": 0, "message": "success", "request_id": "r",
                                     "data": {"item": [{"thscode": "600000.SH"}] * 40}}).encode())
        code, _, out = _run_auth(fake, monkeypatch, ["--auth"], resp)
        assert code == 1 and "A 股代码表可用" in out and "40 只" in out

    def test_index_history_skipped_when_index_code_not_found(self, fake, monkeypatch, remote):
        resp = _auth_responses()
        resp[15] = (200, json.dumps({"code": 0, "message": "success", "request_id": "r", "data": {"item": []}}).encode())
        resp.pop(16)
        code, opener, out = _run_auth(fake, monkeypatch, ["--auth"], resp)
        assert code == 0
        assert len(opener.seen) == 16 and "[跳过] 指数日线批量可用" in out

    def test_dump_probe_downloads_only_the_small_file_without_api_key(self, fake, monkeypatch,
                                                                      remote, tmp_path):
        code, opener, out = _run_auth(fake, monkeypatch, ["--auth", "--dump-probe"], _auth_responses())
        assert code == 0, out
        peeks = [u for rng, u in remote if rng == "bytes=0-3"]
        downloads = [u for rng, u in remote if not rng]
        assert len(peeks) == 3 and len(downloads) == 1
        assert "/k10/" in downloads[0]                        # 只下载近 10 个交易日的小文件
        assert all(u.startswith("https://bucket.example.invalid/") for _, u in remote)
        assert [key for _, key in opener.seen] == (
            [None, "invalid-key-for-contract-check"] + ["sk-test-key"] * 15)   # Key 只发往官方域名
        assert "SECRET" not in out and "2.0 MB" in out
        assert list(tmp_path.iterdir()) == []                # 临时文件已删

    def test_dump_probe_requires_auth(self, fake, monkeypatch, capsys):
        monkeypatch.setattr(v, "load_key", lambda: "sk-test-key")
        with pytest.raises(SystemExit) as e:
            v.main(["--dump-probe"])
        assert e.value.code == 2

    def test_describe_parquet_without_libraries_says_so(self, monkeypatch, tmp_path):
        monkeypatch.setitem(sys.modules, "duckdb", None)
        monkeypatch.setitem(sys.modules, "pyarrow", None)
        f = tmp_path / "x.parquet"
        f.write_bytes(b"PAR1")
        assert "没有 duckdb / pyarrow" in v.describe_parquet(f)


class TestPeekParquet:
    """看文件体积：只读开头 4 个字节，不下载整个文件。"""

    def test_reads_four_bytes_and_total_size(self, monkeypatch):
        asked = []

        def fake(req, timeout=0):
            asked.append(req.headers.get("Range"))
            return _Remote(b"PAR1", {"Content-Range": "bytes 0-3/945000000"})

        monkeypatch.setattr(v.request, "urlopen", fake)
        assert v.peek_parquet("https://x.invalid/a?Signature=S") == (True, 945000000)
        assert asked == ["bytes=0-3"]

    def test_server_without_range_support_falls_back_to_content_length(self, monkeypatch):
        monkeypatch.setattr(v.request, "urlopen",
                            lambda req, timeout=0: _Remote(b"PAR1", {"Content-Length": "1200"}))
        assert v.peek_parquet("https://x.invalid/a") == (True, 1200)

    def test_wrong_magic_is_flagged(self, monkeypatch):
        monkeypatch.setattr(v.request, "urlopen",
                            lambda req, timeout=0: _Remote(b"<htm", {"Content-Range": "bytes 0-3/500"}))
        assert v.peek_parquet("https://x.invalid/a") == (False, 500)

    def test_error_does_not_leak_url(self, monkeypatch):
        def boom(req, timeout=0):
            raise OSError("failed to connect to " + req.full_url)

        monkeypatch.setattr(v.request, "urlopen", boom)
        magic, info = v.peek_parquet("https://x.invalid/a?Signature=SECRET")
        assert magic is None and info == "OSError"
        assert "SECRET" not in v.describe_size(magic, info)

    @pytest.mark.parametrize("magic, info, expected", [
        (True, 945000000, "Parquet 文件头正确，约 901.2 MB"),
        (False, 500, "文件头不是 Parquet，需要核对，约 0.0 MB"),
        (True, 0, "Parquet 文件头正确，体积未知"),
    ])
    def test_describe_size(self, magic, info, expected):
        assert v.describe_size(magic, info) == expected


    def test_release_tag_is_extracted_without_the_rest_of_the_url(self):
        url = "https://bucket.example.invalid/daily-k-10d/2026-12-19T03-15-00Z.parquet?X-Amz-Credential=SECRET"
        assert v.release_tag(url) == "2026-12-19T03-15-00Z"
        assert v.release_tag("https://bucket.example.invalid/x.parquet?Signature=SECRET") is None
        assert v.release_tag(None) is None
