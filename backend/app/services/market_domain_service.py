from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.core.config import settings

from app.services import market_cache
from app.services.market_data_sources import MarketDataSourceFactory
from app.services.market_data_sources.tencent import rank_plates_by_density
from app.services.market_data_sources.eastmoney_funds import eastmoney_funds
from app.services.market_filter import market_filter
from app.services import theme_activity, theme_heat
from app.services.market_data_sources.base import MarketPoolHistoryUnavailable, equity_symbol, merge_plate_fundflow
from app.services.market_strategy_service import MarketStrategyService
from app.services.trading_calendar_service import TradingCalendarService

logger = logging.getLogger("uvicorn")


class MarketDomainService:
    POOL_KINDS = ("zt", "zb", "dt")
    QUOTES_TTL_SECONDS = 20
    FUNDFLOW_INTRADAY_TTL_SECONDS = 3 * 60
    PLATE_FUNDFLOW_MAX_DAYS = 10
    PLATE_FUNDFLOW_TODAY_TTL_SECONDS = 3 * 60  # 拆分来源只刷新当日，单次一个上游请求
    # 股票池概念：个股所属板块很少变化，按股票缓存；排好的概念表按（池子, 日期, 股票集合）缓存
    POOL_CONCEPTS_TTL_SECONDS = 2 * 24 * 60 * 60
    MEMBERS_INTRADAY_TTL_SECONDS = 2 * 60
    PLATE_INDEX_INTRADAY_TTL_SECONDS = 5 * 60
    TRENDING_TTL_SECONDS = 15 * 60
    TRENDING_LIMIT = 10
    PLATE_HEAT_DAYS = 10
    PLATE_HEAT_INTRADAY_TTL_SECONDS = 2 * 60
    PLATE_HEAT_CLOSED_TTL_SECONDS = 24 * 60 * 60
    THS_PLATE_HOT_TTL_SECONDS = 5 * 60
    PAYOFF_SHORT_TTL_SECONDS = 2 * 60
    PAYOFF_DRAWDOWN_HISTORY_TTL_SECONDS = 7 * 24 * 60 * 60
    TURNOVER_TTL_SECONDS = 15
    POOL_FRESH_SECONDS = 20
    UNIVERSE_FRESH_SECONDS = 5 * 60
    SURGE_FRESH_SECONDS = 45
    TRADE_DAY_RETENTION_SECONDS = 7 * 24 * 60 * 60
    EMPTY_MARK_TTL_SECONDS = 60 * 60
    FAILED_REFRESH_RETRY_SECONDS = 30
    HOT_TTL_JITTER_RATIO = 0.1
    _freshness_locks: dict[str, asyncio.Lock] = {}
    _freshness_last_ok: dict[str, float] = {}

    @staticmethod
    def _normalize_day(value: str | None) -> str:
        return (value or "").replace("-", "").strip()

    @staticmethod
    def _is_after_close(now: datetime) -> bool:
        return now.weekday() >= 5 or (now.hour * 60 + now.minute) > 15 * 60 + 5

    @classmethod
    async def _is_closed_window(cls) -> bool:
        now = datetime.now(ZoneInfo(settings.APP_TIMEZONE))
        today = now.strftime("%Y%m%d")
        latest = await cls.latest_trading_day()
        return latest != today or cls._is_after_close(now)

    @classmethod
    async def _single_flight_freshness(cls, key: str, min_interval: float, fetch) -> None:
        now = time.time()
        if cls._freshness_last_ok.get(key, 0.0) + min_interval > now:
            return
        lock = cls._freshness_locks.setdefault(key, asyncio.Lock())
        if lock.locked():
            async with lock:
                return
        async with lock:
            if cls._freshness_last_ok.get(key, 0.0) + min_interval > time.time():
                return
            await fetch()
            cls._freshness_last_ok[key] = time.time()

    @classmethod
    def _ttl_with_jitter(cls, ttl_seconds: int, cache_key: str, enabled: bool = False) -> int:
        if not enabled or ttl_seconds <= 1:
            return ttl_seconds
        spread = max(1, int(ttl_seconds * cls.HOT_TTL_JITTER_RATIO))
        digest = hashlib.sha1(cache_key.encode("utf-8")).digest()
        offset = int.from_bytes(digest[:2], "big") % (spread * 2 + 1) - spread
        return max(1, ttl_seconds + offset)

    @staticmethod
    def _trade_day_items_from_payload(payload: Any) -> Any:
        if isinstance(payload, dict):
            items = payload.get("items")
            return items if items is not None else []
        if isinstance(payload, list):
            return payload
        return []

    @staticmethod
    def _trade_day_fetched_at(payload: Any) -> float:
        if isinstance(payload, dict):
            return float(payload.get("fetchedAtTs") or 0)
        return 0.0

    @staticmethod
    def _has_successful_snapshot(payload: Any) -> bool:
        if isinstance(payload, dict):
            # Older versions wrote failures as empty lists with a normal timestamp.
            return bool(payload.get("fetchSucceeded") or payload.get("items"))
        return isinstance(payload, list) and bool(payload)

    @classmethod
    def _pool_is_final(cls, day: str, payload: Any) -> bool:
        """快照是否在该交易日 15:00 之后取得（收盘数据，不再变化）。"""
        close = datetime.strptime(day, "%Y%m%d").replace(hour=15, tzinfo=ZoneInfo("Asia/Shanghai"))
        return cls._trade_day_fetched_at(payload) >= close.timestamp()

    @classmethod
    async def latest_trading_day(cls) -> str:
        calendar = await TradingCalendarService.get_trade_calendar()
        today = datetime.now(ZoneInfo(settings.APP_TIMEZONE)).strftime("%Y-%m-%d")
        for day in reversed(calendar):
            if day.isoformat() <= today:
                return day.isoformat().replace("-", "")
        return today.replace("-", "")

    @classmethod
    async def _cache_trade_day(cls) -> str:
        return await cls.latest_trading_day()

    @classmethod
    async def _fetch_and_store_pool(cls, kind: str, day: str, source_name: str, source) -> None:
        latest = await cls.latest_trading_day()
        items = await source.fetch_pool(
            kind,
            None if day == latest else f"{day[:4]}-{day[4:6]}-{day[6:8]}",
        )
        await market_cache.set_json(
            market_cache.source_key("pools", source_name, market_cache.pool_key(kind, day)),
            {"date": day, "fetchedAtTs": time.time(), "fetchSucceeded": True, "items": items or []},
        )

    @classmethod
    async def _get_trade_day_items(
        cls,
        *,
        cache_key: str,
        trade_day: str,
        label: str,
        refresh_seconds: int,
        fetch,
        freshness_key: str | None = None,
    ) -> Any:
        started_at = time.perf_counter()
        payload = await market_cache.get_json(cache_key)
        closed = await cls._is_closed_window()

        def log_hit() -> None:
            logger.info(
                "market.cache hit label=%s key=%s elapsed_ms=%.2f",
                label,
                cache_key,
                (time.perf_counter() - started_at) * 1000,
            )

        def log_refresh() -> None:
            logger.info(
                "market.cache refresh label=%s key=%s elapsed_ms=%.2f",
                label,
                cache_key,
                (time.perf_counter() - started_at) * 1000,
            )

        async def fetch_payload() -> dict[str, Any]:
            items = await fetch()
            return {"date": trade_day, "fetchedAtTs": time.time(), "fetchSucceeded": True, "items": items if items is not None else []}

        failed_at = payload.get("refreshFailedAtTs", 0) if isinstance(payload, dict) else 0
        if failed_at and time.time() - failed_at < cls.FAILED_REFRESH_RETRY_SECONDS:
            return cls._trade_day_items_from_payload(payload)

        if cls._has_successful_snapshot(payload) and not failed_at:
            # 收盘后只冻结收盘后取得的快照：开盘前或盘中取的（如 08:16 取到的其实是前一交易日的数）
            # 在收盘后第一次被请求时再刷新一次，否则会被当成当日收盘数据一直沿用
            if closed and cls._pool_is_final(trade_day, payload):
                log_hit()
                return cls._trade_day_items_from_payload(payload)
            fetched_at = cls._trade_day_fetched_at(payload)
            if not closed and time.time() - fetched_at < refresh_seconds:
                log_hit()
                return cls._trade_day_items_from_payload(payload)

        if payload is None:
            payload = await market_cache.cached_call(
                cache_key,
                cls.TRADE_DAY_RETENTION_SECONDS,
                fetch_payload,
            )
            log_refresh()
            return cls._trade_day_items_from_payload(payload)

        await cls._single_flight_freshness(
            freshness_key or label,
            refresh_seconds,
            lambda: market_cache.overwrite_json(
                cache_key,
                fetch_payload(),
                cls.TRADE_DAY_RETENTION_SECONDS,
            ),
        )
        refreshed = await market_cache.get_json(cache_key) or payload
        log_refresh()
        return cls._trade_day_items_from_payload(refreshed)

    @classmethod
    async def _trade_day_response(
        cls, *, dataset: str, source_name: str, cache_key: str,
        trade_day: str, fetch, empty=None,
    ) -> dict[str, Any]:
        """Expose degraded reads without replacing successful data with failure empties."""
        reason = None
        started_at = time.time()
        try:
            items = await fetch()
        except (httpx.HTTPError, RuntimeError, json.JSONDecodeError) as exc:
            # Cache outages and the strict SDK mode must remain explicit errors.
            if source_name == "tdxaidata" or isinstance(
                exc, (market_cache.MarketCacheUnavailable, MarketPoolHistoryUnavailable)
            ):
                raise
            logger.warning("market upstream unavailable dataset=%s source=%s", dataset, source_name, exc_info=True)
            reason = "上游数据刷新失败"
            payload = await market_cache.get_json(cache_key)
            items = cls._trade_day_items_from_payload(payload) if payload is not None else ([] if empty is None else empty)
            if isinstance(payload, dict) and cls._has_successful_snapshot(payload) and cls._trade_day_fetched_at(payload) < started_at:
                await market_cache.mark_refresh_failed(cache_key, payload, time.time())

        payload = await market_cache.get_json(cache_key)
        if payload is not None:
            items = cls._trade_day_items_from_payload(payload)
        elif reason:
            items = [] if empty is None else empty
        has_snapshot = cls._has_successful_snapshot(payload)
        if reason and has_snapshot and cls._trade_day_fetched_at(payload) >= started_at:
            # A concurrent request recovered while this one was failing.
            reason = None
        failed_at = payload.get("refreshFailedAtTs") if isinstance(payload, dict) else None
        degraded = reason is not None or failed_at is not None
        status = "stale" if has_snapshot else "unavailable"
        return {
            "items": items,
            "dataStatus": [{
                "key": cache_key, "dataset": dataset, "source": source_name,
                "state": status if degraded else "fresh",
                "tradeDate": trade_day,
                "lastSuccessAt": (cls._trade_day_fetched_at(payload) or None) if has_snapshot else None,
                "reason": (reason or "上游数据刷新失败") if degraded else None,
            }],
        }

    @classmethod
    async def _cached_dataset(cls, *, dataset: str, source_name: str, empty=None, **kwargs) -> dict[str, Any]:
        return await cls._trade_day_response(
            dataset=dataset, source_name=source_name, empty=empty,
            cache_key=kwargs["cache_key"], trade_day=kwargs["trade_day"],
            fetch=lambda: cls._get_trade_day_items(**kwargs),
        )

    @classmethod
    async def _ensure_pool_fresh(cls, kind: str, source_name: str, source) -> None:
        now = datetime.now(ZoneInfo(settings.APP_TIMEZONE))
        latest = await cls.latest_trading_day()
        key = market_cache.source_key("pools", source_name, market_cache.pool_key(kind, latest))
        payload = await market_cache.get_json(key)
        failed_at = payload.get("refreshFailedAtTs", 0) if payload is not None else 0
        if failed_at and time.time() - failed_at < cls.FAILED_REFRESH_RETRY_SECONDS:
            return
        if cls._has_successful_snapshot(payload) and not failed_at:
            after_close = cls._is_after_close(now)
            if source_name == "eastmoney":
                after_close = after_close or latest != now.strftime("%Y%m%d")
                if after_close and cls._pool_is_final(latest, payload):
                    return
            elif after_close:
                return
        if cls._has_successful_snapshot(payload) and not failed_at and (time.time() - payload.get("fetchedAtTs", 0)) < cls.POOL_FRESH_SECONDS:
            return
        await cls._single_flight_freshness(
            f"{source_name}:pool-{kind}",
            cls.POOL_FRESH_SECONDS,
            lambda: cls._fetch_and_store_pool(kind, latest, source_name, source),
        )

    @classmethod
    async def _ensure_pool_backfill(cls, kind: str, day: str, source_name: str, source) -> None:
        if day > await cls.latest_trading_day():
            return
        key = market_cache.source_key("pools", source_name, market_cache.pool_key(kind, day))
        stored = await market_cache.get_json(key)
        if stored is not None:
            if isinstance(stored, dict) and stored.get("historyUnavailable"):
                raise MarketPoolHistoryUnavailable(stored["historyUnavailable"])
            failed_at = stored.get("refreshFailedAtTs", 0) if isinstance(stored, dict) else 0
            if failed_at and time.time() - failed_at < cls.FAILED_REFRESH_RETRY_SECONDS:
                return
            if not failed_at and cls._has_successful_snapshot(stored) and (source_name != "eastmoney" or cls._pool_is_final(day, stored)):
                return
        try:
            items = await source.fetch_pool(kind, f"{day[:4]}-{day[4:6]}-{day[6:8]}")
        except MarketPoolHistoryUnavailable as exc:
            await market_cache.set_json(key, {"date": day, "historyUnavailable": str(exc), "fetchedAtTs": time.time()},
                                        ttl=cls.EMPTY_MARK_TTL_SECONDS)
            raise
        if items or source_name == "eastmoney":
            await market_cache.set_json(key, {"date": day, "fetchedAtTs": time.time(), "fetchSucceeded": True, "items": items})
        else:
            await market_cache.set_json(key, {"date": day, "fetchedAtTs": time.time(), "fetchSucceeded": True, "items": []}, ttl=cls.EMPTY_MARK_TTL_SECONDS)

    @classmethod
    async def _ensure_universe_fresh(cls, source_name: str, source) -> None:
        trade_day = await cls._cache_trade_day()
        key = market_cache.source_key("universe", source_name, market_cache.universe_key_for_day(trade_day))
        await cls._get_trade_day_items(
            cache_key=key,
            trade_day=trade_day,
            label="universe",
            refresh_seconds=cls.UNIVERSE_FRESH_SECONDS,
            fetch=source.fetch_universe,
            freshness_key=f"{source_name}:universe",
        )

    @classmethod
    async def _ensure_surge_fresh(cls, source_name: str, source) -> None:
        trade_day = await cls._cache_trade_day()
        key = market_cache.source_key("surge", source_name, market_cache.surge_key_for_day(trade_day))
        await cls._get_trade_day_items(
            cache_key=key,
            trade_day=trade_day,
            label="surge",
            refresh_seconds=cls.SURGE_FRESH_SECONDS,
            fetch=source.fetch_surge,
            freshness_key=f"{source_name}:surge",
        )

    @classmethod
    async def get_pool(cls, kind: str, date: str | None = None) -> dict[str, Any]:
        if kind not in cls.POOL_KINDS:
            raise ValueError(f"unknown pool kind: {kind}")

        latest = await cls.latest_trading_day()
        day = cls._normalize_day(date) or latest
        source_name, source = MarketDataSourceFactory.resolve("pools")
        key = market_cache.source_key("pools", source_name, market_cache.pool_key(kind, day))

        async def load():
            if day == latest:
                await cls._ensure_pool_fresh(kind, source_name, source)
            else:
                await cls._ensure_pool_backfill(kind, day, source_name, source)
            return cls._trade_day_items_from_payload(await market_cache.get_json(key))

        result = await cls._trade_day_response(
            dataset=f"pool_{kind}", source_name=source_name, cache_key=key,
            trade_day=day, fetch=load,
        )
        if result.get("items"):
            items = [item for item in result["items"] if market_filter().keep_stock(item)]
            result["items"] = await cls._attach_pool_concepts(kind, day, items, source_name) if items else []
        return {"date": day, **result}

    @classmethod
    async def _theme_activity(cls) -> "theme_activity.ThemeActivity | None":
        universe_source, source = MarketDataSourceFactory.resolve("universe")
        if not getattr(source, "supports_pool_concepts", False):
            return None
        try:
            return await theme_activity.get_activity(await cls._cache_trade_day(), universe_source, source)
        except Exception as exc:  # 活跃度只是过滤增强
            logger.warning("market.theme_activity unavailable error=%s", exc)
            return None

    @classmethod
    async def _attach_pool_concepts(
        cls, kind: str, day: str, items: list[dict[str, Any]], pools_source: str,
    ) -> list[dict[str, Any]]:
        """用板块目录来源的概念替换股票池自带的题材（东财只有行业），原行业保留在 reason。

        概念按当日池内密度排序（炸板、跌停池并上当日涨停池作参照）；某股票没有相关概念时
        保留原 concepts。补充失败不影响股票池本身。
        """
        universe_source, source = MarketDataSourceFactory.resolve("universe")
        if not getattr(source, "supports_pool_concepts", False):
            return items
        codes = [str(item.get("code") or "") for item in items]
        reference = set(codes)
        if kind != "zt":
            zt_payload = await market_cache.get_json(
                market_cache.source_key("pools", pools_source, market_cache.pool_key("zt", day))
            )
            reference |= {
                str(item.get("code") or "") for item in cls._trade_day_items_from_payload(zt_payload) or []
                if isinstance(item, dict) and market_filter().keep_stock(item)
            }
        symbols = {code: symbol for code in reference if (symbol := equity_symbol(code))}
        if not symbols:
            return items

        async def rank() -> dict[str, list[str]]:
            plates = await asyncio.gather(*(
                theme_activity.stock_plates(universe_source, source, symbol) for symbol in symbols.values()
            ))
            ranked = rank_plates_by_density(dict(zip(symbols.values(), plates)), await source.board_sizes())
            return {code: ranked[symbol] for code, symbol in symbols.items() if code in codes and ranked[symbol]}

        try:
            concepts = await market_cache.cached_call(
                market_cache.source_key(
                    "pool_concepts", universe_source, market_cache.pool_concepts_key(kind, day, list(reference)),
                ),
                cls.POOL_CONCEPTS_TTL_SECONDS,
                rank,
            )
        except Exception as exc:  # 概念只是标签增强，失败时保留原题材
            logger.warning("market.pool_concepts failed kind=%s day=%s error=%s", kind, day, exc)
            return items
        activity = await cls._theme_activity()
        # 有同花顺涨停原因的股票：只用所属板块里和原因对得上的；对不上就不贴题材（保留原行业），不拿池内共同板块硬凑
        reason_boards: dict[str, list[str]] = {}
        has_reasons: set[str] = set()
        if activity is not None:
            try:
                reasons = await theme_activity.limit_up_reasons(day, latest=day == await cls.latest_trading_day())
                wanted = set(codes)
                with_reasons = {
                    stock["code"]: stock.get("reasons") or [] for stock in reasons or []
                    if stock.get("code") in wanted and stock.get("code") in symbols
                }
                has_reasons = set(with_reasons)
                sizes = await source.board_sizes()
                owned = await asyncio.gather(*(
                    theme_activity.stock_plates(universe_source, source, symbols[code]) for code in with_reasons
                ))
                for code, plates in zip(with_reasons, owned):
                    boards = market_filter().relevant_plates([name for plate_id, name in plates if plate_id in sizes])
                    # 按原因先后逐个找板块：先所属板块，再全部板块里完全同名或历史关联的（腾讯成分股没跟上的情况）
                    if matched := activity.match_boards(with_reasons[code], boards):
                        reason_boards[code] = matched
            except Exception as exc:  # 同花顺不可用时只按池内密度排序
                has_reasons = set()
                logger.warning("market.pool_reasons failed day=%s error=%s", day, exc)

        def labels_of(code: str) -> list[str]:
            # 题材都是股票真实所属的板块。有同花顺原因：只用对得上的；没有原因（炸板、跌停池等）：按池内密度推断活跃概念
            if code in has_reasons:
                return reason_boards.get(code, [])
            return [
                name for name in market_filter().relevant_plates(concepts.get(code) or [])
                if activity is None or name in activity.active_names
            ]

        enriched = []
        for item in items:
            labels = labels_of(str(item.get("code") or ""))
            enriched.append({**item, "concepts": labels} if labels else item)
        return enriched

    @classmethod
    async def get_pools_batch(cls, dates: list[str], kinds: list[str] | None = None) -> dict[str, Any]:
        safe_kinds = kinds or list(cls.POOL_KINDS)
        unknown = [kind for kind in safe_kinds if kind not in cls.POOL_KINDS]
        if unknown:
            raise ValueError(f"unknown pool kind: {unknown[0]}")

        normalized_dates: list[str] = []
        seen_dates: set[str] = set()
        for raw in dates:
            day = cls._normalize_day(raw)
            if len(day) != 8 or day in seen_dates:
                continue
            seen_dates.add(day)
            normalized_dates.append(day)

        rows = await asyncio.gather(
            *(
                cls.get_pool(kind, day)
                for day in normalized_dates
                for kind in safe_kinds
            ),
            return_exceptions=True,
        )

        grouped: dict[str, dict[str, list[dict[str, Any]]]] = {
            kind: {}
            for kind in cls.POOL_KINDS
        }
        statuses = []
        for index, row in enumerate(rows):
            if isinstance(row, MarketPoolHistoryUnavailable):
                continue
            if isinstance(row, BaseException):
                raise row
            day = normalized_dates[index // len(safe_kinds)]
            kind = safe_kinds[index % len(safe_kinds)]
            grouped[kind][day] = row.get("items") or []
            statuses.extend(row.get("dataStatus") or [])

        return {
            "ztByDate": grouped["zt"],
            "zbByDate": grouped["zb"],
            "dtByDate": grouped["dt"],
            "dataStatus": statuses,
        }

    @classmethod
    async def get_universe(cls) -> dict[str, Any]:
        source_name, source = MarketDataSourceFactory.resolve("universe")
        trade_day = await cls._cache_trade_day()
        key = market_cache.source_key("universe", source_name, market_cache.universe_key_for_day(trade_day))

        async def load():
            await cls._ensure_universe_fresh(source_name, source)
            return cls._trade_day_items_from_payload(await market_cache.get_json(key))

        result = await cls._trade_day_response(
            dataset="universe", source_name=source_name, cache_key=key,
            trade_day=trade_day, fetch=load,
        )
        activity = await cls._theme_activity()
        result["items"] = [
            item for item in result.get("items") or []
            if not market_filter().is_excluded_plate(str(item.get("name") or ""))
            and (activity is None or item.get("code") in activity.active_codes)
        ]
        return {"date": trade_day, **result}

    @classmethod
    async def get_surge(cls) -> dict[str, Any]:
        source_name, source = MarketDataSourceFactory.resolve("surge")
        trade_day = await cls._cache_trade_day()
        key = market_cache.source_key("surge", source_name, market_cache.surge_key_for_day(trade_day))

        async def load():
            await cls._ensure_surge_fresh(source_name, source)
            return cls._trade_day_items_from_payload(await market_cache.get_json(key))

        result = await cls._trade_day_response(
            dataset="surge", source_name=source_name, cache_key=key,
            trade_day=trade_day, fetch=load,
        )
        activity = await cls._theme_activity()
        result["items"] = [
            {**item, "plates": [
                name for name in market_filter().relevant_plates(item["plates"])
                if activity is None or name in activity.active_names
            ]}
            if isinstance(item, dict) and isinstance(item.get("plates"), list) else item
            for item in result.get("items") or [] if market_filter().keep_stock(item)
        ]
        return {"date": trade_day, **result}

    @classmethod
    async def get_latest_context(cls) -> dict[str, Any]:
        latest_day = await cls.latest_trading_day()
        zt_result, zb_result, dt_result, surge_result, universe_result = await asyncio.gather(
            cls.get_pool("zt", latest_day),
            cls.get_pool("zb", latest_day),
            cls.get_pool("dt", latest_day),
            cls.get_surge(),
            cls.get_universe(),
        )
        latest_zt = zt_result.get("items") or []
        concept_index: dict[str, list[str]] = {}
        for item in latest_zt:
            code = str(item.get("code") or "").strip()
            concepts = item.get("concepts") or []
            if code and isinstance(concepts, list) and concepts:
                concept_index[code] = list(dict.fromkeys(str(name).strip() for name in concepts if str(name).strip()))

        return {
            "latestDay": latest_day,
            "pools": {
                "ztByDate": {latest_day: latest_zt},
                "zbByDate": {latest_day: zb_result.get("items") or []},
                "dtByDate": {latest_day: dt_result.get("items") or []},
            },
            "latestZt": latest_zt,
            "latestZb": zb_result.get("items") or [],
            "latestDt": dt_result.get("items") or [],
            "surge": surge_result.get("items") or [],
            "conceptIndex": concept_index,
            "baseUniverse": universe_result.get("items") or [],
            "trendUniverse": universe_result.get("items") or [],
            "dataStatus": [
                status for result in (zt_result, zb_result, dt_result, surge_result, universe_result)
                for status in result.get("dataStatus", [])
            ],
        }

    @staticmethod
    def _clean_csv(value: str) -> list[str]:
        return [item.strip() for item in value.split(",") if item.strip()]

    @staticmethod
    def _normalize_trending_items(items: Any) -> list[dict[str, Any]]:
        rows = items if isinstance(items, list) else []
        normalized: list[dict[str, Any]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            plate_id = item.get("plateId")
            normalized.append(
                {
                    **item,
                    "plateId": str(plate_id) if plate_id is not None else None,
                }
            )
        return normalized

    @classmethod
    async def _cached(
        cls,
        cache_key: str,
        ttl_seconds: int,
        fetch,
        label: str,
        jitter: bool = False,
    ) -> Any:
        started_at = time.perf_counter()
        hit = await market_cache.get_json(cache_key)
        if hit is not None:
            logger.info(
                "market.cache hit label=%s key=%s elapsed_ms=%.2f",
                label,
                cache_key,
                (time.perf_counter() - started_at) * 1000,
            )
            return hit
        payload = await market_cache.cached_call(
            cache_key,
            cls._ttl_with_jitter(ttl_seconds, cache_key, enabled=jitter),
            fetch,
        )
        logger.info(
            "market.cache refresh label=%s key=%s elapsed_ms=%.2f",
            label,
            cache_key,
            (time.perf_counter() - started_at) * 1000,
        )
        return payload

    @classmethod
    async def get_quotes(cls, symbols: str) -> dict[str, Any]:
        codes = cls._clean_csv(symbols)
        if not codes:
            return {"items": {}}
        source_name, source = MarketDataSourceFactory.resolve("quotes")
        trade_day = await cls._cache_trade_day()
        cache_key = market_cache.source_key("quotes", source_name, market_cache.quotes_key(codes, trade_day))
        items = await cls._cached(
            cache_key,
            cls.QUOTES_TTL_SECONDS,
            lambda: source.fetch_quotes(codes),
            "quotes",
            jitter=True,
        )
        return {"items": items}

    @classmethod
    async def get_trending(cls) -> dict[str, Any]:
        source_name, source = MarketDataSourceFactory.resolve("trending")
        trade_day = await cls._cache_trade_day()
        cache_key = market_cache.source_key("trending", source_name, market_cache.trending_key(trade_day))
        result = await cls._cached_dataset(
            dataset="trending", source_name=source_name,
            cache_key=cache_key,
            trade_day=trade_day,
            label="trending",
            refresh_seconds=cls.TRENDING_TTL_SECONDS,
            fetch=source.fetch_trending,
            freshness_key=f"{source_name}:trending",
        )
        activity = await cls._theme_activity()
        items = [
            item for item in cls._normalize_trending_items(result["items"])
            if not market_filter().is_excluded_plate(str(item.get("name") or ""))
            and (activity is None or item.get("plateId") in activity.active_codes or item.get("name") in activity.active_names)
        ][:cls.TRENDING_LIMIT]  # 来源多给候选，先过滤再取前 N
        return {**result, "items": items}

    @classmethod
    async def get_plate_members(cls, plate_id: str) -> dict[str, Any]:
        source_name, source = MarketDataSourceFactory.resolve("members")
        trade_day = await cls._cache_trade_day()
        cache_key = market_cache.source_key("members", source_name, market_cache.members_key(plate_id, trade_day))
        result = await cls._cached_dataset(
            dataset="members", source_name=source_name,
            cache_key=cache_key,
            trade_day=trade_day,
            label="members",
            refresh_seconds=cls.MEMBERS_INTRADAY_TTL_SECONDS,
            fetch=lambda: source.fetch_members(plate_id),
            freshness_key=f"{source_name}:members:{plate_id}",
        )
        items = [item for item in result.get("items") or [] if market_filter().keep_stock(item)]
        if any(item.get("netFlow") is None for item in items):
            items = await cls._attach_member_main_flow(plate_id, trade_day, items)
        return {**result, "items": items}

    @classmethod
    async def _attach_member_main_flow(cls, plate_id: str, trade_day: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """成分股来源不带个股主力资金时（腾讯），用东方财富批量接口补当日主力净流入（亿元）。

        只在打开板块详情时随成分股请求触发；东财请求走 eastmoney_funds 的共享限频（≥1 秒间隔、429 冷却），
        同一板块盘中 5 分钟内只取一次，收盘后取到即不再刷新。失败时保留 null，不影响成分股本身。
        """
        symbols = [symbol for item in items if (symbol := equity_symbol(str(item.get("code") or "")))]
        if not symbols:
            return items
        try:
            flows = await eastmoney_funds.stock_main_flow(
                f"members:{plate_id}:{trade_day}", symbols, final=await cls._is_closed_window(),
            )
        except Exception as exc:
            logger.warning("market.member_main_flow unavailable plate=%s error=%s", plate_id, exc)
            return items
        return [
            {**item, "netFlow": flows[code] / 1e8}
            if item.get("netFlow") is None and (code := str(item.get("code") or "")) in flows else item
            for item in items
        ]

    @classmethod
    async def get_plate_fundflow(cls, plate_id: str, days: int) -> dict[str, Any]:
        safe_days = max(1, min(int(days), cls.PLATE_FUNDFLOW_MAX_DAYS))
        source_name, source = MarketDataSourceFactory.resolve("plate_fundflow")
        trade_day = await cls._cache_trade_day()
        cache_key = market_cache.source_key(
            "plate_fundflow", source_name, market_cache.plate_fundflow_key(plate_id, safe_days, trade_day)
        )
        if getattr(source, "supports_split_plate_fundflow", False):
            # 历史（截至前一交易日）日内不变：按交易日缓存，每板块每天只拉一次；
            # 外层快照只按短 TTL 刷新当日，每次刷新仅一次上游请求。
            history_key = market_cache.source_key(
                "plate_fundflow", source_name,
                market_cache.plate_fundflow_history_key(plate_id, safe_days, trade_day),
            )

            async def fetch() -> list[dict[str, Any]]:
                history, today = await asyncio.gather(
                    market_cache.cached_call(
                        history_key, cls.TRADE_DAY_RETENTION_SECONDS,
                        lambda: source.fetch_plate_fundflow_history(plate_id, safe_days),
                    ),
                    source.fetch_plate_fundflow_today(plate_id),
                )
                return merge_plate_fundflow(history, today, safe_days)

            refresh_seconds = cls.PLATE_FUNDFLOW_TODAY_TTL_SECONDS
        else:
            def fetch():
                return source.fetch_plate_fundflow(plate_id, safe_days)

            refresh_seconds = cls.FUNDFLOW_INTRADAY_TTL_SECONDS
        return await cls._cached_dataset(
            dataset="plate_fundflow", source_name=source_name,
            cache_key=cache_key,
            trade_day=trade_day,
            label="plate_fundflow",
            refresh_seconds=refresh_seconds,
            fetch=fetch,
            freshness_key=f"{source_name}:plate_fundflow:{plate_id}:{safe_days}",
        )

    @classmethod
    async def get_plate_heat(cls, plate_ids: list[str] | None = None) -> dict[str, Any]:
        """各板块近 PLATE_HEAT_DAYS 个交易日的涨停家数、集中度与题材状态（见 theme_heat）。

        每个交易日的状态都用它之前 LEVEL_DAYS 天的集中度计算，所以要取 PLATE_HEAT_DAYS + LEVEL_DAYS - 1 天的涨停数据。
        当日尚无涨停（开盘前）时不计入当日，避免把空数据当成全市场冷却。
        """
        source_name, source = MarketDataSourceFactory.resolve("universe")
        empty = {"date": None, "intraday": False, "dates": [], "totals": [], "items": []}
        if not getattr(source, "supports_pool_concepts", False):
            return empty
        latest = await cls.latest_trading_day()
        closed = await cls._is_closed_window()

        async def compute() -> dict[str, Any]:
            end = datetime.strptime(latest, "%Y%m%d").date()
            span = cls.PLATE_HEAT_DAYS + theme_heat.LEVEL_DAYS - 1
            days = [d.strftime("%Y%m%d") for d in await TradingCalendarService.recent_trading_days(span, end)]
            gate = asyncio.Semaphore(3)

            async def counts_of(day: str) -> dict[str, Any]:
                async with gate:
                    return await theme_heat.plate_limit_up_counts(
                        day, source_name, source, latest=day == latest and not closed,
                    )

            per_day = await asyncio.gather(*(counts_of(day) for day in days))
            if per_day and per_day[-1]["total"] == 0:
                days, per_day = days[:-1], per_day[:-1]
            sizes = await source.board_sizes()
            shown = days[-cls.PLATE_HEAT_DAYS:]
            items = []
            for code, size in sizes.items():
                counts = [day["counts"].get(code, 0) for day in per_day]
                if not any(counts):
                    continue
                series = [theme_heat.concentration(n, size, day["total"]) for n, day in zip(counts, per_day)]
                states = [
                    (theme_heat.classify(series[: index + 1]) or {}).get("state")
                    for index in range(len(series) - len(shown), len(series))
                ]
                latest_state = theme_heat.classify(series) or {}
                items.append({
                    "plateId": code,
                    "size": size,
                    "counts": counts[-len(shown):],
                    "concentration": [round(value, 3) for value in series[-len(shown):]],
                    "states": states,
                    "state": latest_state.get("state"),
                    "level": round(latest_state["level"], 3) if latest_state else None,
                    "recent": round(latest_state["recent"], 3) if latest_state else None,
                    "prior": round(latest_state["prior"], 3) if latest_state else None,
                })
            return {
                "date": shown[-1] if shown else None,
                "intraday": bool(shown) and shown[-1] == latest and not closed,
                "dates": shown,
                "totals": [day["total"] for day in per_day][-len(shown):],
                "items": items,
            }

        try:
            payload = await market_cache.cached_call(
                market_cache.source_key("plate_heat", source_name, f"market:plate-heat:v1:{latest}:{int(closed)}"),
                cls.PLATE_HEAT_CLOSED_TTL_SECONDS if closed else cls.PLATE_HEAT_INTRADAY_TTL_SECONDS,
                compute,
            )
        except Exception as exc:  # 同花顺或个股板块不可用：趋势视角显示无数据，不影响其他面板
            logger.warning("market.plate_heat failed day=%s error=%s", latest, exc)
            return empty
        if plate_ids:
            wanted = set(plate_ids)
            payload = {**payload, "items": [item for item in payload["items"] if item["plateId"] in wanted]}
        return payload

    @classmethod
    async def get_ths_plate_hot(cls) -> dict[str, Any]:
        """同花顺概念热榜（前 20），并对应到板块目录（腾讯概念）。

        对应顺序：同名（忽略括号注释、斜杠与「概念」后缀）→ 两边名称里括号或斜杠分出的别名
        （如「共封装光学(CPO)」与「共封装光模块(CPO）」都是 CPO，「东数西算(算力)」与「东数西算/算力」）
        → 第二层活跃度按涨停股成分覆盖率学到的关联（如「量子科技」→ 量子通信）。都对不上时 plateId 为 null，不猜。
        """
        trade_day = await cls._cache_trade_day()
        try:
            hot = await market_cache.cached_call(
                market_cache.source_key("ths_plate_hot", "ths", f"market:ths-plate-hot:{trade_day}"),
                cls.THS_PLATE_HOT_TTL_SECONDS,
                theme_activity.ths_source().fetch_plate_hot,
            )
        except Exception as exc:  # 热度只是打分的一项，失败时该项按缺失处理
            logger.warning("market.ths_plate_hot failed error=%s", exc)
            return {"date": trade_day, "items": []}
        source_name, source = MarketDataSourceFactory.resolve("universe")
        code_by_name: dict[str, str] = {}
        code_by_key: dict[str, str] = {}

        def aliases(name: str) -> list[str]:
            parts = re.findall(r"[（(]([^）)]+)[）)]", name) + re.sub(r"[（(][^）)]*[）)]", "", name).split("/")
            return [key for part in parts if len(key := theme_activity.theme_key(part)) >= 2]

        try:
            boards = await source.fetch_universe()
            for board in boards:
                code_by_name[board["name"]] = board["code"]
                code_by_key.setdefault(theme_activity.theme_key(board["name"]), board["code"])
            for board in boards:  # 别名优先级低于完整名称
                for key in aliases(board["name"]):
                    code_by_key.setdefault(key, board["code"])
        except Exception as exc:
            logger.warning("market.ths_plate_hot universe failed error=%s", exc)
        activity = await cls._theme_activity()

        def plate_of(name: str) -> str | None:
            for key in [theme_activity.theme_key(name), *aliases(name)]:
                if key and key in code_by_key:
                    return code_by_key[key]
            linked = activity.board_for(name) if activity is not None else None
            return code_by_name.get(linked) if linked else None

        return {"date": trade_day, "items": [{**item, "plateId": plate_of(item["name"])} for item in hot]}

    @classmethod
    async def get_plate_index(cls, plate_id: str, count: int) -> dict[str, Any]:
        safe_count = max(1, min(int(count), 60))
        source_name, source = MarketDataSourceFactory.resolve("plate_index")
        trade_day = await cls._cache_trade_day()
        cache_key = market_cache.source_key(
            "plate_index", source_name, market_cache.plate_index_key(plate_id, safe_count, trade_day)
        )
        return await cls._cached_dataset(
            dataset="plate_index", source_name=source_name,
            cache_key=cache_key,
            trade_day=trade_day,
            label="plate_index",
            refresh_seconds=cls.PLATE_INDEX_INTRADAY_TTL_SECONDS,
            fetch=lambda: source.fetch_plate_index(plate_id, safe_count),
            freshness_key=f"{source_name}:plate_index:{plate_id}:{safe_count}",
        )

    @classmethod
    async def get_payoff(cls, kind: str, date: str | None = None) -> dict[str, Any]:
        dataset = {
            "strong": "payoff_strong",
            "hot": "payoff_hot",
            "bigface": "payoff_drawdown",
            "drawdown": "payoff_drawdown",
        }.get(kind)
        if dataset is None:
            raise ValueError(f"unknown payoff kind: {kind}")
        source_name, source = MarketDataSourceFactory.resolve(dataset)
        if source_name == 'tdxaidata' and kind == 'hot':
            # Reject disabled scans before even reading calendar or cached ranking data.
            await source.fetch_payoff('hot', date)
        latest = await cls._cache_trade_day()
        normalized_date = cls._normalize_day(date) or latest
        cache_key = market_cache.source_key(dataset, source_name, market_cache.payoff_key(kind, normalized_date))
        if normalized_date != latest:
            async def fetch_history_payload() -> dict[str, Any]:
                items = await source.fetch_payoff(kind, normalized_date)
                return {"date": normalized_date, "fetchedAtTs": time.time(), "items": items or []}

            payload = await cls._cached(
                cache_key,
                cls.PAYOFF_DRAWDOWN_HISTORY_TTL_SECONDS,
                fetch_history_payload,
                f"payoff:{kind}",
            )
            items = cls._trade_day_items_from_payload(payload)
        else:
            items = await cls._get_trade_day_items(
                cache_key=cache_key,
                trade_day=latest,
                label=f"payoff:{kind}",
                refresh_seconds=cls.PAYOFF_SHORT_TTL_SECONDS,
                fetch=lambda: source.fetch_payoff(kind, normalized_date),
                freshness_key=f"{source_name}:payoff:{kind}",
            )
        return {"items": [item for item in items or [] if market_filter().keep_stock(item)]}

    @classmethod
    async def get_turnover(cls) -> dict[str, Any]:
        source_name, source = MarketDataSourceFactory.resolve("turnover")
        trade_day = await cls._cache_trade_day()
        return await cls._cached(
            market_cache.source_key("turnover", source_name, market_cache.turnover_key(trade_day)),
            cls.TURNOVER_TTL_SECONDS,
            source.fetch_turnover,
            "turnover",
            jitter=True,
        )

    @classmethod
    async def get_strategy(cls) -> dict[str, Any]:
        return await MarketStrategyService.get_strategy()

    @classmethod
    async def set_strategy(cls, private_section: dict[str, Any], version: str | None = None) -> dict[str, Any]:
        return await MarketStrategyService.set_strategy(private_section, version)
