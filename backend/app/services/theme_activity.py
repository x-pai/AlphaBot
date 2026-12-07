"""第二层过滤：题材活跃度（市场当下炒不炒这个板块）。

数据：同花顺涨停池中编辑标注的涨停原因（如「人形机器人+行星滚柱丝杠」），按交易日回溯。
1. 原因词先过第一层结构规则（app/config/market_filter.json 的 plates），去掉公司事件、地域等非题材词。
2. 原因词关联到板块目录（腾讯概念）：同名直接关联；否则看该词下的涨停股，关联到覆盖率最高的板块
   （≥minCoverage、至少 minStocks 只；覆盖率相同取成分股更少、更具体的），不依赖人工别名表。
3. 近 lookbackDays 个交易日（不含当日）被关联累计 ≥minHits 个股日的板块为活跃，其余休眠。

按交易日计算一次并缓存；当日首次使用时在后台计算，算完前沿用上一次的结果（或不做活跃度过滤），
不阻塞接口。同花顺或板块目录不可用时返回 None，调用方只用第一层规则。
"""

from __future__ import annotations

import asyncio
import collections
import logging
import re
import unicodedata
from datetime import datetime
from typing import Any

from app.services import market_cache
from app.services.market_data_sources.base import equity_symbol
from app.services.market_data_sources.ths import ThsMarketDataSource
from app.services.market_filter import market_filter
from app.services.trading_calendar_service import TradingCalendarService

logger = logging.getLogger("uvicorn")

REASONS_HISTORY_TTL_SECONDS = 30 * 24 * 60 * 60  # 历史涨停原因不再变化
REASONS_LATEST_TTL_SECONDS = 2 * 60  # 当日涨停原因盘中持续更新
STOCK_PLATES_TTL_SECONDS = 7 * 24 * 60 * 60  # 个股所属板块很少变化
ACTIVITY_TTL_SECONDS = 2 * 24 * 60 * 60
REASONS_FETCH_CONCURRENCY = 3
ACTIVITY_SCHEMA = 2  # 结果结构变化时递增，作废旧缓存

_ths = ThsMarketDataSource()
_memo: dict[str, dict[str, Any]] = {}
_last: dict[str, dict[str, Any]] = {}  # 每个板块目录来源最近一次算好的结果，新交易日算完前沿用
_tasks: dict[str, asyncio.Task] = {}

_PAREN = re.compile(r"[（(][^）)]*[）)]")
_PUNCT = re.compile(r"[“”\"'\s/]")
_SUFFIX = re.compile(r"(概念股|概念|板块|产业|行业)$")
_CJK = re.compile(r"[一-鿿]")


def ths_source() -> ThsMarketDataSource:
    return _ths


def theme_key(name: str) -> str:
    """题材名比较键：去括号注释、引号、斜杠与「概念/板块」等后缀。"""
    text = unicodedata.normalize("NFKC", name or "")
    return _SUFFIX.sub("", _PUNCT.sub("", _PAREN.sub("", text)))


def board_keys(name: str) -> list[str]:
    """板块名的比较键：完整名称，以及括号里、斜杠分出的别名（如「共封装光模块(CPO）」→ CPO，「东数西算/算力」→ 算力）。"""
    parts = [name, *re.findall(r"[（(]([^）)]+)[）)]", name), *_PAREN.sub("", name).split("/")]
    keys: list[str] = []
    for part in parts:
        key = theme_key(part)
        if len(key) >= 2 and key not in keys:
            keys.append(key)
    return keys


def is_theme_token(token: str) -> bool:
    """原因词是否可能是题材：过第一层规则，且至少两个汉字或三个字符（排除「AI」这类过泛的短词）。"""
    key = theme_key(token)
    return (
        bool(key)
        and (len(_CJK.findall(key)) >= 2 or len(key) >= 3)
        and not market_filter().is_excluded_plate(token)
    )


async def limit_up_reasons(day: str, *, latest: bool) -> list[dict[str, Any]]:
    """同花顺涨停原因（按日缓存）：[{code, name, reasons}]。"""
    return await market_cache.cached_call(
        market_cache.source_key("ths_reasons", "ths", f"market:ths-reasons:{day}"),
        REASONS_LATEST_TTL_SECONDS if latest else REASONS_HISTORY_TTL_SECONDS,
        lambda: _ths.fetch_limit_up_reasons(day),
    )


async def stock_plates(source_name: str, source, symbol: str) -> list:
    return await market_cache.cached_call(
        market_cache.source_key("stock_plates", source_name, market_cache.stock_plates_key(symbol)),
        STOCK_PLATES_TTL_SECONDS,
        lambda: source.fetch_stock_plates(symbol),
    )


class ThemeActivity:
    def __init__(self, payload: dict[str, Any]):
        self.day = payload.get("day")
        self.active_codes = set(payload.get("active") or [])
        self.active_names = set(payload.get("activeNames") or [])
        self._token_board: dict[str, str] = payload.get("tokenBoard") or {}
        self._board_by_key: dict[str, str] = payload.get("boardByKey") or {}

    def board_for(self, token: str) -> str | None:
        """原因词对应的板块名：历史关联优先，其次同名板块；当日新词也能按同名关联。"""
        return self._token_board.get(token) or self._board_by_key.get(theme_key(token))

    def match_boards(self, reasons: list[str], boards: list[str]) -> list[str]:
        """按涨停原因的先后，给每个原因词找一个板块，题材顺序与原因顺序一致。

        每个原因词：
        1. 先在这只股票自己所属的板块里找：原因词历史上关联到的板块；或名称互相包含（忽略「概念」后缀、括号注释，
           括号和斜杠里的别名也算，至少两个字），如「新型烟草用纸」→ 烟草；多个都包含时取名称最长、最具体的。
        2. 所属板块里没有，再到全部板块里找完全同名或历史关联的：同花顺明确给了原因、腾讯也有这个板块，
           只是成分股没收这只股票（如「人形机器人」「量子科技」→ 量子通信）。股票不在板块里，所以只认这两种强对应，
           不用名称包含（否则「燃气」会落到燃气轮机、「黄金拉丝」会落到黄金概念）。
        两步都找不到的原因词（「其它」、「卷烟纸」、「实控人变更」等）直接忽略。题材名始终是板块目录里的板块。
        """
        keyed = [(key, board) for board in boards for key in board_keys(board)]
        result: list[str] = []
        for token in reasons:
            if not is_theme_token(token):
                continue
            linked = self.board_for(token)
            board = linked if linked in boards else None
            if board is None:
                token_key = theme_key(token)
                hits = [(len(key), board) for key, board in keyed if key in token_key or token_key in key]
                board = max(hits)[1] if hits else linked
            if board and board not in result:
                result.append(board)
        return result


