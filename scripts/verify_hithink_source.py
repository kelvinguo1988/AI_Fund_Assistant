#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同花顺金融数据（fuyao.aicubes.cn）接入前验证 —— docs/HITHINK_BORROW_PLAN.md 的第 0 步。

只回答"通不通、契约对不对、数字准不准"，不接业务、不写数据库。纪律：全程串行，请求之间
至少间隔 MIN_GAP 秒；任何业务错误码都不重试；一旦出现 4001（限流）立刻停，当天不要再跑。

用法（仓库根目录）：
    python3 scripts/verify_hithink_source.py                  # 不需要 Key 的检查（2 个请求）
    python3 scripts/verify_hithink_source.py --auth           # 需要 Key 的对照检查（共 8 个请求）
    python3 scripts/verify_hithink_source.py --auth --save-fixtures tests/fixtures/hithink

Key 的来源（二选一；脚本不打印、不落盘）：
    环境变量 HITHINK_FINANCE_API_KEY
    文件 ~/.config/hithink-finance/credentials.env 里的一行 HITHINK_FINANCE_API_KEY=...

退出码：0 全部通过（允许有跳过）；1 有不符项或网络错误；2 缺 Key；3 触发限流；4 Key 被拒。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import error, parse, request

BASE = "https://fuyao.aicubes.cn"
TENCENT_URL = "https://qt.gtimg.cn/q={codes}"
MIN_GAP = 1.0                      # 秒。官方限额未公开，取明显低于其 SDK 默认节奏的速度
BJ = timezone(timedelta(hours=8))
WATCH = ("510300", "159915")       # 沪市、深市各一只，覆盖两种交易所后缀
OTC_SAMPLE = "110022"              # 场外基金样本：只用来确认 thscode 的后缀写法
CREDENTIAL_FILE = Path.home() / ".config" / "hithink-finance" / "credentials.env"
LABEL = {True: "通过", False: "不符", None: "跳过", "info": "记录"}


class Stop(Exception):
    """需要立刻停下来的情况：限流、Key 被拒、网络不通。"""

    def __init__(self, exit_code: int, reason: str) -> None:
        super().__init__(reason)
        self.exit_code = exit_code


