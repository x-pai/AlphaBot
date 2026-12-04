"""Tencent quotations and sector data using the existing market domain contract."""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter

import httpx

from app.services.market_data_sources.base import (
    MarketDataSourceBase, MarketUpstreamUnavailable, equity_symbol, finite_number, http_client,
    merge_plate_fundflow,
)


PROXY = "https://proxy.finance.qq.com"
HEADERS = {"Referer": "https://stockapp.finance.qq.com/mstats/"}
PAGE_SIZE = 100
# 板块目录只取概念板块（gn）：二级行业成分股多、无法说明题材，异动与趋势里几乎不会排进前列。
# 板块目录、异动相关板块、趋势板块都从这里取数，改这一处即同步生效。
BOARD_TYPES = ("gn",)
# 成分股少于该数的概念不进入板块目录：几只股票就能左右涨跌与资金数据
MIN_BOARD_MEMBERS = 10

# 异动池：全市场涨幅 ≥ 该值的股票（与反包策略 nearSealPct 一致，涵盖全部涨停）
SURGE_MIN_CHANGE = 7.0
# 板块相关性：只保留至少有这么多只异动股的板块，按密度（异动股数 / 成分股数）排序
SURGE_MIN_BOARD_HITS = 2
# 后端不持有前端的板块排除名单：多给一些按相关性排好的板块，前端过滤后取前 3
SURGE_MAX_PLATES = 12
# 板块成分数与个股所属板块日内基本不变，进程内缓存，避免每次异动刷新都重拉
BOARD_SIZE_TTL_SECONDS = 60 * 60
STOCK_PLATES_TTL_SECONDS = 6 * 60 * 60
STOCK_PLATES_CONCURRENCY = 5

# 趋势板块（规则计算，非编辑推荐）：20 日、5 日均上涨且 5 日主力净流入为正，按 20 日涨幅取前 N
TRENDING_LIMIT = 10


def _member_count(row: dict) -> int | None:
    """板块目录 zgb = 上涨家数/成分股数；无法解析时返回 None（不据此剔除）。"""
    breadth = re.fullmatch(r"(\d+)/(\d+)", str(row.get("zgb", "")))
    return int(breadth[2]) if breadth else None


def _scaled(value, divisor: int) -> float | None:
    number = finite_number(value)
    return number / divisor if number is not None else None


