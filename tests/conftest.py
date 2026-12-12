"""pytest 全局配置 — 测试防限流防线

2026-08-31：测试中任何真实重量级数据源调用都可能触发数据源限流
（用户红线：测试可以慢但不要触发限流）。本文件全局屏蔽两个
"单次请求量大"的调用源：

- OtcTradeStatusService.get_status_map  真实调用 = 拉全市场 24056 只申购状态
- IndexValuationService.get_valuations  真实调用 = 拉乐咕 4 指数 PE 历史
  （乐咕已实测对短时重复请求限流）
- MarketTemperatureService.get_temperature  真实调用 = 拉乐咕中证800 的 PE + PB 历史
  （同一个 legulegu.com 域名，与上两条共用限流预算）
- UsMarketTimingService.get_panel  真实调用 = 新浪 .INX/.NDX 全历史日线 + CBOE VIX 全历史 CSV
  （3 个大请求；VIX 还是境外源，测试里既慢又不可靠）

需要验证真实网络行为的测试应显式覆盖（monkeypatch 覆盖本 fixture 的补丁）；
要驱动这两个服务自身逻辑（负缓存/合并）的用例请 request `real_valuation_services`。
其余轻量接口（ETF spot/个股快照/fundgz 单只）由各测试自行 mock。

2026-12-12 起另有一道 socket 层兜底（`_block_real_network`）：上面按服务逐个
屏蔽只能覆盖"已知的重请求"，新代码在用例里走到真实数据源时不会有人发现
（实测：每日简报用例经调仓引擎每轮全量真实请求东财约 17 次，周报日历用例
请求新浪交易日历 1 次）。现在任何连向本机以外的 connect 都会抛错，并在该
用例结束时判为失败。确实要联网的用例打 `@pytest.mark.allow_network`。
"""

import socket

import pytest

# 原始 classmethod 描述符：必须在任何补丁之前捕获（模块导入时即取）
from backend.services import index_valuation_service as _ivs
from backend.services import market_temperature_service as _mts
from backend.services import us_market_timing_service as _umts

_IV_GET_VALUATIONS = _ivs.IndexValuationService.__dict__["get_valuations"]
_OTC_GET_STATUS_MAP = _ivs.OtcTradeStatusService.__dict__["get_status_map"]
_MT_GET_TEMPERATURE = _mts.MarketTemperatureService.__dict__["get_temperature"]
_UMT_GET_PANEL = _umts.UsMarketTimingService.__dict__["get_panel"]


@pytest.fixture
def real_valuation_services(monkeypatch):
    """解除上方 autouse 补丁，让用例驱动两个服务的真实实现

    覆盖负缓存/部分合并这类**服务内部逻辑**时必须用：网络层仍由用例自己
    stub（run_with_timeout），所以依然零真实请求。
    """
    monkeypatch.setattr(_ivs.IndexValuationService, "get_valuations", _IV_GET_VALUATIONS)
    monkeypatch.setattr(_ivs.OtcTradeStatusService, "get_status_map", _OTC_GET_STATUS_MAP)
    return _ivs


@pytest.fixture
def real_temperature_service(monkeypatch):
    """驱动 MarketTemperatureService 本体（缓存/冷却/对齐），网络层仍由用例 stub"""
    monkeypatch.setattr(
        _mts.MarketTemperatureService, "get_temperature", _MT_GET_TEMPERATURE
    )
    return _mts


@pytest.fixture
def real_us_timing_service(monkeypatch):
    """驱动 UsMarketTimingService 本体（缓存/冷却/降级），网络层仍由用例 stub

    本服务真正的网络入口是模块级的 `_fetch_all`（同步函数，跑在 run_with_timeout 里），
    用例 monkeypatch 它即可覆盖缓存、失败冷却与 VIX 降级三条路径，仍然零真实请求。
    """
    monkeypatch.setattr(
        _umts.UsMarketTimingService, "get_panel", _UMT_GET_PANEL
    )
    return _umts


