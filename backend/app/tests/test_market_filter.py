"""市场过滤规则：唯一真相源 app/config/market_filter.json，在后端接口出口生效并下发给前端。"""

import json

import pytest

from app.services import market_filter as market_filter_module
from app.services.market_domain_service import MarketDomainService as Service
from app.services.market_filter import CONFIG_PATH, MarketFilter, market_filter, normalize_plate_name


def test_config_file_is_valid_and_regex_compiles_for_both_backend_and_frontend():
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    rules = MarketFilter(config)
    assert rules.exclude_st is True
    categories = config["plates"]["categories"]
    assert {category["key"] for category in categories} >= {"event", "fund", "style", "corporate", "region", "policy", "affiliate"}
    public = market_filter().public_plate_filter()
    # 下发给前端的是展开后的扁平结构，覆盖全部类别
    assert set(public["excludeExact"]) == {name for c in categories for name in c["exact"]}
    assert set(public["excludePatterns"]) == {pattern for c in categories for pattern in c["patterns"]}
    # 前端用 new RegExp 编译同一批正则：只允许 JS 与 Python 通用的写法（不含命名组、内联标志等）
    for pattern in public["excludePatterns"]:
        assert "(?P<" not in pattern and "(?i" not in pattern and "(?<" not in pattern


@pytest.mark.parametrize("name", [
    "昨日涨停", "昨日高振幅", "融资融券", "沪股通", "26三季报预增", "26三季报业绩反转", "ST概念",
    "上海自贸区", "陕西国企改革", "京津冀一体化", "一带一路", "乡村振兴", "杭州亚运会",
    "中航系", "军工央企", "大央企重组", "电力改革", "新质生产力", "数字经济",
    "物联网", "云计算", "5G概念", "区块链", "IPV6", "龙头股", "电子发票", "供销社",
    "并购重组", "股权激励", "白马股", "茅指数", "新股与次新股", "壳资源概念",
    # 同花顺涨停原因中的公司事件与名称炒作词（第二层活跃度也用同一套规则过滤）
    "上海国资", "股份回购", "三季报增长", "定增过会", "撤销风险警示", "“东方系”", "“羊”字辈", "金融控股",
])
def test_excluded_plates(name):
    assert market_filter().is_excluded_plate(name)


@pytest.mark.parametrize("name", [
    "量子通信", "光刻机", "人工智能", "大消费", "国资云概念", "汽车压铸一体化", "华为汽车股权合作",
    "BIPV概念(光伏建筑一体化)", "券商概念", "互联网金融", "MiniLED", "5.5G",
])
def test_kept_plates(name):
    assert not market_filter().is_excluded_plate(name)


def test_normalization_matches_frontend_and_relevant_plates_keeps_order():
    assert normalize_plateName_ok()
    rules = market_filter()
    assert rules.relevant_plates(["昨日涨停", "量子通信", "量子通信", "沪股通", "光刻机"]) == ["量子通信", "光刻机"]


def normalize_plateName_ok():
    return (
        normalize_plate_name("白酒Ⅱ") == "白酒"
        and normalize_plate_name("半导体(申万)") == "半导体"
        and normalize_plate_name("ＡＩ 算力") == "AI算力"
    )


@pytest.mark.parametrize(("name", "is_st"), [
    ("*ST天山", True), ("ST华铁", True), ("st中天", True), ("退市海越退", True), ("中天退", True),
    ("贵州茅台", False), ("退役军人", False),
])
def test_st_stock_detection_matches_frontend_rule(name, is_st):
    assert market_filter().is_st_stock(name) is is_st
    assert market_filter().keep_stock({"name": name}) is (not is_st)


async def test_service_exits_drop_excluded_boards_and_st_stocks(monkeypatch):
    async def fake_response(**kwargs):
        dataset = kwargs["dataset"]
        if dataset == "universe":
            return {"items": [{"code": "pt1", "name": "量子通信"}, {"code": "pt2", "name": "昨日涨停"}]}
        if dataset == "surge":
            return {"items": [
                {"code": "000001", "name": "神州信息", "plates": ["昨日涨停", "量子通信", "物联网", "数据安全"]},
                {"code": "000002", "name": "*ST天山", "plates": ["量子通信"]},
            ]}
        return {"items": []}

    async def fake_day():
        return "20261204"

    monkeypatch.setattr(Service, "_trade_day_response", classmethod(lambda cls, **kwargs: fake_response(**kwargs)))
    monkeypatch.setattr(Service, "_cache_trade_day", fake_day)
    monkeypatch.setattr(Service, "_ensure_universe_fresh", classmethod(lambda cls, *a: None))

    universe = await Service.get_universe()
    assert [item["name"] for item in universe["items"]] == ["量子通信"]
    surge = await Service.get_surge()
    assert surge["items"] == [{"code": "000001", "name": "神州信息", "plates": ["量子通信", "数据安全"]}]


async def test_pool_exit_drops_st_before_concepts(monkeypatch):
    async def fake_response(**kwargs):
        return {"items": [{"code": "000001", "name": "神州信息"}, {"code": "600001", "name": "ST华铁"}]}

    async def latest():
        return "20261204"

    seen = []

    async def attach(kind, day, items, source):
        seen.extend(item["name"] for item in items)
        return items

    monkeypatch.setattr(Service, "_trade_day_response", classmethod(lambda cls, **kwargs: fake_response(**kwargs)))
    monkeypatch.setattr(Service, "latest_trading_day", latest)
    monkeypatch.setattr(Service, "_attach_pool_concepts", attach)
    pool = await Service.get_pool("zt")
    assert [item["name"] for item in pool["items"]] == ["神州信息"]
    assert seen == ["神州信息"]  # ST 不参与概念密度的参照集合


def test_config_change_takes_effect_after_reload(monkeypatch, tmp_path):
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    next(c for c in config["plates"]["categories"] if c["key"] == "manual")["exact"].append("光刻机")
    path = tmp_path / "market_filter.json"
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(market_filter_module, "CONFIG_PATH", path)
    market_filter.cache_clear()
    try:
        assert market_filter().is_excluded_plate("光刻机")
    finally:
        market_filter.cache_clear()
