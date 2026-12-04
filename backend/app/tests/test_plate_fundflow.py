import httpx
import pytest

from app.core.config import settings
from app.schemas.market import PlateFundflowItem
from app.services import market_cache
from app.services.market_data_sources import base, tencent
from app.services.market_data_sources.base import MarketDataSourceBase, MarketUpstreamUnavailable
from app.services.market_data_sources.factory import MarketDataSourceConfigurationError, MarketDataSourceFactory
from app.services.market_domain_service import MarketDomainService

BOARD = "pt02B20001"
TIER_KEYS = [f"{tier}NetInflow{suffix}" for tier in ("superLarge", "large", "mid", "small") for suffix in ("", "Ratio")]


def tencent_upstream(history: list, recent: list, today: dict, bars: list, seen: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if seen is not None:
            seen.append((request.url.path.rsplit("/", 1)[-1], params.get("type") or params.get("param")))
        if request.url.path.endswith("/fundflow/hsfundtab"):
            types = params["type"].split(",")
            return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {
                "historyFundFlow": {"oneDayKlineList": history} if "historyFundFlow" in types else None,
                "fiveDayFundFlow": {"DayMainNetInList": recent} if "fiveDayFundFlow" in types else None,
                "todayFundFlow": today if "todayFundFlow" in types else None,
            }})
        if request.url.path.endswith("/newfqkline/get"):
            return httpx.Response(200, json={"code": 0, "data": {BOARD: {"day": bars}}})
        return httpx.Response(404)
    return handler


def bar(day: str, amount_wan: str) -> list:
    # 腾讯板块日线：日期、开、收、高、低、成交量、{}、换手率、成交额（万元）……
    return [day, "1", "1", "1", "1", "100", {}, "1.0", amount_wan, "0.00", "0.00"]


HISTORY = [
    {"date": "2026-12-01", "mainNetIn": "-271460543"},
    {"date": "2026-12-02", "mainNetIn": "957399203"},
    {"date": "2026-12-03", "mainNetIn": "-261970811"},
]
RECENT = [{"date": "2026-12-03", "mainNetIn": "-261970811"}, {"date": "2026-12-04", "mainNetIn": "768785144"}]
TODAY = {"mainNetIn": "768785144", "mainIn": "10508766394", "mainOut": "9739981250",
         "retailIn": "14226263176", "retailOut": "14995048320"}
BARS = [bar("2026-12-01", "2000000"), bar("2026-12-02", "2309019"), bar("2026-12-03", "0")]  # 12-03 无成交额：不输出


async def test_tencent_plate_fundflow_splits_history_and_today_with_turnover_denominator(monkeypatch):
    seen = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(tencent_upstream(HISTORY, RECENT, TODAY, BARS, seen))) as client:
        monkeypatch.setattr(base, "_client", client)
        source = tencent.TencentMarketDataSource()
        history = await source.fetch_plate_fundflow_history(BOARD, 3)
        today = await source.fetch_plate_fundflow_today(BOARD)
        merged = await source.fetch_plate_fundflow(BOARD, 3)

    assert [point["date"] for point in history] == ["20261201", "20261202"]
    assert history[1]["mainNetInflow"] == pytest.approx(9.57399203)  # 元 → 亿
    assert history[1]["mainNetInflowRatio"] == pytest.approx(957399203 / (2309019 * 1e4) * 100)  # ÷ 日线成交额
    # 当日：日期取近 5 日最后一日；成交额 = 主力流入 + 散户流入
    assert today["date"] == "20261204"
    assert today["mainNetInflowRatio"] == pytest.approx(768785144 / (10508766394 + 14226263176) * 100)
    assert all(today[key] is None for key in TIER_KEYS)
    assert PlateFundflowItem.model_validate(today).superLargeNetInflow is None
    assert [point["date"] for point in merged] == ["20261201", "20261202", "20261204"]
    # 当日请求必须三类同带：实测缺 historyFundFlow 时腾讯近 5 日窗口止于前一交易日
    assert ("hsfundtab", "historyFundFlow") in seen
    assert ("hsfundtab", "historyFundFlow,fiveDayFundFlow,todayFundFlow") in seen


