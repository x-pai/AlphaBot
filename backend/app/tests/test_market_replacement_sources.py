import json
from datetime import date, datetime

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db import session as db_module
from app.models.sentiment import SentimentPoolRaw, SentimentSyncStatus
from app.schemas.market import PlateFlowItem
from app.services.market_data_sources import base, tencent
from app.services.market_data_sources.base import MarketPoolHistoryUnavailable
from app.services.market_data_sources.eastmoney import EastmoneyMarketDataSource
from app.services.market_data_sources.factory import MarketDataSourceConfigurationError, MarketDataSourceFactory
from app.services.market_domain_service import MarketDomainService
from app.services.trading_calendar_service import TradingCalendarService


def test_default_migration_preserves_funds_and_keeps_tencent_board_ids_together(monkeypatch):
    monkeypatch.setattr(settings, "DEFAULT_MARKET_DATA_SOURCE", "tencent")
    monkeypatch.setattr(MarketDataSourceFactory, "_explicit_bindings", {})
    bindings = MarketDataSourceFactory.current_bindings()
    assert bindings["quotes"] == "tencent"
    assert bindings["pools"] == bindings["payoff_strong"] == "eastmoney"
    assert all(bindings[key] == "xgb" for key in ("fundflow", "surge", "trending", "universe", "members", "plate_index"))
    with pytest.raises(MarketDataSourceConfigurationError, match="同时绑定"):
        MarketDataSourceFactory.reconfigure({"members": "tencent"})
    assert MarketDataSourceFactory.current_bindings() == bindings
    group = {key: "tencent" for key in ("universe", "members", "plate_index")}
    MarketDataSourceFactory.reconfigure(group)
    # plate_fundflow、surge、trending 跟随 universe 一起切到腾讯
    assert MarketDataSourceFactory.current_bindings() == {
        **bindings, **group, "plate_fundflow": "tencent", "surge": "tencent", "trending": "tencent",
    }


async def test_tencent_preserves_quote_and_index_units_and_declares_actual_board_breadth(monkeypatch):
    seen_offsets = []

    def upstream(request):
        if request.url.host == "qt.gtimg.cn":
            fields = ["1", "测试", "600000", "10.21", *([""] * 28), "-1.2"]
            content = ('v_sh600000="' + '~'.join(fields) + '";').encode("gb18030")
            return httpx.Response(200, content=content)
        if request.url.path.endswith("/newfqkline/get"):
            return httpx.Response(200, json={"code": 0, "data": {"pt02GN2417": {
                "day": [["2026-12-02", "1263.68", "1274.28", "1287.81", "1254.93"]],
            }}})
        offset = int(request.url.params["offset"])
        seen_offsets.append(offset)
        kind = request.url.params["board_type"]
        return httpx.Response(200, json={"code": 0, "data": {"total": 2, "rank_list": [{
            "code": f"pt{kind}123{offset}", "name": "电子特气", "zgb": "18/21", "zdf": "5.4", "zljlr": "25000",
        }]}})

    monkeypatch.setattr(tencent, "PAGE_SIZE", 1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(base, "_client", client)
        source = tencent.TencentMarketDataSource()
        assert (await source.fetch_quotes(["600000"]))["600000"] == {"name": "测试", "price": 10.21, "change": -1.2}
        boards = await source.fetch_universe()
        assert len(boards) == 4 and sorted(seen_offsets) == [0, 0, 1, 1]
        assert {key: boards[0].get(key) for key in ("memberCount", "upCount", "downCount", "netFlow")} == {
            "memberCount": 21, "upCount": 18, "downCount": None, "netFlow": 2.5,
        }
        assert PlateFlowItem.model_validate(boards[0]).model_dump()["memberCount"] == 21
        assert (await source.fetch_plate_index("pt02GN2417", 1))[0] == {
            "date": "2026-12-02", "open": 1263.68, "close": 1274.28, "high": 1287.81, "low": 1254.93,
        }


async def test_eastmoney_distinguishes_missing_history_from_empty_and_preserves_pool_fields(monkeypatch):
    async def latest():
        return date(2026, 12, 3)

    monkeypatch.setattr(TradingCalendarService, "latest_trading_day", latest)
    monkeypatch.setattr(EastmoneyMarketDataSource, "_archived_pool", staticmethod(lambda *args: None))

    def upstream(request):
        day = request.url.params["date"]
        rows = []
        if request.url.path.endswith("getTopicZTPool"):
            rows = [{"c": "000158", "n": "常山北明", "p": 20330, "fbt": 92500, "lbc": 5, "hybk": "IT服务Ⅱ"}]
        if request.url.path.endswith("getTopicQSPool"):
            rows = [{"c": "920092", "n": "汉鑫科技", "zdp": 29.9, "zttj": {"days": 4, "ct": 3}}]
        return httpx.Response(200, json={"rc": 0, "data": {"tc": len(rows), "qdate": 20261203, "pool": rows}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(base, "_client", client)
        source = EastmoneyMarketDataSource()
        with pytest.raises(MarketPoolHistoryUnavailable):
            await source.fetch_pool("dt", "20261202")
        assert await source.fetch_pool("dt", "20261203") == []
        row, = await source.fetch_pool("zt", "20261202")
        assert (row["code"], row["price"], row["lbc"], row["time"]) == ("000158", 20.33, 5, 565)
        strong, = await source.fetch_payoff("strong", "20261202")
        assert (strong["days"], strong["boards"]) == (4, 3)


async def test_eastmoney_reads_only_post_close_positive_archives(monkeypatch, tmp_path):
    day = date(2026, 12, 2)
    engine = create_engine(f"sqlite:///{tmp_path / 'sentiment.db'}")
    for model in (SentimentPoolRaw, SentimentSyncStatus):
        model.__table__.create(engine)
    session = sessionmaker(bind=engine)
    monkeypatch.setattr(db_module, "SessionLocal", session)
    try:
        with session() as db:
            db.add_all([
                SentimentSyncStatus(trade_date=day, pool_type="strong", status="success", updated_at=datetime(2026, 12, 2, 7, 31)),
                SentimentSyncStatus(trade_date=day, pool_type="dt", status="success", updated_at=datetime(2026, 12, 2, 7, 31)),
                SentimentSyncStatus(trade_date=day, pool_type="zt", status="success", updated_at=datetime(2026, 12, 2, 6, 59)),
                SentimentPoolRaw(trade_date=day, pool_type="strong", symbol="600000",
                                 payload_json=json.dumps({"代码": "600000", "名称": "示例", "最新价": 12.34, "涨停统计": "4/3"})),
            ])
            db.commit()

        async def latest():
            return date(2026, 12, 3)

        monkeypatch.setattr(TradingCalendarService, "latest_trading_day", latest)
        monkeypatch.setattr(base, "_client", object())
        source = EastmoneyMarketDataSource()
        strong, = await source.fetch_payoff("strong", "20261202")
        assert (strong["days"], strong["boards"]) == (4, 3)
        assert source._archived_pool(day, "zt") is None
        assert source._archived_pool(day, "dt") is None
    finally:
        engine.dispose()


async def test_pool_batch_keeps_confirmed_empty_days_and_omits_missing_days(monkeypatch):
    async def get_pool(kind, day):
        if day == "20261201":
            raise MarketPoolHistoryUnavailable("unavailable")
        return {"items": []}

    monkeypatch.setattr(MarketDomainService, "get_pool", get_pool)
    result = await MarketDomainService.get_pools_batch(["20261201", "20261202"], ["dt"])
    assert result == {"dtByDate": {"20261202": []}, "ztByDate": {}, "zbByDate": {}, "dataStatus": []}