async def _compute(day: str, source_name: str, source, settings: dict[str, Any]) -> dict[str, Any]:
    lookback = int(settings.get("lookbackDays", 60))
    min_hits = int(settings.get("minHits", 2))
    min_stocks = int(settings.get("minStocks", 3))
    min_coverage = float(settings.get("minCoverage", 0.6))

    end = datetime.strptime(day, "%Y%m%d").date()
    history = [d.strftime("%Y%m%d") for d in await TradingCalendarService.recent_trading_days(lookback + 1, end) if d < end]
    history = history[-lookback:]
    gate = asyncio.Semaphore(REASONS_FETCH_CONCURRENCY)

    async def reasons_of(d: str) -> list[dict[str, Any]]:
        async with gate:
            return await limit_up_reasons(d, latest=False)

    reasons_by_day = await asyncio.gather(*(reasons_of(d) for d in history))
    boards = await source.fetch_universe()  # 已过第一层规则与成分股门槛
    size = {b["code"]: b.get("memberCount") or 0 for b in boards}
    name_of = {b["code"]: b["name"] for b in boards}
    code_by_key = {theme_key(b["name"]): b["code"] for b in boards}

    stock_days: dict[str, list[str]] = collections.defaultdict(list)
    for items in reasons_by_day:
        for stock in items or []:
            if not market_filter().keep_stock(stock):
                continue
            for token in stock.get("reasons") or []:
                if is_theme_token(token):
                    stock_days[token].append(stock["code"])

    codes = sorted({code for codes in stock_days.values() for code in codes})
    symbols = {code: symbol for code in codes if (symbol := equity_symbol(code))}
    memberships = await asyncio.gather(*(stock_plates(source_name, source, s) for s in symbols.values()))
    members = {
        code: {plate[0] for plate in plates if plate[0] in size}
        for code, plates in zip(symbols, memberships)
    }

    token_board: dict[str, str] = {}
    hits: collections.Counter[str] = collections.Counter()
    for token, token_codes in stock_days.items():
        board = code_by_key.get(theme_key(token))
        if board is None:
            stocks = set(token_codes)
            if len(stocks) >= min_stocks:
                counts = collections.Counter(b for c in stocks for b in members.get(c, ()))
                candidates = [(b, n / len(stocks)) for b, n in counts.items() if n / len(stocks) >= min_coverage]
                if candidates:
                    board = min(candidates, key=lambda item: (-item[1], size[item[0]]))[0]
        if board is not None:
            token_board[token] = name_of[board]
            hits[board] += len(token_codes)
    active = sorted(code for code, count in hits.items() if count >= min_hits)
    return {
        "day": day,
        "historyDays": len(history),
        "active": active,
        "activeNames": [name_of[code] for code in active],
        "tokenBoard": token_board,
        "boardByKey": {key: name_of[code] for key, code in code_by_key.items()},
    }


async def _compute_and_store(cache_key: str, day: str, source_name: str, source, settings: dict[str, Any]) -> None:
    try:
        payload = await _compute(day, source_name, source, settings)
        if not payload["active"]:
            logger.warning("market.theme_activity empty day=%s; skip activity filtering", day)
            return
        await market_cache.set_json(cache_key, payload, ACTIVITY_TTL_SECONDS)
        _memo[cache_key] = payload
        _last[source_name] = payload
        logger.info("market.theme_activity ready day=%s active=%d", day, len(payload["active"]))
    except Exception as exc:  # 活跃度只是过滤增强，失败时只用第一层规则
        logger.warning("market.theme_activity failed day=%s error=%s", day, exc)


async def get_activity(day: str, source_name: str, source) -> ThemeActivity | None:
    """当日活跃度；尚未算好时在后台计算并返回上一次的结果（可能为 None），不阻塞调用方。"""
    settings = market_filter().activity
    if not settings.get("enabled") or not getattr(source, "supports_pool_concepts", False):
        return None
    cache_key = market_cache.source_key(
        "theme_activity", source_name, f"market:theme-activity:v{ACTIVITY_SCHEMA}:{day}:{market_filter().fingerprint}"
    )
    payload = _memo.get(cache_key) or await market_cache.get_json(cache_key)
    if payload:
        _memo[cache_key] = payload
        _last[source_name] = payload
        return ThemeActivity(payload)
    task = _tasks.get(cache_key)
    if task is None or task.done():
        _tasks[cache_key] = asyncio.create_task(_compute_and_store(cache_key, day, source_name, source, settings))
    previous = _last.get(source_name)
    return ThemeActivity(previous) if previous else None


def reset() -> None:
    """测试用：清空进程内缓存与后台任务记录。"""
    _memo.clear()
    _last.clear()
    _tasks.clear()

