"""Limits the existing Eastmoney funding requests without changing their data source."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import date, datetime, time as day_time
from email.utils import parsedate_to_datetime
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx
from redis.exceptions import RedisError

from app.services.market_data_sources.base import http_client
from app.services.redis_service import get_async_redis_client


logger = logging.getLogger("uvicorn")
SHANGHAI = ZoneInfo("Asia/Shanghai")
PREFIX = "market:source:fundflow:eastmoney:"
FRESH_SECONDS = 300
RETENTION_SECONDS = 7 * 86400
DEFAULT_COOLDOWN = 600
MAIN_FLOW_URL = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
NORTHBOUND_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
# 个股实时主力净流入（批量）：一次请求可带多只股票。push2 对频繁请求会封 IP，所以和上面的资金请求共用同一套
# 跨 worker 排队、≥1 秒间隔、429 冷却与失败退避，并按板块缓存 FRESH_SECONDS
STOCK_FLOW_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
STOCK_FLOW_BATCH = 200
BROWSER_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                 "(KHTML, like Gecko) Chrome/81.0.4044.138 Safari/537.36"}


class EastmoneyFundsUnavailable(RuntimeError):
    pass


def _retry_after(value: str | None, now: float) -> int:
    if value:
        if value.strip().isdigit():
            return max(1, int(value))
        try:
            return max(1, math.ceil(parsedate_to_datetime(value).timestamp() - now))
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    return DEFAULT_COOLDOWN


def _amount(value) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


class EastmoneyFundsClient:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._local: OrderedDict[str, tuple[float, str]] = OrderedDict()

    async def _read(self, redis, key: str) -> str | None:
        if redis is not None:
            try:
                hit = await redis.get(PREFIX + key)
                if hit is not None:
                    return hit
            except RedisError:
                pass
        local = self._local.get(key)
        return local[1] if local and local[0] > time.time() else None

    async def _write(self, redis, key: str, value: str, ttl: int) -> None:
        self._local[key] = (time.time() + ttl, value)
        self._local.move_to_end(key)
        if len(self._local) > 256:
            self._local.popitem(last=False)
        if redis is not None:
            try:
                await redis.set(PREFIX + key, value, ex=ttl)
            except RedisError:
                logger.warning("东方财富资金缓存写入失败 key=%s", key)

    @asynccontextmanager
    async def _slot(self, redis):
        async with self._lock:
            lease = redis.lock(PREFIX + "lock", timeout=20, blocking_timeout=8)
            try:
                acquired = await lease.acquire()
            except RedisError:
                logger.warning("东方财富资金共享锁不可用，使用进程内限频")
                yield None
                return
            if not acquired:
                raise EastmoneyFundsUnavailable("东方财富资金请求排队超时")
            try:
                yield redis
            finally:
                try:
                    await lease.release()
                except RedisError:
                    logger.warning("东方财富资金共享锁释放失败")

    async def _cached_value(self, key: str, day: date, fetch: Callable[[], Awaitable[dict[str, float]]]) -> float | None:
        redis = get_async_redis_client()
        date_key = day.isoformat()
        historical = day < datetime.now(SHANGHAI).date()
        close = datetime.combine(day, day_time(15), SHANGHAI).timestamp()

        async def read(client) -> dict:
            value = await self._read(client, key)
            return json.loads(value) if value else {}

        def current(entry: dict) -> bool:
            return bool(entry) and (
                time.time() - entry["time"] < FRESH_SECONDS
                or (historical and entry["time"] >= close and date_key in entry["values"])
            )

        cached = await read(redis)
        if current(cached):
            return cached["values"].get(date_key)
        try:
            async with self._slot(redis) as client:
                cached = await read(client) or cached
                if current(cached):
                    return cached["values"].get(date_key)
                if await self._read(client, "cooldown") or await self._read(client, f"attempt:{key}"):
                    raise EastmoneyFundsUnavailable("东方财富资金请求正在冷却")

                await self._write(client, f"attempt:{key}", "1", FRESH_SECONDS)
                values = await self._spaced(client, fetch)
                await self._write(client, key, json.dumps({"time": time.time(), "values": values}), RETENTION_SECONDS)
                return values.get(date_key)
        except (EastmoneyFundsUnavailable, httpx.HTTPError, TimeoutError, ValueError) as exc:
            if date_key in cached.get("values", {}):
                logger.warning("东方财富资金使用最近缓存 date=%s reason=%s", day, exc)
                return cached["values"][date_key]
            raise

    async def _spaced(self, client, fetch: Callable[[], Awaitable]):
        """单次上游请求：与上一次（任何 worker）至少间隔 1 秒；429 时全体冷却。须在 _slot 内调用。"""
        last_request = float(await self._read(client, "last_request") or 0)
        delay = last_request + 1 - time.time()
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            return await fetch()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                seconds = _retry_after(exc.response.headers.get("Retry-After"), time.time())
                await self._write(client, "cooldown", "1", seconds)
                logger.warning("东方财富资金请求限流，冷却 %s 秒", seconds)
            raise
        finally:
            await self._write(client, "last_request", str(time.time()), 2)

    async def stock_main_flow(self, key: str, symbols: list[str], *, final: bool) -> dict[str, float]:
        """一组股票（sh600000 格式）的当日主力净流入（元），按 key 缓存。

        盘中 FRESH_SECONDS 内复用；final=True（已收盘）取到的数据不再刷新。冷却、排队超时或失败时，
        有旧数据就返回旧数据，否则抛出 EastmoneyFundsUnavailable 或 HTTP 错误，由调用方降级。
        """
        redis = get_async_redis_client()

        async def read(client) -> dict:
            value = await self._read(client, key)
            return json.loads(value) if value else {}

        def current(entry: dict) -> bool:
            return bool(entry) and (bool(entry.get("final")) or time.time() - entry["time"] < FRESH_SECONDS)

        cached = await read(redis)
        if current(cached):
            return cached["values"]
        secids = [f"{'1' if s.startswith('sh') else '0'}.{s[2:]}" for s in symbols if s[:2] in ("sh", "sz", "bj")]
        try:
            async with self._slot(redis) as client:
                cached = await read(client) or cached
                if current(cached):
                    return cached["values"]
                if await self._read(client, "cooldown") or await self._read(client, f"attempt:{key}"):
                    raise EastmoneyFundsUnavailable("东方财富资金请求正在冷却")
                await self._write(client, f"attempt:{key}", "1", FRESH_SECONDS)
                values: dict[str, float] = {}
                for offset in range(0, len(secids), STOCK_FLOW_BATCH):
                    batch = secids[offset:offset + STOCK_FLOW_BATCH]
                    payload = await self._spaced(client, lambda batch=batch: self._get_json(STOCK_FLOW_URL, {
                        "fltt": "2", "secids": ",".join(batch), "fields": "f12,f62",
                        "ut": "b2884a393a59ad64002292a3e90d46a5",
                    }, headers=BROWSER_HEADERS))
                    rows = (payload.get("data") or {}).get("diff") if isinstance(payload.get("data"), dict) else None
                    if not isinstance(rows, list):
                        raise EastmoneyFundsUnavailable("东方财富个股资金响应异常")
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        code, net = str(row.get("f12") or ""), _amount(row.get("f62"))
                        if len(code) == 6 and net is not None:
                            values[code] = net
                await self._write(client, key, json.dumps({"time": time.time(), "final": final, "values": values}), RETENTION_SECONDS)
                return values
        except (EastmoneyFundsUnavailable, httpx.HTTPError, TimeoutError, ValueError) as exc:
            if cached.get("values"):
                logger.warning("东方财富个股资金使用最近缓存 key=%s reason=%s", key, exc)
                return cached["values"]
            raise

    @staticmethod
    async def _get_json(url: str, params: dict[str, str], *, headers: dict[str, str] | None = None) -> dict:
        async with asyncio.timeout(8):
            response = await http_client().get(url, params=params, headers=headers, timeout=6)
            response.raise_for_status()
            payload = response.json()
        if not isinstance(payload, dict):
            raise EastmoneyFundsUnavailable("东方财富资金响应格式异常")
        return payload

    async def market_main(self, day: date) -> float | None:
        async def fetch() -> dict[str, float]:
            payload = await self._get_json(MAIN_FLOW_URL, {
                "lmt": "0", "klt": "101", "secid": "1.000001", "secid2": "0.399001",
                "fields1": "f1,f2,f3,f7", "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
                "ut": "b2884a393a59ad64002292a3e90d46a5", "_": str(int(time.time() * 1000)),
            }, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                     "(KHTML, like Gecko) Chrome/81.0.4044.138 Safari/537.36"})
            data = payload.get("data")
            rows = data.get("klines") if isinstance(data, dict) else None
            if not isinstance(rows, list) or not rows:
                raise EastmoneyFundsUnavailable("东方财富缺少大盘资金历史")
            result = {}
            for row in rows:
                if isinstance(row, str):
                    fields = row.split(",", 2)
                    if len(fields) >= 2 and (value := _amount(fields[1])) is not None:
                        result[fields[0]] = value
            if not result:
                raise EastmoneyFundsUnavailable("东方财富大盘资金历史缺少有效净额")
            return result

        return await self._cached_value("market_main", day, fetch)

    async def northbound(self, day: date) -> float | None:
        async def fetch() -> dict[str, float]:
            payload = await self._get_json(NORTHBOUND_URL, {
                "sortColumns": "TRADE_DATE", "sortTypes": "-1", "pageSize": "1000", "pageNumber": "1",
                "reportName": "RPT_MUTUAL_DEAL_HISTORY", "columns": "ALL", "source": "WEB", "client": "WEB",
                "filter": f'(MUTUAL_TYPE="005")(TRADE_DATE=\'{day.isoformat()}\')',
            })
            data = payload.get("result")
            if payload.get("success") is False and not data and payload.get("code") in {9501, 9201}:
                if "没有相关数据" in str(payload.get("message", "")):
                    return {}
            rows = data.get("data") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise EastmoneyFundsUnavailable("东方财富缺少北向资金历史")
            result = {}
            for row in rows:
                if not isinstance(row, dict) or str(row.get("TRADE_DATE", ""))[:10] != day.isoformat():
                    continue
                net = _amount(row.get("NET_DEAL_AMT"))
                accumulated = _amount(row.get("ACCUM_DEAL_AMT"))
                # Preserve the existing AKShare units and zero-value fallback.
                result[day.isoformat()] = (accumulated or 0) / 1_000_000 if net == 0 else (net or 0) / 100
            return result

        return await self._cached_value(f"northbound:{day.isoformat()}", day, fetch)


eastmoney_funds = EastmoneyFundsClient()