class NoRedirect(request.HTTPRedirectHandler):
    """带 Key 的请求不允许被重定向到别的主机。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def envelope_code(body) -> "int | None":
    """信封里的 code。2026-12-19 实测是数字；按 int 归一只是防御（网关换版本可能变成字符串）。"""
    try:
        return int(fld(body, "code"))
    except (TypeError, ValueError):
        return None


def fld(body, name, default=None):
    return body.get(name, default) if isinstance(body, dict) else default


def data_items(body) -> list:
    return fld(fld(body, "data"), "item") or []


def to_thscode(code: str) -> str:
    """ETF：5 开头沪市、1 开头深市（与项目里 to_tencent_etf_code 的实测结论一致）。"""
    return code + (".SH" if code[0] == "5" else ".SZ")


def to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def load_key() -> str:
    key = os.environ.get("HITHINK_FINANCE_API_KEY", "").strip()
    if not key and CREDENTIAL_FILE.is_file():
        for line in CREDENTIAL_FILE.read_text(encoding="utf-8").splitlines():
            name, _, value = line.strip().partition("=")
            if name.strip() == "HITHINK_FINANCE_API_KEY":
                key = value.strip().strip("\"'")
    return key


def ms_to_bj(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, BJ).strftime("%Y-%m-%d %H:%M:%S")


def market_phase(now: datetime) -> str:
    """盘中返回 open，否则 closed。只看星期和钟点，不扣法定节假日（节假日只会让容差偏松）。"""
    minutes = now.hour * 60 + now.minute
    if now.weekday() >= 5:
        return "closed"
    return "open" if 570 <= minutes < 690 or 780 <= minutes < 900 else "closed"


def tencent_quotes(codes) -> dict:
    """腾讯行情，独立解析（不复用项目代码，避免同错同对）。返回 {code: {price, amount(元), time}}。"""
    query = ",".join(("sh" if c[0] == "5" else "sz") + c for c in codes)
    with request.urlopen(TENCENT_URL.format(codes=query), timeout=10) as resp:
        text = resp.read().decode("gbk", errors="replace")
    return parse_tencent(text)


def parse_tencent(text: str) -> dict:
    out = {}
    for line in (text or "").split(";"):
        if "=" not in line:
            continue
        fields = line.split("=", 1)[1].strip().strip('"').split("~")
        if len(fields) <= 49 or not fields[2].isdigit():
            continue
        wan = to_float(fields[37])      # [3] 最新价  [30] 行情时间  [37] 成交额(万元)
        out[fields[2]] = {
            "price": to_float(fields[3]),
            "amount": None if wan is None else wan * 1e4,
            "time": fields[30],
        }
    return out


class Runner:
    def __init__(self, key: str, save_dir: "Path | None") -> None:
        self.key = key
        self.save_dir = save_dir
        self.strict_auth = False     # 鉴权检查阶段置 True：2001/2003 直接停
        self.stopped = None          # 中止后上锁：同一个进程里不再发任何请求
        self.last = 0.0
        self.count = 0
        self.results = []            # [(名称, 状态, 说明)]

    def record(self, name: str, ok, detail: str = "") -> None:
        self.results.append((name, LABEL[ok], self._mask(detail)))

    def _mask(self, text) -> str:
        """要打印或写进说明的文本先过这里：万一上游在 message / request_id 里回显了 Key。"""
        text = str(text)
        return text.replace(self.key, "***") if self.key else text

    def _stop(self, exit_code: int, reason: str) -> Stop:
        self.stopped = (exit_code, reason)
        return Stop(exit_code, reason)

    def call(self, label: str, path: str, params: dict, with_key: bool = True):
        """发一个请求，返回 (HTTP 状态, 解析后的信封)。不重试。"""
        if self.stopped:
            raise Stop(self.stopped[0], "此前已中止，不再发请求：" + self.stopped[1])
        wait = self.last + MIN_GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        url = f"{BASE}{path}?{parse.urlencode(params)}"
        headers = {"Accept": "application/json", "User-Agent": "aifa-verify/1.0"}
        if with_key:
            headers["X-api-key"] = self.key
        started = time.monotonic()
        try:
            with request.build_opener(NoRedirect).open(
                request.Request(url, headers=headers), timeout=15
            ) as resp:
                status, raw = resp.status, resp.read()
        except error.HTTPError as e:
            status, raw = e.code, e.read()
        except Exception as e:
            raise self._stop(1, f"{label}：网络错误 {type(e).__name__}: {e}") from e
        self.last = time.monotonic()
        self.count += 1
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            body = None
        code = envelope_code(body)
        rid = self._mask(fld(body, "request_id"))
        print(f"  [{self.count}] {label}: HTTP {status} code={code!r} "
              f"request_id={rid} {(time.monotonic() - started) * 1000:.0f}ms")
        self._save(label, raw)
        message = self._mask(fld(body, "message"))
        if status == 429 or code == 4001:
            raise self._stop(3, f"{label}：触发限流（4001 {message}）。已停止，今天请不要再跑本脚本。")
        if self.strict_auth and code in (2001, 2003):
            raise self._stop(4, f"{label}：Key 被拒（{code} {message}）。请核对 Key 是否有效。")
        return status, body

    def _save(self, label: str, raw: bytes) -> None:
        if not self.save_dir:
            return
        if self.key and self.key.encode() in raw:    # 响应里万一回显了 Key，就不落盘
            return
        self.save_dir.mkdir(parents=True, exist_ok=True)
        (self.save_dir / f"{self.count:02d}_{label}.json").write_bytes(raw)


def check_no_auth(r: Runner) -> None:
    print("\n[1] 不带 Key 的响应契约")
    real_key = r.key
    status, body = r.call("noauth_snapshot", "/api/fund/market/snapshot",
                          {"thscode": "510300.SH"}, with_key=False)
    code = envelope_code(body)
    full = isinstance(body, dict) and {"code", "message", "request_id", "data"} <= set(body)
    r.record("HTTP 200、信封四字段齐全、data 为 null",
             status == 200 and full and body.get("data") is None,
             f"HTTP {status}，字段 {sorted(body) if isinstance(body, dict) else type(body).__name__}")
    r.record("code 属于未认证类（2001/2003）", code in (2001, 2003),
             f"code={code!r}（类型 {type(fld(body, 'code')).__name__}）message={fld(body, 'message')!r}")
    r.record("HTTP 200 不能当成功判据", code not in (0, None),
             f"HTTP {status} 而 code={code!r} → 客户端必须检查响应体")

    r.key = "invalid-key-for-contract-check"
    status, body = r.call("badauth_snapshot", "/api/fund/market/snapshot",
                          {"thscode": "510300.SH"}, with_key=True)
    code = envelope_code(body)
    r.record("无效 Key：2001/2003、带 request_id、不回显 Key",
             code in (2001, 2003) and bool(fld(body, "request_id"))
             and r.key not in json.dumps(body, ensure_ascii=False),
             f"code={code!r} message={fld(body, 'message')!r}")
    r.key = real_key


def check_auth(r: Runner) -> None:
    r.strict_auth = True
    codes = [to_thscode(c) for c in WATCH]
    now = datetime.now(BJ)
    today = now.date()

    print("\n[1] 代码后缀规则（决定客户端的 to_thscode 怎么写）")
    _, body = r.call("tickers_search", "/api/meta/tickers/search",
                     {"q": WATCH[0], "asset_type": "fund-etf", "limit": 1})
    found = [fld(it, "thscode") for it in data_items(body)]
    r.record(f"{WATCH[0]} 的 thscode 是 {codes[0]}",
             envelope_code(body) == 0 and codes[0] in found, f"返回 {found}")
    _, body = r.call("otc_search", "/api/meta/tickers/search",
                     {"q": OTC_SAMPLE, "asset_type": "fund-otc", "limit": 1})
    found = [fld(it, "thscode") for it in data_items(body)]
    r.record(f"场外基金 {OTC_SAMPLE} 的 thscode（只记录，供基金池数据阶段用）",
             "info", f"返回 {found}，code={envelope_code(body)!r}")

    print("\n[2] ETF 快照 vs 腾讯同一时刻")
    _, body = r.call("snapshot", "/api/fund/market/snapshot", {"thscode": ",".join(codes)})
    data = fld(body, "data")
    rows = {fld(it, "ticker"): it for it in fld(data, "item") or []}
    ts = fld(data, "timestamp")
    r.record("code=0，两只都有记录",
             envelope_code(body) == 0 and all(c in rows for c in WATCH), f"返回 {sorted(rows)}")
    r.record("每条都有 turnover / last_price",
             all(fld(rows.get(c), "turnover") is not None
                 and fld(rows.get(c), "last_price") is not None for c in WATCH),
             f"字段 {sorted(next(iter(rows.values()))) if rows else []}")
    age = None if not isinstance(ts, (int, float)) else time.time() - ts / 1000
    r.record("data.timestamp 是毫秒时间戳且不早于 10 分钟",
             age is not None and -60 <= age <= 600,
             f"timestamp={ts} → {ms_to_bj(ts) if age is not None else None}，距今 {age}")
    try:
        tx = tencent_quotes(WATCH)
    except Exception as e:  # 腾讯只是对照，取不到不影响主结论
        tx = {}
        print(f"  腾讯行情取不到（{type(e).__name__}），对照跳过")
    phase = market_phase(now)
    tol = 0.03 if phase == "open" else 0.005
    for c in WATCH:
        h, t = rows.get(c) or {}, tx.get(c) or {}
        if not (fld(h, "turnover") and t.get("amount")):
            r.record(f"{c} 成交额 vs 腾讯", None, "一侧缺成交额，跳过")
            continue
        diff = abs(h["turnover"] / t["amount"] - 1)
        r.record(f"{c} 成交额 vs 腾讯（{'盘中' if phase == 'open' else '闭市'}，容差 {tol:.1%}）",
                 diff <= tol,
                 f"同花顺 {h['turnover'] / 1e8:.2f} 亿（{ms_to_bj(ts) if age is not None else ts}）"
                 f" / 腾讯 {t['amount'] / 1e8:.2f} 亿（{t['time']}），偏差 {diff:.2%}")
        if fld(h, "last_price") and t.get("price"):
            r.record(f"{c} 最新价 vs 腾讯（±0.001）", abs(h["last_price"] - t["price"]) <= 0.0011,
                     f"同花顺 {h['last_price']} / 腾讯 {t['price']}")

    print("\n[3] ETF 日线批量（量能基准要用）")
    _, body = r.call("kline_batch", "/api/fund/market/historical-batch",
                     {"thscodes": ",".join(codes), "interval": "1d",
                      "start": int((now - timedelta(days=40)).timestamp() * 1000),
                      "end": int(now.timestamp() * 1000)})
    groups = {str(fld(g, "thscode", "")).partition(".")[0]: fld(g, "item") or []
              for g in data_items(body)}
    for c in WATCH:
        bars = groups.get(c) or []
        dated = [(datetime.fromtimestamp(b["date_ms"] / 1000, BJ).date(), b)
                 for b in bars if isinstance(fld(b, "date_ms"), (int, float))]
        dates = [d for d, _ in dated]
        r.record(f"{c} 近 40 天有日线、日期升序无重复",
                 bool(dates) and all(a < b for a, b in zip(dates, dates[1:])),
                 f"{len(bars)} 根，{dates[0] if dates else None} ~ {dates[-1] if dates else None}")
        done = [(d, b) for d, b in dated if d < today]
        last = done[-1] if done else None
        r.record(f"{c} 最新一根完整日线不早于 10 天前",
                 last is not None and (today - last[0]).days <= 10,
                 f"{last[0] if last else None} 成交额 "
                 f"{fld(last[1], 'turnover') / 1e8:.2f} 亿" if last else "没有完整日线")
        amounts = [fld(b, "turnover") for _, b in done]
        r.record(f"{c} 成交额单位是元（全天 0.5 亿 ~ 2000 亿）",
                 bool(amounts) and all(isinstance(a, (int, float)) and 5e7 <= a <= 2e11
                                       for a in amounts),
                 f"最近 3 根：{[round(a / 1e8, 2) for a in amounts[-3:] if isinstance(a, (int, float))]} 亿")
        r.record(f"{c} 日线是否含当日未走完的一根", "info",
                 "包含 → 量能基准必须剔除当日" if today in dates else "不包含")

    print("\n[4] 交易日历")
    _, body = r.call("trading_days", "/api/a-share/calendar/trading-days", {})
    days = [str(fld(it, "date")) for it in data_items(body)]
    r.record("code=0 且有数据", envelope_code(body) == 0 and bool(days), f"{len(days)} 个交易日")
    r.record("升序、无重复", bool(days) and all(a < b for a, b in zip(days, days[1:])),
             f"{days[0] if days else None} ~ {days[-1] if days else None}")
    r.record("全部是工作日",
             all(datetime.strptime(d, "%Y%m%d").weekday() < 5
                 for d in days if re.fullmatch(r"\d{8}", d)), "")
    r.record("不晚于今天", all(d <= now.strftime("%Y%m%d") for d in days),
             f"最后一个是 {days[-1] if days else None}")

    print("\n[5] 错误码契约：不存在的标的")
    _, body = r.call("unknown_target", "/api/fund/market/snapshot", {"thscode": "000000.SH"})
    code = envelope_code(body)
    r.record("返回 3001（文档口径）", code == 3001, f"code={code!r} message={fld(body, 'message')!r}")


def report(r: Runner) -> None:
    print("\n结果")
    for name, state, detail in r.results:
        print(f"  [{state}] {name}" + (f" —— {detail}" if detail else ""))
    bad = [name for name, state, _ in r.results if state == "不符"]
    print(f"\n共 {len(r.results)} 项：不符 {len(bad)} 项；实际发出 {r.count} 个请求")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="同花顺金融数据接入前验证（见 docs/HITHINK_BORROW_PLAN.md 第 0 步）")
    parser.add_argument("--auth", action="store_true", help="运行需要 Key 的对照检查")
    parser.add_argument("--save-fixtures", type=Path, default=None,
                        help="把响应体存成离线测试夹具（不含 Key）")
    args = parser.parse_args(argv)
    key = load_key()
    if args.auth and not key:
        print("没有找到 Key。二选一：\n"
              f"  1) 写入 {CREDENTIAL_FILE}（一行 HITHINK_FINANCE_API_KEY=...，chmod 600）\n"
              "  2) 运行时带环境变量 HITHINK_FINANCE_API_KEY\n"
              "不要把 Key 写进 .env、仓库或聊天记录。")
        return 2
    runner = Runner(key, args.save_fixtures)
    total = 8 if args.auth else 2
    print(f"目标 {BASE}；请求串行，间隔 ≥ {MIN_GAP:.0f}s；不重试；计划发 {total} 个请求")
    try:
        check_no_auth(runner)
        if args.auth:
            check_auth(runner)
    except Stop as e:
        print(f"\n已中止：{e}")
        report(runner)
        return e.exit_code
    report(runner)
    return 1 if any(state == "不符" for _, state, _ in runner.results) else 0


if __name__ == "__main__":
    sys.exit(main())
