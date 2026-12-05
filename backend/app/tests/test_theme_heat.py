"""题材热度：涨停集中度与状态。"""

from copy import deepcopy
from datetime import date, timedelta

import pytest

from app.services import market_cache, theme_heat
from app.services.market_domain_service import MarketDomainService as Service
from app.services.trading_calendar_service import TradingCalendarService


def test_concentration_removes_board_size_and_market_tide():
    # 100 只成分股、全市场 53 只涨停 → 应有 1 只；涨停 3 只 → (3+1)/(1+1) = 2 倍
    assert theme_heat.concentration(3, 100, 53) == pytest.approx(2.0)
    # 同样 3 只涨停，大盘火热（应有 5 只）时集中度低于 1
    assert theme_heat.concentration(3, 100, 265) < 1
    # 小板块偶然 1 只涨停不会被放大成几十倍
    assert theme_heat.concentration(1, 10, 53) < 2


@pytest.mark.parametrize(
    ("series", "state"),
    [
        ([1.0] * 10, "冷却"),
        ([1.0] * 7 + [2.5, 2.5, 2.5], "新启动"),  # 前 7 日不活跃，近 3 日明显升温
        ([2.0] * 7 + [3.0, 3.0, 3.0], "加强"),
        ([2.0] * 10, "持续"),
        ([2.5] * 7 + [1.2, 1.2, 1.2], "退潮"),
    ],
)
def test_classify_by_level_and_direction(series, state):
    assert theme_heat.classify(series)["state"] == state


def test_classify_needs_full_window():
    assert theme_heat.classify([2.0] * 9) is None


class Source:
    supports_pool_concepts = True

    async def board_sizes(self):
        return {"ptA": 100, "ptB": 100, "ptQuiet": 100}


@pytest.fixture
def heat_env(monkeypatch):
    days = [date(2026, 11, 2) + timedelta(days=i) for i in range(19)]
    hot = {d.strftime("%Y%m%d"): 3 if i >= 16 else 0 for i, d in enumerate(days)}  # ptA 最近 3 天每天 3 只
    store = {}

    async def recent(limit, end_date=None):
        return days[-limit:]

    async def counts(day, source_name, source, *, latest):
        if day == days[-1].strftime("%Y%m%d") and latest:
            raise AssertionError("closed window must not use intraday counts")
        return {"total": 53, "counts": {"ptA": hot[day], "ptB": 1}}

    async def latest_day():
        return days[-1].strftime("%Y%m%d")

    async def closed():
        return True

    async def get_json(key):
        return deepcopy(store.get(key))

    async def set_json(key, value, ttl=None):
        store[key] = deepcopy(value)

    from app.services.market_data_sources.factory import MarketDataSourceFactory
    monkeypatch.setattr(MarketDataSourceFactory, "resolve", classmethod(lambda cls, dataset: ("tencent", Source())))
    monkeypatch.setattr(TradingCalendarService, "recent_trading_days", recent)
    monkeypatch.setattr(theme_heat, "plate_limit_up_counts", counts)
    monkeypatch.setattr(Service, "latest_trading_day", latest_day)
    monkeypatch.setattr(Service, "_is_closed_window", closed)
    monkeypatch.setattr(market_cache, "get_json", get_json)
    monkeypatch.setattr(market_cache, "set_json", set_json)
    return days


async def test_plate_heat_returns_series_and_states(heat_env):
    payload = await Service.get_plate_heat()
    assert len(payload["dates"]) == 10 and payload["dates"][-1] == "20261120"
    assert payload["intraday"] is False and payload["totals"] == [53] * 10
    items = {item["plateId"]: item for item in payload["items"]}
    assert "ptQuiet" not in items  # 回看期内没有涨停的板块不返回
    a = items["ptA"]
    assert a["counts"][-3:] == [3, 3, 3] and a["concentration"][-1] == pytest.approx(2.0)
    assert a["state"] == "新启动" and a["states"][-1] == "新启动" and a["states"][-4] == "冷却"
    # 每天 1 只涨停（与随机持平）的板块是冷却
    assert items["ptB"]["state"] == "冷却"

    only = await Service.get_plate_heat(["ptB"])
    assert [item["plateId"] for item in only["items"]] == ["ptB"]


