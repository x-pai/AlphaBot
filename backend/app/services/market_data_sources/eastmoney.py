"""Eastmoney daily pools and strong stocks, with reuse of the sentiment archive."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

import httpx

from app.services.market_data_sources.base import (
    MarketDataSourceBase, MarketPoolHistoryUnavailable, MarketUpstreamUnavailable,
    finite_number, http_client,
)
from app.services.trading_calendar_service import TradingCalendarService


SHANGHAI = ZoneInfo("Asia/Shanghai")
POOL_TYPES = {
    "zt": ("getTopicZTPool", "zt", "fbt:asc"),
    "zb": ("getTopicZBPool", "zbgc", "fbt:asc"),
    "dt": ("getTopicDTPool", "dt", "fund:asc"),
    "strong": ("getTopicQSPool", "strong", "zdp:desc"),
}
ARCHIVE_FIELDS = {
    "c": "代码", "n": "名称", "fbt": "首次封板时间", "lbt": "最后封板时间", "p": "最新价",
    "hybk": "所属行业", "lbc": "连板数", "fund": "封板资金", "hs": "换手率",
    "zbc": "炸板次数", "zdp": "涨跌幅", "zttj": "涨停统计",
}


def _seal_time(day: date, value) -> datetime | None:
    raw = str(value or "").strip().replace(":", "").zfill(6)
    if raw == "000000":
        return None
    try:
        return datetime.combine(day, datetime.strptime(raw, "%H%M%S").time(), SHANGHAI)
    except ValueError:
        return None


def _integer(value) -> int | None:
    number = finite_number(value)
    return int(number) if number is not None and number >= 0 else None


class EastmoneyMarketDataSource(MarketDataSourceBase):
    SUPPORTED_DATASETS = frozenset({"pools", "payoff_strong"})

    def __init__(self) -> None:
        self._requests = asyncio.Semaphore(3)

    @staticmethod
    def _archived_pool(day: date, pool_type: str) -> list[dict] | None:
        from app.db.session import SessionLocal
        from app.models.sentiment import SentimentPoolRaw, SentimentSyncStatus

        with SessionLocal() as db:
            status = db.query(SentimentSyncStatus).filter_by(trade_date=day, pool_type=pool_type, status="success").first()
            close = datetime.combine(day, time(15), SHANGHAI)
            if status is None or status.updated_at.replace(tzinfo=timezone.utc) < close:
                return None
            records = db.query(SentimentPoolRaw).filter_by(trade_date=day, pool_type=pool_type).all()
            if not records:
                return None
            result = []
            for record in records:
                payload = json.loads(record.payload_json)
                row = {key: payload.get(name) for key, name in ARCHIVE_FIELDS.items()}
                price = finite_number(row["p"])
                row["p"] = price * 1000 if price is not None else None
                result.append(row)
            return result

    async def _pool_rows(self, kind: str, day_text: str | None) -> tuple[date, list[dict]]:
        latest = await TradingCalendarService.latest_trading_day()
        if latest is None:
            raise MarketUpstreamUnavailable("交易日历不可用，无法查询东方财富股票池")
        day = datetime.strptime(day_text.replace("-", ""), "%Y%m%d").date() if day_text else latest
        endpoint, pool_type, sort = POOL_TYPES[kind]
        historical = day < latest
        if historical or datetime.now(SHANGHAI) >= datetime.combine(day, time(15), SHANGHAI):
            archived = await asyncio.to_thread(self._archived_pool, day, pool_type)
            if archived is not None:
                return day, archived

        try:
            async with self._requests:
                response = await http_client().get(f"https://push2ex.eastmoney.com/{endpoint}", params={
                    "ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": "wz.ztzt", "Pageindex": 0,
                    "pagesize": 10_000, "sort": sort, "date": day.strftime("%Y%m%d"),
                }, timeout=8)
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise MarketUpstreamUnavailable(f"东方财富 {day} 股票池请求失败（{type(exc).__name__}）") from exc

        if not isinstance(payload, dict) or payload.get("rc") != 0 or "data" not in payload:
            raise MarketUpstreamUnavailable(f"东方财富 {day} 股票池响应异常")
        data = payload["data"]
        missing_error = MarketPoolHistoryUnavailable if historical else MarketUpstreamUnavailable
        if data is None or (isinstance(data, dict) and data.get("pool") == [] and data.get("tc") == 0):
            # Historical queries can carry the newest qdate even when the requested pool is missing.
            if isinstance(data, dict) and str(data.get("qdate")) == day.strftime("%Y%m%d"):
                return day, []
            raise missing_error(f"东方财富缺少 {day} 的 {kind} 股票池记录")
        rows = data.get("pool") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not rows or data.get("tc") != len(rows):
            raise missing_error(f"东方财富 {day} 的 {kind} 股票池记录不完整")

        by_code = {}
        for row in rows:
            code = row.get("c") if isinstance(row, dict) else None
            if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdecimal() or code == "000000":
                raise missing_error(f"东方财富 {day} 的 {kind} 股票池股票代码异常")
            if code in by_code and by_code[code] != row:
                raise missing_error(f"东方财富 {day} 的 {kind} 股票池存在冲突记录（{code}）")
            by_code[code] = row
        return day, list(by_code.values())

    async def fetch_pool(self, kind: str, date: str | None = None) -> list[dict]:
        day, rows = await self._pool_rows(kind, date)
        result = []
        for row in rows:
            first = _seal_time(day, row.get("fbt"))
            last = _seal_time(day, row.get("lbt"))
            industry = str(row.get("hybk") or "").strip()
            price = finite_number(row.get("p"))
            result.append({
                "code": row["c"], "name": str(row.get("n") or ""), "type": kind,
                "reason": industry or "其他", "concepts": [industry] if industry else None,
                "lbc": _integer(row.get("lbc")) if kind == "zt" else 0,
                "time": first.hour * 60 + first.minute if first else None,
                "fund": _integer(row.get("fund")), "price": price / 1000 if price is not None else None,
                "turnoverRate": finite_number(row.get("hs")), "zbc": _integer(row.get("zbc")),
                "lastSealTs": int(last.timestamp()) if last else None,
            })
        return result

    async def fetch_payoff(self, kind: str, date: str | None = None) -> list[dict]:
        if kind != "strong":
            raise ValueError(f"东方财富强势股不支持榜单类型 {kind}")
        _, rows = await self._pool_rows(kind, date)
        result = []
        for row in rows:
            name = str(row.get("n") or "").strip()
            if not name or "ST" in name.upper():
                continue
            stats = row.get("zttj")
            if isinstance(stats, dict):
                days, boards = _integer(stats.get("days")), _integer(stats.get("ct"))
            elif isinstance(stats, str) and "/" in stats:
                days_text, boards_text = stats.split("/", 1)
                days, boards = _integer(days_text), _integer(boards_text)
            else:
                days, boards = None, None
            result.append({"name": name, "change": finite_number(row.get("zdp")),
                           "plate": str(row.get("hybk") or ""), "days": days, "boards": boards})
        return result
