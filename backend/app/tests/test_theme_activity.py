"""第二层过滤：同花顺涨停原因 → 腾讯概念活跃度。"""

import asyncio
from copy import deepcopy
from datetime import date

import pytest

from app.services import market_cache, theme_activity
from app.services.market_domain_service import MarketDomainService as Service
from app.services.theme_activity import ThemeActivity
from app.services.trading_calendar_service import TradingCalendarService

pytestmark = pytest.mark.theme_activity

BOARDS = [
    {"code": "ptQ", "name": "量子通信", "memberCount": 110},
    {"code": "ptAI", "name": "人工智能", "memberCount": 1043},
    {"code": "ptR", "name": "人形机器人", "memberCount": 465},
    {"code": "ptM", "name": "元宇宙", "memberCount": 200},
    {"code": "ptG", "name": "光刻胶", "memberCount": 85},
    {"code": "ptH", "name": "双氧水概念", "memberCount": 24},
]
MEMBERS = {
    "600001": ["ptQ", "ptAI"], "600002": ["ptQ", "ptAI"], "600003": ["ptQ"],  # 量子科技：量子通信 3/3 > 人工智能 2/3
    "600004": ["ptR"], "600005": ["ptR"],
    "600006": ["ptM"],
    "600007": ["ptG", "ptH"], "600008": ["ptG", "ptH"], "600009": ["ptG", "ptH"],  # 覆盖率相同：取更小的双氧水
    "600010": ["ptQ"],
}
REASONS = {
    "20261202": [
        {"code": "600001", "name": "甲", "reasons": ["量子科技", "上海国资"]},
        {"code": "600002", "name": "乙", "reasons": ["量子科技", "股份回购"]},
        {"code": "600004", "name": "丁", "reasons": ["人形机器人"]},
        {"code": "600006", "name": "己", "reasons": ["元宇宙"]},  # 只出现 1 次：休眠
        {"code": "600007", "name": "庚", "reasons": ["湿电子化学品"]},
    ],
    "20261203": [
        {"code": "600003", "name": "丙", "reasons": ["量子科技"]},
        {"code": "600005", "name": "戊", "reasons": ["人形机器人", "AI"]},  # AI 过短，不算题材词
        {"code": "600008", "name": "辛", "reasons": ["湿电子化学品"]},
        {"code": "600009", "name": "壬", "reasons": ["湿电子化学品"]},
        {"code": "600010", "name": "*ST癸", "reasons": ["量子科技"]},  # ST 不计入
    ],
}


class Source:
    supports_pool_concepts = True

    async def fetch_universe(self):
        return deepcopy(BOARDS)


@pytest.fixture
def history(monkeypatch):
    async def recent(_limit, end_date=None):
        return [date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4)]

    async def reasons(day, *, latest):
        assert latest is False  # 活跃度只用历史数据
        return deepcopy(REASONS.get(day, []))

    async def plates(_source_name, _source, symbol):
        return [[code, code] for code in MEMBERS.get(symbol[2:], [])]

    monkeypatch.setattr(TradingCalendarService, "recent_trading_days", recent)
    monkeypatch.setattr(theme_activity, "limit_up_reasons", reasons)
    monkeypatch.setattr(theme_activity, "stock_plates", plates)
    theme_activity.reset()
    yield
    theme_activity.reset()


async def test_compute_links_reasons_by_name_then_member_coverage(history):
    payload = await theme_activity._compute("20261204", "tencent", Source(), {
        "lookbackDays": 60, "minHits": 2, "minStocks": 3, "minCoverage": 0.6,
    })
    assert payload["historyDays"] == 2  # 不含当日
    assert payload["tokenBoard"]["量子科技"] == "量子通信"  # 名字不同，按成分股覆盖率关联
    assert payload["tokenBoard"]["人形机器人"] == "人形机器人"  # 同名直接关联
    assert payload["tokenBoard"]["湿电子化学品"] == "双氧水概念"  # 覆盖率相同取成分股更少的
    assert "上海国资" not in payload["tokenBoard"] and "股份回购" not in payload["tokenBoard"]  # 第一层规则
    assert "AI" not in payload["tokenBoard"]
    # 元宇宙只被提到 1 次；量子科技的 ST 股不计入，仍有 3 只
    assert set(payload["activeNames"]) == {"量子通信", "人形机器人", "双氧水概念"}


def test_match_boards_only_picks_boards_the_stock_belongs_to():
    activity = ThemeActivity({"tokenBoard": {"量子科技": "量子通信"}, "boardByKey": {"光刻胶": "光刻胶"}})
    owned = ["人工智能", "光刻胶", "冰雪概念"]
    reasons = ["量子科技", "其它", "光刻胶", "实控人变更", "化工", "人工智能", "光刻胶"]
    # 量子科技不在所属板块里，但历史上关联到量子通信 → 仍按原因先后排在最前；其它/化工/实控人变更都对不上 → 忽略
    assert activity.match_boards(reasons, owned) == ["量子通信", "光刻胶", "人工智能"]
    assert activity.match_boards(["其它"], owned) == []


async def test_get_activity_computes_in_background_and_reuses_result(history, monkeypatch):
    store = {}

    async def get_json(key):
        return deepcopy(store.get(key))

    async def set_json(key, value, ttl=None):
        store[key] = deepcopy(value)

    monkeypatch.setattr(market_cache, "get_json", get_json)
    monkeypatch.setattr(market_cache, "set_json", set_json)

    first = await theme_activity.get_activity("20261204", "tencent", Source())
    assert first is None  # 首次不阻塞：后台计算
    await asyncio.gather(*theme_activity._tasks.values())
    ready = await theme_activity.get_activity("20261204", "tencent", Source())
    assert ready is not None and "量子通信" in ready.active_names
    # 新交易日算好之前沿用上一次的结果
    next_day = await theme_activity.get_activity("20261205", "tencent", Source())
    assert next_day is not None and next_day.day == "20261204"