async def test_plate_heat_skips_today_before_any_limit_up(heat_env, monkeypatch):
    async def counts(day, source_name, source, *, latest):
        if day == heat_env[-1].strftime("%Y%m%d"):
            return {"total": 0, "counts": {}}
        return {"total": 53, "counts": {"ptA": 2}}

    monkeypatch.setattr(theme_heat, "plate_limit_up_counts", counts)
    payload = await Service.get_plate_heat()
    assert payload["dates"][-1] == "20261119"  # 当日还没有涨停数据，不当作全市场冷却


async def test_ths_plate_hot_maps_names_aliases_and_learned_links(monkeypatch):
    from app.services import theme_activity
    from app.services.market_data_sources.factory import MarketDataSourceFactory
    from app.services.theme_activity import ThemeActivity

    hot = [
        {"code": "1", "name": "储能", "rank": 1, "heat": 9000.0, "change": 0, "hotTag": "", "tag": ""},
        {"code": "2", "name": "共封装光学(CPO)", "rank": 2, "heat": 5000.0, "change": 0, "hotTag": "", "tag": ""},
        {"code": "3", "name": "东数西算(算力)", "rank": 3, "heat": 4000.0, "change": 0, "hotTag": "", "tag": ""},
        {"code": "4", "name": "量子科技", "rank": 4, "heat": 3000.0, "change": 0, "hotTag": "", "tag": ""},
        {"code": "5", "name": "无对应概念", "rank": 5, "heat": 2000.0, "change": 0, "hotTag": "", "tag": ""},
    ]

    class Ths:
        async def fetch_plate_hot(self):
            return deepcopy(hot)

    class Universe:
        async def fetch_universe(self):
            return [
                {"code": "ptE", "name": "储能概念"},
                {"code": "ptC", "name": "共封装光模块(CPO）"},
                {"code": "ptS", "name": "东数西算/算力"},
                {"code": "ptQ", "name": "量子通信"},
            ]

    async def activity():
        return ThemeActivity({"tokenBoard": {"量子科技": "量子通信"}})

    async def day():
        return "20261204"

    async def passthrough(key, ttl, fetch):
        return await fetch()

    monkeypatch.setattr(theme_activity, "ths_source", lambda: Ths())
    monkeypatch.setattr(MarketDataSourceFactory, "resolve", classmethod(lambda cls, dataset: ("tencent", Universe())))
    monkeypatch.setattr(Service, "_theme_activity", activity)
    monkeypatch.setattr(Service, "_cache_trade_day", day)
    monkeypatch.setattr(market_cache, "cached_call", passthrough)
    items = (await Service.get_ths_plate_hot())["items"]
    assert [item["plateId"] for item in items] == ["ptE", "ptC", "ptS", "ptQ", None]


async def test_plate_members_fill_missing_net_flow_from_eastmoney(monkeypatch):
    from app.services.market_data_sources.eastmoney_funds import EastmoneyFundsUnavailable, eastmoney_funds

    items = [{"code": "600001", "netFlow": None}, {"code": "000002", "netFlow": None}, {"code": "300003", "netFlow": 0.5}]
    seen = {}

    async def flows(key, symbols, *, final):
        seen.update(key=key, symbols=symbols, final=final)
        return {"600001": 1.2e8, "300003": 9e8}

    async def closed():
        return True

    monkeypatch.setattr(eastmoney_funds, "stock_main_flow", flows)
    monkeypatch.setattr(Service, "_is_closed_window", closed)
    result = await Service._attach_member_main_flow("ptA", "20261204", items)
    assert [item["netFlow"] for item in result] == [1.2, None, 0.5]  # 只补缺失的；东财没给的保持 null
    assert seen == {"key": "members:ptA:20261204", "symbols": ["sh600001", "sz000002", "sz300003"], "final": True}

    async def down(*_args, **_kwargs):
        raise EastmoneyFundsUnavailable("cooling")

    monkeypatch.setattr(eastmoney_funds, "stock_main_flow", down)
    assert await Service._attach_member_main_flow("ptA", "20261204", items) == items  # 失败不影响成分股