async def test_tencent_plate_fundflow_today_is_none_before_trading_and_errors_are_explicit(monkeypatch):
    no_trade = {**TODAY, "mainIn": "0", "retailIn": "0"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(tencent_upstream([], RECENT, no_trade, []))) as client:
        monkeypatch.setattr(base, "_client", client)
        source = tencent.TencentMarketDataSource()
        assert await source.fetch_plate_fundflow_today(BOARD) is None
        with pytest.raises(MarketUpstreamUnavailable, match="板块资金流历史"):
            await source.fetch_plate_fundflow_history(BOARD, 10)
        with pytest.raises(ValueError, match="板块代码无效"):
            await source.fetch_plate_fundflow_today("885001")


async def test_tencent_today_refuses_to_label_when_five_day_window_lags(monkeypatch):
    lagging = RECENT[:1]  # 窗口止于 12-03，最后一日净额与当日不一致
    async with httpx.AsyncClient(transport=httpx.MockTransport(tencent_upstream([], lagging, TODAY, []))) as client:
        monkeypatch.setattr(base, "_client", client)
        assert await tencent.TencentMarketDataSource().fetch_plate_fundflow_today(BOARD) is None


async def test_split_source_fetches_history_once_per_trade_day_and_today_on_each_refresh(monkeypatch):
    calls = {"history": 0, "today": 0}

    class SplitSource(MarketDataSourceBase):
        supports_split_plate_fundflow = True

        async def fetch_plate_fundflow_history(self, plate_id, days):
            calls["history"] += 1
            return [{"date": "20261203", "mainNetInflow": -2.6, "mainNetInflowRatio": -1.7}]

        async def fetch_plate_fundflow_today(self, plate_id):
            calls["today"] += 1
            return {"date": "20261204", "mainNetInflow": float(calls["today"]), "mainNetInflowRatio": 3.1}

    store = {}

    async def get_json(key):
        return store.get(key)

    async def set_json(key, value, ttl=None):
        store[key] = value

    async def fake_cache_trade_day():
        return "20261204"

    async def fake_is_closed_window():
        return False

    monkeypatch.setattr(market_cache, "get_json", get_json)
    monkeypatch.setattr(market_cache, "set_json", set_json)
    monkeypatch.setattr(MarketDomainService, "_cache_trade_day", fake_cache_trade_day)
    monkeypatch.setattr(MarketDomainService, "_is_closed_window", fake_is_closed_window)
    monkeypatch.setattr(MarketDomainService, "PLATE_FUNDFLOW_TODAY_TTL_SECONDS", 0)  # 每次调用都刷新当日
    monkeypatch.setattr(MarketDataSourceFactory, "resolve", classmethod(lambda cls, dataset: ("tencent", SplitSource())))

    first = await MarketDomainService.get_plate_fundflow(BOARD, 10)
    second = await MarketDomainService.get_plate_fundflow(BOARD, 10)

    assert calls == {"history": 1, "today": 2}
    assert [point["date"] for point in second["items"]] == ["20261203", "20261204"]
    assert first["items"][-1]["mainNetInflow"] == 1.0 and second["items"][-1]["mainNetInflow"] == 2.0


async def test_default_plate_fundflow_aggregates_member_rows_with_previous_frontend_formula():
    class MemberFlowSource(MarketDataSourceBase):
        async def fetch_members(self, plate_id):
            assert plate_id == "885001"
            return [{"code": "000001"}, {"code": "600000"}, {"code": "000001"}, {"code": ""}]

        async def fetch_fundflow(self, codes, days):
            assert codes == ["000001", "600000"] and days == 2
            row = lambda day, scale: {
                "date": day, "netInflow": 10 * scale, "mainIn": 30 * scale, "mainOut": 20 * scale,
                "netSuper": 4 * scale, "superIn": 10 * scale, "superOut": 6 * scale,
                "netBig": 6 * scale, "bigIn": 20 * scale, "bigOut": 14 * scale,
                "netMedium": -5 * scale, "mediumIn": 5 * scale, "mediumOut": 10 * scale,
                "netSmall": -5 * scale, "smallIn": 0, "smallOut": 5 * scale,
            }
            return {
                "000001.SZ": [row("2026-12-02", 1), row("2026-12-03", 1), row("2026-12-04", 1)],
                "600000.SS": [row("2026-12-04", 3)],
            }

    points = await MemberFlowSource().fetch_plate_fundflow("885001", 2)
    assert [point["date"] for point in points] == ["20261203", "20261204"]
    today = points[-1]
    assert today["mainNetInflow"] == pytest.approx(40 / 1e4)  # 万元 → 亿
    assert today["mainNetInflowRatio"] == pytest.approx(40 / 200 * 100)
    assert today["superLargeNetInflowRatio"] == pytest.approx(16 / 64 * 100)
    assert today["smallNetInflowRatio"] == pytest.approx(-100.0)


