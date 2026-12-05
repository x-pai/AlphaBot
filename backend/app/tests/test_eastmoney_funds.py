import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest
from redis.exceptions import ConnectionError

from app.services.market_data_sources import eastmoney_funds as funds


class SharedRedis:
    def __init__(self, now):
        self.now = now
        self.values = {}
        self.leases = {}
        self.available = True

    async def get(self, key):
        if not self.available:
            raise ConnectionError("Redis offline")
        expiry, value = self.values.get(key, (0, None))
        return value if expiry > self.now() else None

    async def set(self, key, value, *, ex):
        if not self.available:
            raise ConnectionError("Redis offline")
        self.values[key] = (self.now() + ex, value)

    def lock(self, key, **options):
        lock = self.leases.setdefault(key, asyncio.Lock())

        async def acquire():
            if not self.available:
                raise ConnectionError("Redis offline")
            return await lock.acquire()

        async def release():
            lock.release()

        return SimpleNamespace(acquire=acquire, release=release)


@pytest.fixture
def shared_clock(monkeypatch):
    clock = SimpleNamespace(now=datetime.now(funds.SHANGHAI).timestamp(), sleeps=[])

    async def sleep(seconds):
        clock.sleeps.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(funds, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(funds, "asyncio", SimpleNamespace(Lock=asyncio.Lock, timeout=asyncio.timeout, sleep=sleep))
    redis = SharedRedis(lambda: clock.now)
    monkeypatch.setattr(funds, "get_async_redis_client", lambda: redis)
    return clock, redis


async def test_five_minute_cache_and_rate_limit_are_shared_between_callers(monkeypatch, shared_clock):
    clock, _ = shared_clock
    today = datetime.now(funds.SHANGHAI).date()
    yesterday = today - timedelta(days=1)
    calls = []

    async def upstream(request):
        calls.append((request.url.host, clock.now))
        if request.url.host == "push2his.eastmoney.com":
            await asyncio.sleep(0)
            return httpx.Response(200, json={"data": {"klines": [f"{yesterday},5.5,0", f"{today},124.5,0"]}})
        assert request.url.params["filter"] == f'(MUTUAL_TYPE="005")(TRADE_DATE=\'{today}\')'
        return httpx.Response(200, json={"result": {"data": [{"TRADE_DATE": f"{today} 00:00:00", "NET_DEAL_AMT": 12345}]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        monkeypatch.setattr(funds, "http_client", lambda: http)
        first, second = funds.EastmoneyFundsClient(), funds.EastmoneyFundsClient()
        assert await asyncio.gather(first.market_main(today), second.market_main(today)) == [124.5, 124.5]
        assert len(calls) == 1
        assert await second.northbound(today) == 123.45
        assert calls[1][1] - calls[0][1] >= 1
        clock.now = calls[0][1] + 299
        assert await first.market_main(today) == 124.5
        assert len(calls) == 2
        clock.now = calls[0][1] + 300
        assert await first.market_main(yesterday) == 5.5
        assert len(calls) == 2
        assert await second.market_main(today) == 124.5
        assert len(calls) == 3


async def test_429_pauses_other_funding_requests_and_keeps_last_data(monkeypatch, shared_clock):
    clock, _ = shared_clock
    today = datetime.now(funds.SHANGHAI).date()
    calls = []

    async def upstream(request):
        calls.append(request.url.host)
        if len(calls) == 2:
            return httpx.Response(429, headers={"Retry-After": "20"})
        if len(calls) == 1:
            return httpx.Response(200, json={"data": {"klines": [f"{today},-25.5,1"]}})
        return httpx.Response(200, json={"result": {"data": [{"TRADE_DATE": str(today), "NET_DEAL_AMT": 100}]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        monkeypatch.setattr(funds, "http_client", lambda: http)
        first, second = funds.EastmoneyFundsClient(), funds.EastmoneyFundsClient()
        assert await first.market_main(today) == -25.5
        clock.now += 301
        assert await second.market_main(today) == -25.5
        with pytest.raises(funds.EastmoneyFundsUnavailable, match="冷却"):
            await first.northbound(today)
        assert len(calls) == 2
        clock.now += 20
        assert await first.northbound(today) == 1
        assert await first.market_main(today) == -25.5
        assert len(calls) == 3


async def test_redis_outage_keeps_fetching_with_local_cache(monkeypatch, shared_clock):
    _, redis = shared_clock
    redis.available = False
    today = datetime.now(funds.SHANGHAI).date()
    calls = []

    def upstream(request):
        calls.append(request.url)
        return httpx.Response(200, json={"data": {"klines": [f"{today},0,1"]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        monkeypatch.setattr(funds, "http_client", lambda: http)
        client = funds.EastmoneyFundsClient()
        assert await asyncio.gather(client.market_main(today), client.market_main(today)) == [0, 0]
        assert len(calls) == 1


async def test_intraday_sample_is_not_frozen_as_closed_history(monkeypatch, shared_clock):
    clock, _ = shared_clock
    day = datetime.now(funds.SHANGHAI).date() - timedelta(days=1)
    close = datetime(day.year, day.month, day.day, 15, tzinfo=funds.SHANGHAI).timestamp()
    clock.now = close - 360
    calls = []

    def upstream(request):
        calls.append(request.url)
        return httpx.Response(200, json={"data": {"klines": [f"{day},{len(calls)},1"]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        monkeypatch.setattr(funds, "http_client", lambda: http)
        client = funds.EastmoneyFundsClient()
        assert await client.market_main(day) == 1
        clock.now = close + 60
        assert await client.market_main(day) == 2
        clock.now += 600
        assert await client.market_main(day) == 2
        assert len(calls) == 2


def test_retry_after_accepts_seconds_http_date_and_default():
    now = datetime(2026, 12, 3, 8, tzinfo=timezone.utc)
    assert funds._retry_after("45", now.timestamp()) == 45
    assert funds._retry_after(format_datetime(now + timedelta(seconds=80), usegmt=True), now.timestamp()) == 80
    assert funds._retry_after(None, now.timestamp()) == 600


@pytest.mark.member_main_flow
async def test_member_main_flow_batches_spaces_requests_and_caches(monkeypatch, shared_clock):
    clock, _ = shared_clock
    calls = []

    async def upstream(request):
        secids = request.url.params["secids"].split(",")
        calls.append((len(secids), clock.now))
        return httpx.Response(200, json={"data": {"diff": [
            {"f12": secid.split(".")[1], "f62": 1.5e8} for secid in secids
        ] + ["bad-row"]}})

    symbols = [f"sh6{i:05d}" for i in range(250)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        monkeypatch.setattr(funds, "http_client", lambda: http)
        client = funds.EastmoneyFundsClient()
        values = await client.stock_main_flow("members:ptA:20261204", symbols, final=False)
        assert len(values) == 250 and values["600000"] == 1.5e8
        assert [size for size, _ in calls] == [200, 50]  # 分批，每批 ≤200 只
        assert calls[1][1] - calls[0][1] >= 1  # 批与批之间也遵守 1 秒间隔
        assert await client.stock_main_flow("members:ptA:20261204", symbols, final=False) == values
        assert len(calls) == 2  # 5 分钟内复用缓存


@pytest.mark.member_main_flow
async def test_member_main_flow_respects_cooldown_and_keeps_last_data(monkeypatch, shared_clock):
    clock, _ = shared_clock
    status = {"code": 200}

    async def upstream(request):
        if status["code"] == 429:
            return httpx.Response(429, headers={"Retry-After": "600"})
        return httpx.Response(200, json={"data": {"diff": [{"f12": "600000", "f62": -2e7}]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        monkeypatch.setattr(funds, "http_client", lambda: http)
        client = funds.EastmoneyFundsClient()
        assert await client.stock_main_flow("members:ptA:d", ["sh600000"], final=False) == {"600000": -2e7}
        clock.now += funds.FRESH_SECONDS + 1
        status["code"] = 429
        # 限流：返回旧数据，并让所有资金请求进入冷却
        assert await client.stock_main_flow("members:ptA:d", ["sh600000"], final=False) == {"600000": -2e7}
        with pytest.raises(funds.EastmoneyFundsUnavailable):
            await client.stock_main_flow("members:ptB:d", ["sh600001"], final=False)
