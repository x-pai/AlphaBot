"""股票池题材：用板块目录来源的概念（按当日池内密度排序）替换东财行业。"""

from copy import deepcopy

import pytest

from app.services import market_cache
from app.services.market_data_sources.factory import MarketDataSourceFactory
from app.services.market_domain_service import MarketDomainService as Service

DAY = "20261204"


class ConceptSource:
    """板块目录来源桩：B 为窄概念，W 为宽概念，C 只有一只股票命中。"""

    supports_pool_concepts = True

    def __init__(self, fail=False):
        self.plate_calls: list[str] = []
        self.fail = fail

    async def board_sizes(self):
        return {"ptB": 10, "ptW": 1000, "ptC": 10}

    async def fetch_stock_plates(self, symbol):
        self.plate_calls.append(symbol)
        if self.fail:
            raise RuntimeError("upstream down")
        plates = {
            "sz000001": [("ptW", "宽概念"), ("ptB", "窄概念"), ("ptX", "不在目录")],
            "sz000002": [("ptW", "宽概念"), ("ptB", "窄概念"), ("ptC", "孤立概念")],
            "sh600003": [("ptW", "宽概念")],
            "bj920004": [],
        }
        return plates.get(symbol, [])


def pool_item(code, reason="东财行业"):
    return {"code": code, "name": code, "reason": reason, "concepts": [reason]}


@pytest.fixture
def market(monkeypatch):
    store: dict = {}

    async def get_json(key):
        return deepcopy(store.get(key))

    async def set_json(key, value, ttl=None):
        store[key] = deepcopy(value)

    monkeypatch.setattr(market_cache, "get_json", get_json)
    monkeypatch.setattr(market_cache, "set_json", set_json)
    return store


def use_source(monkeypatch, source):
    monkeypatch.setattr(MarketDataSourceFactory, "resolve", classmethod(lambda cls, dataset: ("tencent", source)))


async def test_concepts_are_ranked_by_pool_density_and_keep_industry_in_reason(market, monkeypatch):
    source = ConceptSource()
    use_source(monkeypatch, source)
    items = [pool_item("000001"), pool_item("000002"), pool_item("600003"), pool_item("920004")]

    enriched = await Service._attach_pool_concepts("zt", DAY, items, "eastmoney")

    by_code = {item["code"]: item for item in enriched}
    # 密度：窄概念 2/10 > 宽概念 3/1000；孤立概念只命中 1 只，不在目录的忽略
    assert by_code["000001"]["concepts"] == ["窄概念", "宽概念"]
    assert by_code["000002"]["concepts"] == ["窄概念", "宽概念"]
    assert by_code["600003"]["concepts"] == ["宽概念"]
    assert by_code["920004"]["concepts"] == ["东财行业"]  # 没有相关概念：保留原题材
    assert all(item["reason"] == "东财行业" for item in enriched)  # 行业留作前端兜底

    # 同一池子再次读取：排好的概念表与个股所属板块都走缓存，不再请求上游
    calls = len(source.plate_calls)
    assert await Service._attach_pool_concepts("zt", DAY, items, "eastmoney") == enriched
    assert len(source.plate_calls) == calls


async def test_broken_pool_uses_same_day_limit_up_pool_as_reference(market, monkeypatch):
    use_source(monkeypatch, ConceptSource())
    zt_key = market_cache.source_key("pools", "eastmoney", market_cache.pool_key("zt", DAY))
    market[zt_key] = {"date": DAY, "fetchedAtTs": 1, "fetchSucceeded": True, "items": [pool_item("000002")]}

    enriched = await Service._attach_pool_concepts("zb", DAY, [pool_item("000001")], "eastmoney")

    # 炸板池只有一只股票，但并上当日涨停池后窄概念命中 2 只
    assert enriched[0]["concepts"] == ["窄概念", "宽概念"]


async def test_enrichment_failure_or_unsupported_universe_keeps_pool_unchanged(market, monkeypatch):
    items = [pool_item("000001"), pool_item("000002")]
    use_source(monkeypatch, ConceptSource(fail=True))
    assert await Service._attach_pool_concepts("zt", DAY, items, "eastmoney") == items

    class NoConcepts:
        supports_pool_concepts = False

    use_source(monkeypatch, NoConcepts())
    assert await Service._attach_pool_concepts("zt", DAY, items, "eastmoney") == items
