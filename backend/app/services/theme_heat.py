"""题材热度：板块涨停集中度及其 10 日走势（趋势视角的数据来源）。

集中度 = (涨停家数 + 1) / (应有家数 + 1)，应有家数 = 板块成分股数 × 当日全市场涨停率。
1 表示与随机持平，2 表示涨停家数约为随机的两倍。分子分母各加 1 是收缩先验：小板块偶然一只涨停时，
集中度不会被放大到几十倍。同时去掉了板块大小和当日大盘冷热两个干扰，不同板块、不同日期可以直接比较。

为什么用涨停而不用资金：用 594 个腾讯概念回测（scripts/evaluate_plate_heat.py），
- 板块主力资金今天强，明天基本重新洗牌（排名次日相关约 0.10），对后续几天的涨停活跃度也几乎没有区分度；
- 涨停集中度明显持续（对未来 3 日集中度的秩相关：当日 0.24，10 日均值 0.31）；
- 包括涨停在内，没有任何板块指标能稳定预测板块后续几天的涨跌，状态只表示「题材还有没有人炒」。

状态由 10 日水平与方向（近 3 日 vs 前 7 日）决定，60 日回测中按未来 3 日集中度依次递减：
加强 1.51 > 新启动 1.30 ≈ 持续 1.28 > 退潮 1.23 > 冷却 0.99。阈值改动前先重跑评估脚本。
"""

from __future__ import annotations

import asyncio
import collections
import statistics
from typing import Any

from app.services import market_cache
from app.services.market_data_sources.base import equity_symbol
from app.services.market_filter import market_filter
from app.services.theme_activity import limit_up_reasons, stock_plates

# A 股可交易股票数的近似值。只决定集中度的绝对刻度；阈值按这个值标定，不要随意改动
MARKET_STOCK_COUNT = 5300
LEVEL_DAYS = 10
RECENT_DAYS = 3
ACTIVE_LEVEL = 1.3  # 10 日平均集中度达到这个水平才算活跃
ACTIVE_RECENT = ACTIVE_LEVEL * 1.3  # 或近 3 日已明显升温
DIRECTION_DELTA = 0.4  # 近 3 日与前 7 日平均集中度之差超过这个值才算升温或降温

COUNTS_HISTORY_TTL_SECONDS = 30 * 24 * 60 * 60
COUNTS_LATEST_TTL_SECONDS = 2 * 60
STATES = ("加强", "新启动", "持续", "退潮", "冷却")


def concentration(count: int, size: int, total: int) -> float:
    expected = max(size, 0) * max(total, 0) / MARKET_STOCK_COUNT
    return (count + 1) / (expected + 1)


def classify(series: list[float]) -> dict[str, Any] | None:
    """按最近 LEVEL_DAYS 个集中度判断状态；数据不足返回 None。"""
    if len(series) < LEVEL_DAYS:
        return None
    window = series[-LEVEL_DAYS:]
    level = statistics.mean(window)
    recent = statistics.mean(window[-RECENT_DAYS:])
    prior = statistics.mean(window[:-RECENT_DAYS])
    delta = recent - prior
    if level < ACTIVE_LEVEL and recent < ACTIVE_RECENT:
        state = "冷却"
    elif delta > DIRECTION_DELTA:
        state = "新启动" if prior < ACTIVE_LEVEL else "加强"
    elif delta < -DIRECTION_DELTA:
        state = "退潮"
    else:
        state = "持续"
    return {"state": state, "level": level, "recent": recent, "prior": prior}


async def plate_limit_up_counts(day: str, source_name: str, source, *, latest: bool) -> dict[str, Any]:
    """某交易日各板块的涨停家数（同花顺涨停池 × 个股所属板块，剔除 ST）：{total, counts}。"""

    async def compute() -> dict[str, Any]:
        sizes = await source.board_sizes()
        stocks = [s for s in await limit_up_reasons(day, latest=latest) or [] if market_filter().keep_stock(s)]
        symbols = [symbol for s in stocks if (symbol := equity_symbol(s["code"]))]
        memberships = await asyncio.gather(*(stock_plates(source_name, source, symbol) for symbol in symbols))
        counts: collections.Counter[str] = collections.Counter(
            code for plates in memberships for code in {plate[0] for plate in plates} if code in sizes
        )
        return {"total": len(stocks), "counts": dict(counts)}

    return await market_cache.cached_call(
        market_cache.source_key("plate_limit_up", source_name, f"market:plate-limit-up:{day}"),
        COUNTS_LATEST_TTL_SECONDS if latest else COUNTS_HISTORY_TTL_SECONDS,
        compute,
    )
