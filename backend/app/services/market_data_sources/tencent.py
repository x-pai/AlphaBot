"""Tencent quotations and sector data using the existing market domain contract."""

from __future__ import annotations

import asyncio
import re

import httpx

from app.services.market_data_sources.base import (
    MarketDataSourceBase, MarketUpstreamUnavailable, equity_symbol, finite_number, http_client,
)


PROXY = "https://proxy.finance.qq.com"
HEADERS = {"Referer": "https://stockapp.finance.qq.com/mstats/"}
PAGE_SIZE = 100


def _scaled(value, divisor: int) -> float | None:
    number = finite_number(value)
    return number / divisor if number is not None else None


class TencentMarketDataSource(MarketDataSourceBase):
    SUPPORTED_DATASETS = frozenset({"quotes", "universe", "members", "plate_index"})

    @staticmethod
    async def _json(path: str, params: dict) -> dict:
        try:
            response = await http_client().get(f"{PROXY}{path}", params=params, headers=HEADERS, timeout=8)
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise MarketUpstreamUnavailable(f"腾讯行情请求失败（{path}）") from exc
        if not isinstance(body, dict) or body.get("code") != 0 or not isinstance(body.get("data"), dict):
            raise MarketUpstreamUnavailable(f"腾讯行情响应异常（{path}）")
        return body["data"]

    async def fetch_quotes(self, codes: list[str]) -> dict:
        symbols = list(dict.fromkeys(symbol for code in codes if (symbol := equity_symbol(code))))
        result = {}
        for offset in range(0, len(symbols), PAGE_SIZE):
            batch = set(symbols[offset:offset + PAGE_SIZE])
            try:
                response = await http_client().get(
                    f"https://qt.gtimg.cn/q={','.join(sorted(batch))}", headers=HEADERS, timeout=8,
                )
                response.raise_for_status()
                body = response.content.decode("gb18030")
            except (httpx.HTTPError, UnicodeError) as exc:
                raise MarketUpstreamUnavailable("腾讯批量报价请求失败") from exc
            matches = re.findall(r'v_([a-z0-9]+)="([^"\r\n]*)"', body)
            if not matches:
                raise MarketUpstreamUnavailable("腾讯批量报价响应异常")
            for symbol, value in matches:
                fields = value.split("~")
                if symbol not in batch or len(fields) <= 32 or fields[2] != symbol[2:]:
                    continue
                change = finite_number(fields[32])
                if change is not None:
                    result[symbol[2:]] = {"name": fields[1], "price": finite_number(fields[3]), "change": change}
        return result

    @classmethod
    async def _rank(cls, path: str, params: dict) -> list[dict]:
        items = {}
        offset = 0
        while True:
            payload = await cls._json(path, {**params, "offset": offset, "count": PAGE_SIZE, "direct": "down"})
            rows, total = payload.get("rank_list"), payload.get("total")
            if not isinstance(rows, list) or not isinstance(total, int) or total < 0:
                raise MarketUpstreamUnavailable("腾讯板块分页响应异常")
            page = {row["code"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("code"), str)}
            if not page.keys() - items.keys() and offset < total:
                raise MarketUpstreamUnavailable("腾讯板块分页数据不完整")
            items.update(page)
            offset += len(rows)
            if offset >= total:
                return list(items.values())

    async def fetch_universe(self) -> list[dict]:
        groups = await asyncio.gather(*(self._rank(
            "/cgi/cgi-bin/rank/pt/getRank", {"board_type": kind, "sort_type": "priceRatio"},
        ) for kind in ("hy2", "gn")))
        result = []
        for rows in groups:
            for row in rows:
                breadth = re.fullmatch(r"(\d+)/(\d+)", str(row.get("zgb", "")))
                result.append({
                    "code": row["code"], "name": row.get("name") or row["code"],
                    "change": finite_number(row.get("zdf")), "netFlow": _scaled(row.get("zljlr"), 10_000),
                    "upCount": int(breadth[1]) if breadth else None,
                    "memberCount": int(breadth[2]) if breadth else None,
                })
        if not result:
            raise MarketUpstreamUnavailable("腾讯未返回板块列表")
        return result

    @staticmethod
    def _validate_plate_id(plate_id: str) -> None:
        if not re.fullmatch(r"pt[0-9A-Za-z]{4,20}", plate_id):
            raise ValueError("腾讯板块代码无效，请重新选择板块")

    async def fetch_members(self, plate_id: str) -> list[dict]:
        self._validate_plate_id(plate_id)
        rows = await self._rank("/cgi/cgi-bin/rank/hs/getBoardRankList", {
            "_appver": "11.17.0", "board_code": plate_id, "sort_type": "priceRatio",
        })
        return [{
            "code": row["code"][2:], "name": row.get("name") or row["code"],
            "price": finite_number(row.get("zxj")), "change": finite_number(row.get("zdf")),
            "amount": _scaled(row.get("turnover"), 10_000), "netFlow": _scaled(row.get("zljlr"), 10_000),
            "turnoverRate": finite_number(row.get("hsl")),
        } for row in rows if re.fullmatch(r"(?:sh|sz|bj)\d{6}", row["code"])]

    async def fetch_plate_index(self, plate_id: str, count: int) -> list[dict]:
        self._validate_plate_id(plate_id)
        payload = await self._json(
            "/ifzqgtimg/appstock/app/newfqkline/get", {"param": f"{plate_id},day,,,{count},"},
        )
        board = payload.get(plate_id)
        rows = board.get("day") if isinstance(board, dict) else None
        result = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, list) or len(row) < 5 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(row[0])):
                continue
            prices = [finite_number(value) for value in row[1:5]]
            if all(value is not None and value > 0 for value in prices):
                result.append({"date": row[0], **dict(zip(("open", "close", "high", "low"), prices))})
        if not result:
            raise MarketUpstreamUnavailable("腾讯未返回板块日线")
        return sorted(result, key=lambda row: row["date"])[-count:]
