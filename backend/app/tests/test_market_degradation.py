from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services import market_cache
from app.services.market_data_sources.base import MarketUpstreamUnavailable
from app.services.market_data_sources.factory import MarketDataSourceFactory
from app.services.market_domain_service import MarketDomainService as Service


DAY = "20261204"
CASES = [
    ("pool_zt", "xgb", "get_pool", ("zt",), "pools", market_cache.pool_key("zt", DAY)),
    ("universe", "tencent", "get_universe", (), "universe", market_cache.universe_key_for_day(DAY)),
    ("surge", "xgb", "get_surge", (), "surge", market_cache.surge_key_for_day(DAY)),
    ("fundflow", "xgb", "get_fundflow", ("600000", 5), "fundflow", market_cache.fundflow_key(["600000"], 5, DAY)),
    ("trending", "xgb", "get_trending", (), "trending", market_cache.trending_key(DAY)),
    ("members", "tencent", "get_plate_members", ("pt02GN2417",), "members", market_cache.members_key("pt02GN2417", DAY)),
    ("plate_index", "tencent", "get_plate_index", ("pt02GN2417", 12), "plate_index", market_cache.plate_index_key("pt02GN2417", 12, DAY)),
]


@pytest.fixture
def market(monkeypatch):
    state = SimpleNamespace(now=1_796_356_800.0, stored={}, calls=0, fail=True, result=[], source="xgb", closed=False)

    async def get_json(key):
        return deepcopy(state.stored.get(key))

    async def set_json(key, value, ttl=None):
        state.stored[key] = deepcopy(value)

    async def mark_failed(key, payload, failed_at):
        current = state.stored.get(key)
        if current and current.get("fetchedAtTs") == payload.get("fetchedAtTs"):
            state.stored[key] = {**current, "refreshFailedAtTs": failed_at}

    async def cached_call(key, ttl, fetch):
        if key not in state.stored:
            state.stored[key] = await fetch()
        return deepcopy(state.stored[key])

    async def day():
        return DAY

    async def closed():
        return state.closed

    async def fetch(*args):
        state.calls += 1
        if state.fail:
            raise MarketUpstreamUnavailable("provider unavailable")
        return deepcopy(state.result)

    source = SimpleNamespace(**{name: fetch for name in (
        "fetch_pool", "fetch_universe", "fetch_surge", "fetch_fundflow",
        "fetch_trending", "fetch_members", "fetch_plate_index",
    )})
    monkeypatch.setattr(MarketDataSourceFactory, "resolve", lambda dataset: (state.source, source))
    monkeypatch.setattr(Service, "latest_trading_day", day)
    monkeypatch.setattr(Service, "_is_closed_window", closed)
    monkeypatch.setattr(Service, "_is_after_close", lambda now: state.closed)
    monkeypatch.setattr(Service, "_freshness_last_ok", {})
    monkeypatch.setattr(Service, "_freshness_locks", {})
    monkeypatch.setattr(market_cache, "get_json", get_json)
    monkeypatch.setattr(market_cache, "set_json", set_json)
    monkeypatch.setattr(market_cache, "mark_refresh_failed", mark_failed)
    monkeypatch.setattr(market_cache, "cached_call", cached_call)
    monkeypatch.setattr("app.services.market_domain_service.time.time", lambda: state.now)
    return state


@pytest.mark.parametrize("dataset,source,method,args,binding,suffix", CASES)
async def test_refresh_failure_retains_snapshot_and_recovers_after_retry(market, dataset, source, method, args, binding, suffix):
    market.source = source
    key = market_cache.source_key(binding, source, suffix)
    old_items = {"600000": []} if dataset == "fundflow" else [{"name": "old"}]
    new_items = {"600000": [{"date": DAY}]} if dataset == "fundflow" else [{"name": "new"}]
    if dataset == "trending":
        old_items[0]["plateId"] = "123"
        new_items[0]["plateId"] = "456"
    original_at = market.now - 3600
    market.stored[key] = {"date": DAY, "fetchedAtTs": original_at, "items": old_items}
    load = getattr(Service, method)

    stale = await load(*args)
    assert stale["items"] == old_items
    assert stale["dataStatus"][0]["state"] == "stale"
    assert stale["dataStatus"][0]["lastSuccessAt"] == original_at
    assert market.stored[key]["fetchedAtTs"] == original_at
    assert market.calls == 1

    market.now += 1
    throttled = await load(*args)
    assert throttled["dataStatus"][0]["state"] == "stale"
    assert market.calls == 1

    market.now += Service.FAILED_REFRESH_RETRY_SECONDS
    market.fail = False
    market.result = new_items
    market.closed = True  # Failure recovery must still run after close.
    recovered = await load(*args)
    assert recovered["items"] == new_items
    assert recovered["dataStatus"][0]["state"] == "fresh"
    assert recovered["dataStatus"][0]["lastSuccessAt"] == market.now
    assert "refreshFailedAtTs" not in market.stored[key]