async def test_service_filters_universe_and_labels_pools_with_activity(monkeypatch):
    activity = ThemeActivity({
        "day": "20261204", "active": ["ptQ", "ptR"], "activeNames": ["量子通信", "人形机器人"],
        "tokenBoard": {"量子科技": "量子通信"}, "boardByKey": {"人形机器人": "人形机器人"},
    })

    async def fake_activity():
        return activity

    async def fake_response(**kwargs):
        return {"items": [{"code": "ptQ", "name": "量子通信"}, {"code": "ptM", "name": "元宇宙"}]}

    async def fake_day():
        return "20261204"

    monkeypatch.setattr(Service, "_theme_activity", fake_activity)
    monkeypatch.setattr(Service, "_trade_day_response", classmethod(lambda cls, **kwargs: fake_response(**kwargs)))
    monkeypatch.setattr(Service, "_cache_trade_day", fake_day)
    universe = await Service.get_universe()
    assert [item["name"] for item in universe["items"]] == ["量子通信"]  # 元宇宙休眠

    # 股票池：有同花顺原因的用原因标签；没有的用密度排序概念，并只保留活跃板块
    class ConceptSource:
        supports_pool_concepts = True

        async def board_sizes(self):
            return {"ptQ": 110, "ptM": 200}

        async def fetch_stock_plates(self, symbol):
            return [("ptQ", "量子通信"), ("ptM", "元宇宙")]

    from app.services.market_data_sources.factory import MarketDataSourceFactory
    monkeypatch.setattr(MarketDataSourceFactory, "resolve", classmethod(lambda cls, dataset: ("tencent", ConceptSource())))
    store = {}

    async def get_json(key):
        return deepcopy(store.get(key))

    async def set_json(key, value, ttl=None):
        store[key] = deepcopy(value)

    async def reasons(day, *, latest):
        return [
            {"code": "600001", "name": "甲", "reasons": ["量子科技", "上海国资"]},
            {"code": "600002", "name": "乙", "reasons": ["其它"]},  # 同花顺盘中未标注的占位
        ]

    async def latest():
        return "20261204"

    monkeypatch.setattr(market_cache, "get_json", get_json)
    monkeypatch.setattr(market_cache, "set_json", set_json)
    monkeypatch.setattr(theme_activity, "limit_up_reasons", reasons)
    monkeypatch.setattr(Service, "latest_trading_day", latest)
    items = [
        {"code": "600001", "name": "甲", "reason": "IT服务", "concepts": ["IT服务"]},
        {"code": "600002", "name": "乙", "reason": "通信设备", "concepts": ["通信设备"]},
    ]
    enriched = await Service._attach_pool_concepts("zt", "20261204", items, "eastmoney")
    assert enriched[0]["concepts"] == ["量子通信"]  # 同花顺原因：量子科技 → 所属的量子通信；上海国资被第一层去掉
    # 有原因但对不上任何所属板块（「其它」）：不贴题材，保留原行业，不拿池内共同板块硬凑
    assert enriched[1]["concepts"] == ["通信设备"]
    # 同花顺没有原因的股票（如炸板池）：按池内密度推断，元宇宙休眠被去掉
    broken = await Service._attach_pool_concepts("zb", "20261204", [
        {"code": "600003", "name": "丙", "reason": "软件", "concepts": ["软件"]},
        {"code": "600004", "name": "丁", "reason": "软件", "concepts": ["软件"]},
    ], "eastmoney")
    assert [item["concepts"] for item in broken] == [["量子通信"], ["量子通信"]]
    assert all(item["reason"] in ("IT服务", "通信设备") for item in enriched)


def test_match_boards_accepts_names_containing_each_other():
    activity = ThemeActivity({})
    owned = ["烟草", "造纸概念", "液冷概念", "光伏概念", "东数西算/算力", "数据中心"]
    # 原因词包含板块名（含别名）即对得上；都包含时取更具体的
    assert activity.match_boards(["新型烟草用纸", "卷烟纸出口"], owned) == ["烟草"]
    assert activity.match_boards(["液冷铝材", "光伏边框"], owned) == ["液冷概念", "光伏概念"]
    assert activity.match_boards(["算力运营", "5.4亿数据中心协议"], owned) == ["东数西算/算力", "数据中心"]
    assert activity.match_boards(["其它", "重大资产重组"], owned) == []


def test_boards_outside_membership_need_exact_name_or_learned_link():
    activity = ThemeActivity({
        "tokenBoard": {"量子科技": "量子通信"},
        "boardByKey": {"人形机器人": "人形机器人", "燃气轮机": "燃气轮机", "黄金": "黄金概念", "净水": "净水概念"},
    })
    owned = ["净水概念"]
    # 按原因先后：量子科技（历史关联，非所属）在前，智慧水务包含不上也不同名 → 忽略，人形机器人同名
    assert activity.match_boards(["量子科技", "智慧水务", "人形机器人"], owned) == ["量子通信", "人形机器人"]
    assert activity.match_boards(["净水设备", "量子科技"], owned) == ["净水概念", "量子通信"]
    # 不属于的板块不用名称包含
    assert activity.match_boards(["燃气", "黄金拉丝", "其它"], owned) == []