@pytest.fixture(autouse=True)
def _block_heavy_network(monkeypatch):
    import backend.services.index_valuation_service as _iv

    # 注意：原方法为 classmethod，经类访问不触发绑定，补丁函数不能再带 self，
    # 否则 OtcTradeStatusService.get_status_map() 调用即抛 TypeError（曾被静默吞掉）
    async def _empty_map(force: bool = False):
        return {}

    async def _empty_vals(force: bool = False):
        return []

    async def _empty_temp(force: bool = False):
        return None

    async def _empty_us_panel(force: bool = False):
        return None

    monkeypatch.setattr(_iv.OtcTradeStatusService, "get_status_map", _empty_map)
    monkeypatch.setattr(_iv.IndexValuationService, "get_valuations", _empty_vals)
    # 市场温度计（中证800 PE+PB 月频）：与指数估值同一个乐咕域名，同样必须屏蔽
    import backend.services.market_temperature_service as _mts
    monkeypatch.setattr(_mts.MarketTemperatureService, "get_temperature", _empty_temp)
    # 美股择时面板（新浪 .INX/.NDX 全历史日线 + CBOE VIX 全历史 CSV）：单次 3 个大请求，
    # 与温度计同级屏蔽；需要驱动本体时用 real_us_timing_service + stub _fetch_all
    import backend.services.us_market_timing_service as _umt
    monkeypatch.setattr(_umt.UsMarketTimingService, "get_panel", _empty_us_panel)
    # 雪球基本信息交叉源（每次标签刷新逐基金请求）
    import backend.services.fund_tag_service as _ft
    monkeypatch.setattr(_ft, "fetch_xq_basic", lambda code: None)


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "allow_network: 该用例允许真实联网（docstring 里写明为什么必须联网）")


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}
_ORIGINAL_CONNECT = socket.socket.connect
_ORIGINAL_CONNECT_EX = socket.socket.connect_ex


class NetworkBlockedInTests(RuntimeError):
    """测试进程不允许连外网（被测代码拿到的是一个普通异常，走各自的降级分支）"""


@pytest.fixture(autouse=True)
def _block_real_network(request, monkeypatch):
    """socket 层禁网兜底：连向本机以外一律抛错，用例结束时报出是谁、连了哪里"""
    if request.node.get_closest_marker("allow_network") is not None:
        yield
        return
    attempts = []

    def _remote(address):
        # 只拦 (host, port) 形式的地址；AF_UNIX 等本机地址放行
        return isinstance(address, tuple) and address[0] not in _LOCAL_HOSTS

    def _connect(self, address, *a, **k):
        if _remote(address):
            attempts.append(address[:2])
            raise NetworkBlockedInTests(f"测试不得联网: {address[:2]}")
        return _ORIGINAL_CONNECT(self, address, *a, **k)

    def _connect_ex(self, address, *a, **k):
        if _remote(address):
            attempts.append(address[:2])
            raise NetworkBlockedInTests(f"测试不得联网: {address[:2]}")
        return _ORIGINAL_CONNECT_EX(self, address, *a, **k)

    monkeypatch.setattr(socket.socket, "connect", _connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _connect_ex)
    yield
    assert not attempts, (
        "本用例尝试连接真实数据源（测试不得触发限流）：%s —— 请给对应的采集器 / 服务打桩；"
        "确实需要联网时加 @pytest.mark.allow_network 并写明理由" % sorted(set(attempts)))


@pytest.fixture(autouse=True)
def _isolate_error_log_store(tmp_path, monkeypatch):
    """error_logs 测试隔离：埋点写临时库，不污染生产错误日志表

    2026-09-21 排查：导出日志 538 条中约 95% 为测试污染——
    test_logging_and_retry 的 _call(lambda) 与 test_realtime 的
    _mark_source_fail("eastmoney", "test") 直写真实 fund_quant.db，
    刷爆铃铛计数并淹没真实限流告警。
    """
    from backend.services import error_log_service as _els

    monkeypatch.setattr(_els, "DB_PATH", tmp_path / "error_logs_test.db")
    with _els.ErrorLogStore._lock:
        stale = _els.ErrorLogStore._instance
        _els.ErrorLogStore._instance = None
    if stale is not None:
        try:
            stale._conn.close()
        except Exception:
            pass
    yield
    with _els.ErrorLogStore._lock:
        inst = _els.ErrorLogStore._instance
        _els.ErrorLogStore._instance = None
    if inst is not None:
        try:
            inst._conn.close()
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _isolate_advice_store(tmp_path, monkeypatch):
    """advice_log 测试隔离：工单落库写临时库，不污染真实命中率样本

    2026-10-02 排查：调仓 Agent 任务测试带 record_advice=True，把 004011/011452
    等**测试基金**代码写进了开发库的 advice_log —— Q7 命中率与阈值校准的样本
    必须是真实工单，掺入测试行会让校准结果失真。与 _isolate_error_log_store
    同理：改 settings 里的库路径，再重建单例。
    """
    from backend.config import settings as _s
    from backend.services.advice_learning_service import AdviceLearningStore

    monkeypatch.setattr(_s, "DATABASE_DIR", str(tmp_path))
    monkeypatch.setattr(_s, "DATABASE_NAME", "advice_test.db")
    with AdviceLearningStore._lock:
        stale = AdviceLearningStore._instance
        AdviceLearningStore._instance = None
    if stale is not None:
        try:
            stale._conn.close()
        except Exception:
            pass
    yield
    with AdviceLearningStore._lock:
        inst = AdviceLearningStore._instance
        AdviceLearningStore._instance = None
    if inst is not None:
        try:
            inst._conn.close()
        except Exception:
            pass


@pytest.fixture
async def db_session():
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from backend.database import Base
    import backend.models  # noqa: F401

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()