def test_plate_fundflow_follows_universe_source_and_cannot_be_bound_alone(monkeypatch):
    monkeypatch.setattr(MarketDataSourceFactory, "_explicit_bindings", {})
    monkeypatch.setattr(settings, "DEFAULT_MARKET_DATA_SOURCE", "tencent")
    assert MarketDataSourceFactory.current_bindings()["plate_fundflow"] == "xgb"

    MarketDataSourceFactory.reconfigure({key: "tencent" for key in ("universe", "members", "plate_index")})
    assert MarketDataSourceFactory.resolve("plate_fundflow")[0] == "tencent"
    with pytest.raises(MarketDataSourceConfigurationError, match="跟随 universe"):
        MarketDataSourceFactory.reconfigure({"plate_fundflow": "tencent"})

    monkeypatch.setattr(MarketDataSourceFactory, "_explicit_bindings", {})
    monkeypatch.setattr(settings, "DEFAULT_MARKET_DATA_SOURCE", "tdxaidata")
    assert MarketDataSourceFactory.current_bindings()["plate_fundflow"] == "tdxaidata"


async def test_plate_fundflow_service_caches_per_board_and_clamps_days(monkeypatch):
    monkeypatch.setattr(settings, "DEFAULT_MARKET_DATA_SOURCE", "tencent")
    monkeypatch.setattr(
        MarketDataSourceFactory, "_explicit_bindings",
        {key: "tencent" for key in ("universe", "members", "plate_index")},
    )
    latest_day = "20261204"
    point = {"date": latest_day, "mainNetInflow": 1.5, "mainNetInflowRatio": 2.0}
    cache_key = market_cache.source_key("plate_fundflow", "tencent", market_cache.plate_fundflow_key(BOARD, 10, latest_day))
    stored = {cache_key: {"date": latest_day, "fetchedAtTs": 0, "fetchSucceeded": True, "items": [point]}}

    async def fake_cache_trade_day():
        return latest_day

    async def fake_is_closed_window():
        return True

    async def fake_get_json(key):
        return stored.get(key)

    monkeypatch.setattr(MarketDomainService, "_cache_trade_day", fake_cache_trade_day)
    monkeypatch.setattr(MarketDomainService, "_is_closed_window", fake_is_closed_window)
    monkeypatch.setattr(market_cache, "get_json", fake_get_json)

    payload = await MarketDomainService.get_plate_fundflow(BOARD, 99)
    assert payload["items"] == [point]


class TestPlateFundflowRoute:
    @pytest.fixture(autouse=True)
    def isolate_route_lifespan(self, monkeypatch):
        from contextlib import asynccontextmanager
        from app.main import app

        @asynccontextmanager
        async def lifespan(_app):
            yield
        monkeypatch.setattr(app.router, "lifespan_context", lifespan)

    # 测试库在每个请求后回滚，每个用例只发一个请求。
    @pytest.mark.parametrize(("query", "status"), [
        (f"plateId={BOARD}&days=5", 200),
        ("plateId=bad", 400),
        (f"plateId={BOARD}&days=11", 422),
    ])
    def test_route_contract_and_errors(self, client, auth_headers, monkeypatch, query, status):
        calls = []

        async def fake_get_plate_fundflow(plate_id, days):
            calls.append((plate_id, days))
            if plate_id == "bad":
                raise ValueError("腾讯板块代码无效，请重新选择板块")
            return {"items": [{"date": "20261204", "mainNetInflow": 7.69, "mainNetInflowRatio": 3.11}]}

        monkeypatch.setattr(MarketDomainService, "get_plate_fundflow", fake_get_plate_fundflow)
        response = client.get(f"/api/v1/market/plate-fundflow?{query}", headers=auth_headers)
        assert response.status_code == status
        if status == 200:
            item = response.json()["data"]["items"][0]
            assert item["mainNetInflowRatio"] == 3.11 and item["superLargeNetInflow"] is None
            assert calls == [(BOARD, 5)]
