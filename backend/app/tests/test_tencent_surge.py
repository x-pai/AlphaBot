import httpx
import pytest

from app.core.config import settings
from app.services.market_data_sources import base, tencent
from app.services.market_data_sources.factory import MarketDataSourceFactory

GAINERS = [
    {"code": "sh600001", "name": "甲", "zdf": "20.01"},
    {"code": "sz000002", "name": "乙", "zdf": "10.00"},
    {"code": "bj920001", "name": "丙", "zdf": "8.50"},
    {"code": "sz000003", "name": "丁", "zdf": "6.99"},  # 低于 7%：截止，且不再翻页
    {"code": "sz000004", "name": "戊", "zdf": "6.50"},
]
# 板块成分数（腾讯板块目录 zgb = 上涨家数/成分数）
# ptE 成分股不足 10 只：不进入板块目录，即使有 2 只异动股也不参与
BOARDS = {"hy2": [("ptA", "行业A", "3/10")], "gn": [
    ("ptB", "宽概念B", "9/100"), ("ptC", "窄概念C", "2/12"), ("ptD", "概念D", "1/15"), ("ptE", "迷你概念E", "2/6"),
    ("ptY", "昨日涨停", "40/50"),  # 事件板块：密度最高也必须在源头去掉
]}
PLATES = {
    "sh600001": {"plate": [{"id": "A", "name": "行业A"}], "concept": [
        {"id": "B", "name": "宽概念B"}, {"id": "C", "name": "窄概念C"}, {"id": "Z", "name": "不在目录"},
        {"id": "E", "name": "迷你概念E"}, {"id": "Y", "name": "昨日涨停"},
    ], "area": [{"id": "03001", "name": "广东"}]},
    "sz000002": {"plate": [{"id": "A", "name": "行业A"}], "concept": [
        {"id": "B", "name": "宽概念B"}, {"id": "E", "name": "迷你概念E"}, {"id": "Y", "name": "昨日涨停"},
    ]},
    "bj920001": {"concept": [{"id": "C", "name": "窄概念C"}, {"id": "D", "name": "概念D"}, {"id": "B", "name": "宽概念B"}]},
}


def upstream(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, dict(request.url.params)
        calls.append(path.rsplit("/", 1)[-1])
        if path.endswith("/getBoardRankList"):
            assert params["board_code"] == "aStock" and params["sort_type"] == "priceRatio"
            offset, count = int(params["offset"]), int(params["count"])
            return httpx.Response(200, json={"code": 0, "data": {
                "total": len(GAINERS), "rank_list": GAINERS[offset:offset + count],
            }})
        if path.endswith("/pt/getRank"):
            assert params["board_type"] == "gn", "板块目录只取概念"
            rows = [{"code": code, "name": name, "zgb": zgb} for code, name, zgb in BOARDS[params["board_type"]]]
            return httpx.Response(200, json={"code": 0, "data": {"total": len(rows), "rank_list": rows}})
        if path.endswith("/plateNew"):
            return httpx.Response(200, json={"code": 0, "data": PLATES[params["code"]]})
        return httpx.Response(404)
    return handler


async def test_tencent_surge_ranks_plates_by_surge_density_and_caches_memberships(monkeypatch):
    calls = []
    monkeypatch.setattr(tencent, "PAGE_SIZE", 2)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream(calls))) as client:
        monkeypatch.setattr(base, "_client", client)
        source = tencent.TencentMarketDataSource()
        items = await source.fetch_surge()
        first_round = list(calls)
        again = await source.fetch_surge()

    assert [item["code"] for item in items] == ["600001", "000002", "920001"]  # 含北交所，止于 7%
    by_code = {item["code"]: item for item in items}
    # 密度：窄概念C 2/12 > 宽概念B 3/100；行业A 不在概念目录、迷你概念E 成分不足 10、昨日涨停为事件板块、概念D 只有 1 只异动股、不在目录的都忽略
    assert by_code["600001"]["plates"] == ["窄概念C", "宽概念B"]
    assert by_code["000002"]["plates"] == ["宽概念B"]
    assert by_code["920001"]["plates"] == ["窄概念C", "宽概念B"]
    assert all(item["analysis"] is None for item in items)
    assert first_round.count("getBoardRankList") == 2  # 第 2 页出现 6.99% 即停止，不拉第 3 页
    # 再次刷新：所属板块与板块成分数都走进程内缓存，只重拉涨幅榜
    assert again == items
    assert calls[len(first_round):] == ["getBoardRankList", "getBoardRankList"]