@pytest.mark.parametrize("dataset,source,method,args,binding,suffix", CASES)
async def test_cold_failure_is_unavailable_without_poisoning_or_crossing_cache(market, dataset, source, method, args, binding, suffix):
    market.source = source
    key = market_cache.source_key(binding, source, suffix)
    market.stored[key + ":previous-day"] = {"date": "20261203", "items": [{"name": "yesterday"}]}
    other_source_key = market_cache.source_key(binding, "other", suffix)
    market.stored[other_source_key] = {"date": DAY, "items": [{"name": "other source"}]}
    before = deepcopy(market.stored)

    failed = await getattr(Service, method)(*args)
    assert failed["items"] == ({} if dataset == "fundflow" else [])
    status = failed["dataStatus"][0]
    assert status["state"] == "unavailable"
    assert status["lastSuccessAt"] is None
    assert status["source"] == source
    assert market.stored == before

    market.fail = False
    market.result = {} if dataset == "fundflow" else []
    empty = await getattr(Service, method)(*args)
    assert empty["items"] == market.result
    assert empty["dataStatus"][0]["state"] == "fresh"
    assert key in market.stored


async def test_strict_tdx_mode_does_not_serve_stale_data(market):
    market.source = "tdxaidata"
    key = market_cache.source_key("surge", "tdxaidata", market_cache.surge_key_for_day(DAY))
    market.stored[key] = {"date": DAY, "fetchedAtTs": market.now - 3600, "items": [{"name": "old"}]}
    with pytest.raises(MarketUpstreamUnavailable):
        await Service.get_surge()
    assert "refreshFailedAtTs" not in market.stored[key]


async def test_redis_failure_is_not_disguised_as_upstream_degradation(market, monkeypatch):
    async def fail(key):
        raise market_cache.MarketCacheUnavailable("redis failed")

    monkeypatch.setattr(market_cache, "get_json", fail)
    with pytest.raises(market_cache.MarketCacheUnavailable):
        await Service.get_surge()


async def test_failing_request_does_not_overwrite_concurrent_success(market):
    key = market_cache.source_key("surge", "xgb", market_cache.surge_key_for_day(DAY))
    market.stored[key] = {"date": DAY, "fetchedAtTs": market.now - 3600, "items": [{"name": "old"}]}

    async def fail_after_another_request_recovers():
        market.now += 1
        market.stored[key] = {"date": DAY, "fetchedAtTs": market.now, "items": [{"name": "new"}]}
        raise MarketUpstreamUnavailable("old request failed")

    result = await Service._trade_day_response(
        dataset="surge", source_name="xgb", cache_key=key, trade_day=DAY,
        fetch=fail_after_another_request_recovers,
    )
    assert result["items"] == [{"name": "new"}]
    assert result["dataStatus"][0]["state"] == "fresh"
    assert "refreshFailedAtTs" not in market.stored[key]


async def test_legacy_failure_empty_is_retried_after_close(market):
    key = market_cache.source_key("surge", "xgb", market_cache.surge_key_for_day(DAY))
    market.closed = True
    market.stored[key] = {"date": DAY, "fetchedAtTs": market.now - 60, "items": []}
    result = await Service.get_surge()
    assert market.calls == 1
    assert result["dataStatus"][0]["state"] == "unavailable"
    assert result["dataStatus"][0]["lastSuccessAt"] is None


async def test_confirmed_successful_empty_retains_its_timestamp_on_failure(market):
    key = market_cache.source_key("surge", "xgb", market_cache.surge_key_for_day(DAY))
    market.stored[key] = {"date": DAY, "fetchedAtTs": market.now - 3600, "fetchSucceeded": True, "items": []}
    result = await Service.get_surge()
    assert result["items"] == []
    assert result["dataStatus"][0]["state"] == "stale"
    assert result["dataStatus"][0]["lastSuccessAt"] == market.now - 3600


async def test_unavailable_surge_does_not_discard_successful_market_context(market, monkeypatch):
    async def pool(kind, day):
        return {"items": [{"code": "600000", "name": "example", "concepts": ["example"]}]}

    async def universe():
        return {"items": [{"code": "pt02GN2417", "name": "example"}]}

    monkeypatch.setattr(Service, "get_pool", pool)
    monkeypatch.setattr(Service, "get_universe", universe)
    context = await Service.get_latest_context()
    assert context["latestZt"][0]["code"] == "600000"
    assert context["baseUniverse"][0]["code"] == "pt02GN2417"
    assert context["surge"] == []
    assert context["dataStatus"][0]["dataset"] == "surge"
    assert context["dataStatus"][0]["state"] == "unavailable"


def test_degradation_metadata_survives_route_serialization(client, auth_headers, monkeypatch):
    async def trending():
        return {"items": [], "dataStatus": [{
            "key": "test", "dataset": "trending", "source": "xgb", "state": "unavailable",
            "tradeDate": DAY, "lastSuccessAt": None, "reason": "上游数据刷新失败",
        }]}

    monkeypatch.setattr(Service, "get_trending", trending)
    response = client.get("/api/v1/market/trending", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["data"]["dataStatus"][0]["state"] == "unavailable"