class TencentMarketDataSource(MarketDataSourceBase):
    SUPPORTED_DATASETS = frozenset({
        "quotes", "universe", "members", "plate_index", "plate_fundflow", "surge", "trending",
    })

    def __init__(self) -> None:
        self._board_sizes: tuple[float, dict[str, int]] = (0.0, {})
        self._stock_plates: dict[str, tuple[float, list[tuple[str, str]]]] = {}
        self._plate_requests = asyncio.Semaphore(STOCK_PLATES_CONCURRENCY)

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

    @classmethod
    async def _board_rows(cls) -> list[dict]:
        """板块目录原始行（BOARD_TYPES），供板块宇宙、异动相关板块与趋势板块共用。"""
        groups = await asyncio.gather(*(cls._rank(
            "/cgi/cgi-bin/rank/pt/getRank", {"board_type": kind, "sort_type": "priceRatio"},
        ) for kind in BOARD_TYPES))
        rows = [row for rows in groups for row in rows]
        return [row for row in rows if (count := _member_count(row)) is None or count >= MIN_BOARD_MEMBERS]

    async def fetch_universe(self) -> list[dict]:
        result = []
        for row in await self._board_rows():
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

    # ── 板块资金流：历史（截至前一交易日，日内不变）与当日（实时）分开取，供服务层分别缓存 ──
    # 腾讯主力 = 超大单 + 大单（单笔 ≥20 万元或 ≥6 万股），散户 = 中单 + 小单；板块不提供分档。
    # 净占比统一为 主力净额 / 成交额（与东财、同花顺的主力净占比同口径）。
    supports_split_plate_fundflow = True

    @staticmethod
    def _plate_flow_point(day: str, net: float, amount_yuan: float) -> dict:
        return {
            "date": day.replace("-", ""),
            "mainNetInflow": net / 1e8,
            "mainNetInflowRatio": net / amount_yuan * 100,
            **{f"{tier}NetInflow{suffix}": None
               for tier in ("superLarge", "large", "mid", "small") for suffix in ("", "Ratio")},
        }

    async def fetch_plate_fundflow_history(self, plate_id: str, days: int) -> list[dict]:
        """逐日主力净额（historyFundFlow）÷ 板块日线成交额；只输出日线有成交额的交易日。"""
        self._validate_plate_id(plate_id)
        flow, kline = await asyncio.gather(
            self._json("/cgi/cgi-bin/fundflow/hsfundtab", {"code": plate_id, "type": "historyFundFlow"}),
            self._json("/ifzqgtimg/appstock/app/newfqkline/get", {"param": f"{plate_id},day,,,{days + 1},"}),
        )
        net_by_date: dict[str, float] = {}
        rows = (flow.get("historyFundFlow") or {}).get("oneDayKlineList")
        for row in rows if isinstance(rows, list) else []:
            net = finite_number(row.get("mainNetIn")) if isinstance(row, dict) else None
            day = str(row.get("date") or "") if isinstance(row, dict) else ""
            if net is not None and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                net_by_date[day] = net

        board = kline.get(plate_id)
        bars = board.get("day") if isinstance(board, dict) else None
        amount_by_date: dict[str, float] = {}
        for bar in bars if isinstance(bars, list) else []:
            if not isinstance(bar, list) or len(bar) < 9:
                continue
            amount = finite_number(bar[8])  # 成交额，万元
            if amount and amount > 0 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(bar[0])):
                amount_by_date[str(bar[0])] = amount * 1e4

        days_with_data = sorted(net_by_date.keys() & amount_by_date.keys())[-days:]
        if not days_with_data:
            raise MarketUpstreamUnavailable("腾讯未返回板块资金流历史")
        return [self._plate_flow_point(day, net_by_date[day], amount_by_date[day]) for day in days_with_data]

    async def fetch_plate_fundflow_today(self, plate_id: str) -> dict | None:
        """当日主力净额 ÷（主力流入 + 散户流入 = 当日成交额）；未开盘或无成交时返回 None。

        todayFundFlow 不带日期，日期取 fiveDayFundFlow 的最后一日。实测该窗口只有在同一请求
        同时带 historyFundFlow 与 todayFundFlow 时才包含当日，否则止于前一交易日；因此三类一起请求，
        并要求窗口最后一日的净额与 todayFundFlow 完全一致才采用该日期，对不上返回 None，绝不猜日期。
        """
        self._validate_plate_id(plate_id)
        flow = await self._json("/cgi/cgi-bin/fundflow/hsfundtab", {
            "code": plate_id, "type": "historyFundFlow,fiveDayFundFlow,todayFundFlow",
        })
        today = flow.get("todayFundFlow") or {}
        recent = (flow.get("fiveDayFundFlow") or {}).get("DayMainNetInList")
        last = recent[-1] if isinstance(recent, list) and recent and isinstance(recent[-1], dict) else {}
        day = str(last.get("date") or "")
        net, main_in, retail_in = (finite_number(today.get(key)) for key in ("mainNetIn", "mainIn", "retailIn"))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or net is None or main_in is None or retail_in is None:
            return None
        if finite_number(last.get("mainNetIn")) != net:
            return None
        amount = main_in + retail_in
        return self._plate_flow_point(day, net, amount) if amount > 0 else None

    async def fetch_plate_fundflow(self, plate_id: str, days: int) -> list[dict]:
        history, today = await asyncio.gather(
            self.fetch_plate_fundflow_history(plate_id, days),
            self.fetch_plate_fundflow_today(plate_id),
        )
        return merge_plate_fundflow(history, today, days)

    # ── 异动池：涨幅榜 + 所属板块按当日异动密度排序 ──

    async def _surge_gainers(self) -> list[dict]:
        """全市场涨幅降序翻页，直到涨幅低于 SURGE_MIN_CHANGE。"""
        result, offset = [], 0
        while True:
            payload = await self._json("/cgi/cgi-bin/rank/hs/getBoardRankList", {
                "_appver": "11.17.0", "board_code": "aStock", "sort_type": "priceRatio",
                "direct": "down", "offset": offset, "count": PAGE_SIZE,
            })
            rows, total = payload.get("rank_list"), payload.get("total")
            if not isinstance(rows, list) or not isinstance(total, int):
                raise MarketUpstreamUnavailable("腾讯涨幅榜响应异常")
            for row in rows:
                change = finite_number(row.get("zdf")) if isinstance(row, dict) else None
                if change is None:
                    continue
                if change < SURGE_MIN_CHANGE:
                    return result
                if re.fullmatch(r"(?:sh|sz|bj)\d{6}", str(row.get("code") or "")):
                    result.append(row)
            offset += len(rows)
            if not rows or offset >= total:
                return result

    async def _board_size_index(self) -> dict[str, int]:
        fetched_at, sizes = self._board_sizes
        if sizes and time.time() - fetched_at < BOARD_SIZE_TTL_SECONDS:
            return sizes
        sizes = {
            board["code"]: board["memberCount"]
            for board in await self.fetch_universe() if board.get("memberCount")
        }
        self._board_sizes = (time.time(), sizes)
        return sizes

    async def _plates_of(self, symbol: str) -> list[tuple[str, str]]:
        """个股所属行业 + 概念板块（板块代码已转为板块目录的 pt 前缀格式）。"""
        cached = self._stock_plates.get(symbol)
        if cached and time.time() - cached[0] < STOCK_PLATES_TTL_SECONDS:
            return cached[1]
        async with self._plate_requests:
            payload = await self._json("/ifzqgtimg/appstock/app/stockinfo/plateNew", {"code": symbol})
        plates = [
            (f"pt{item['id']}", str(item.get("name") or "").strip())
            for group in ("plate", "concept")
            for item in payload.get(group) or []
            if isinstance(item, dict) and item.get("id") and str(item.get("name") or "").strip()
        ]
        self._stock_plates[symbol] = (time.time(), plates)
        return plates

    async def fetch_surge(self) -> list[dict]:
        gainers = await self._surge_gainers()
        if not gainers:
            return []
        symbols = [row["code"] for row in gainers]
        sizes, memberships = await asyncio.gather(
            self._board_size_index(),
            asyncio.gather(*(self._plates_of(symbol) for symbol in symbols)),
        )
        plates_by_symbol = {
            symbol: list(dict.fromkeys(plate for plate in plates if plate[0] in sizes))
            for symbol, plates in zip(symbols, memberships)
        }
        hits = Counter(code for plates in plates_by_symbol.values() for code, _ in plates)
        density = {
            code: count / sizes[code] for code, count in hits.items() if count >= SURGE_MIN_BOARD_HITS
        }
        result = []
        for row in gainers:
            ranked = sorted(
                (plate for plate in plates_by_symbol[row["code"]] if plate[0] in density),
                key=lambda plate: (-density[plate[0]], -hits[plate[0]], plate[1]),
            )
            result.append({
                "code": row["code"][2:],
                "name": str(row.get("name") or ""),
                "plates": [name for _, name in ranked[:SURGE_MAX_PLATES]],
                "analysis": None,
            })
        return result

    # ── 趋势板块：规则计算，描述中明示，不冒充新闻催化 ──

    async def fetch_trending(self) -> list[dict]:
        candidates = []
        for row in await self._board_rows():
            name = str(row.get("name") or "").strip()
            d20, d5 = finite_number(row.get("zdf_d20")), finite_number(row.get("zdf_d5"))
            flow5 = finite_number(row.get("zljlr_d5"))  # 万元
            if (
                not name or name.startswith("昨日") or _member_count(row) is None
                or d20 is None or d5 is None or flow5 is None or d20 <= 0 or d5 <= 0 or flow5 <= 0
            ):
                continue
            candidates.append((d20, d5, flow5, row["code"], name))
        candidates.sort(key=lambda item: (-item[0], -item[1], item[3]))
        return [{
            "plateId": code,
            "name": name,
            "description": f"规则计算：近20日 {d20:+.2f}%，近5日 {d5:+.2f}%，5日主力净流入 {flow5 / 1e4:.2f} 亿",
            "stocks": [],
        } for d20, d5, flow5, code, name in candidates[:TRENDING_LIMIT]]