async def test_tencent_surge_is_empty_when_no_stock_reaches_threshold(monkeypatch):
    calls = []
    monkeypatch.setattr(tencent, "SURGE_MIN_CHANGE", 50.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream(calls))) as client:
        monkeypatch.setattr(base, "_client", client)
        assert await tencent.TencentMarketDataSource().fetch_surge() == []
    assert calls == ["getBoardRankList"]


def test_surge_follows_universe_source_unless_explicitly_bound(monkeypatch):
    monkeypatch.setattr(settings, "DEFAULT_MARKET_DATA_SOURCE", "tencent")
    monkeypatch.setattr(MarketDataSourceFactory, "_explicit_bindings", {})
    assert MarketDataSourceFactory.current_bindings()["surge"] == "tencent"
    MarketDataSourceFactory.reconfigure({"surge": "tdxaidata"})  # 显式绑定仍可覆盖
    assert MarketDataSourceFactory.current_bindings()["surge"] == "tdxaidata"


async def test_tencent_trending_is_rule_based_and_labeled(monkeypatch):
    def board(code, name, d20, d5, flow5, zgb="5/20"):
        return {"code": code, "name": name, "zgb": zgb, "zdf_d20": d20, "zdf_d5": d5, "zljlr_d5": flow5}

    rows = {
        "hy2": [board("ptH1", "行业强", "5.00", "1.00", "30000")],
        "gn": [
            board("ptG1", "概念最强", "12.85", "19.78", "240600"),
            board("ptG2", "五日回落", "9.00", "-0.50", "50000"),
            board("ptG3", "资金流出", "8.00", "2.00", "-1"),
            board("ptG4", "成分太少", "30.00", "9.00", "50000", zgb="3/9"),
            board("ptG5", "昨日连板", "40.00", "9.00", "50000"),
            board("ptG6", "二十日下跌", "-1.00", "5.00", "50000"),
            board("ptG7", "缺字段", None, "5.00", "50000"),
        ],
    }

    def handler(request):
        kind = request.url.params["board_type"]
        return httpx.Response(200, json={"code": 0, "data": {"total": len(rows[kind]), "rank_list": rows[kind]}})

    monkeypatch.setattr(tencent, "TRENDING_CANDIDATES", 10)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(base, "_client", client)
        items = await tencent.TencentMarketDataSource().fetch_trending()

    assert [item["plateId"] for item in items] == ["ptG1"]  # 行业板块不在概念目录中
    assert items[0] == {
        "plateId": "ptG1", "name": "概念最强", "stocks": [],
        "description": "规则计算：近20日 +12.85%，近5日 +19.78%，5日主力净流入 24.06 亿",
    }


def test_trending_follows_universe_source_unless_explicitly_bound(monkeypatch):
    monkeypatch.setattr(settings, "DEFAULT_MARKET_DATA_SOURCE", "tencent")
    monkeypatch.setattr(MarketDataSourceFactory, "_explicit_bindings", {})
    assert MarketDataSourceFactory.current_bindings()["trending"] == "tencent"
    MarketDataSourceFactory.reconfigure({"trending": "tdxaidata"})  # 显式绑定仍可覆盖
    assert MarketDataSourceFactory.current_bindings()["trending"] == "tdxaidata"
