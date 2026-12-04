"""
市场数据源基类：按领域定义采集接口与领域 schema。

领域对象与前端契约逐字段对齐（fund 单位元、time 为当日分钟数、change 为 %）；
换数据源 = 实现 MarketDataSourceBase + 在 factory 绑定对应数据集。
"""

from __future__ import annotations

import asyncio
from abc import ABC
from math import isfinite
from typing import Any, Dict, List, Optional, TypedDict

import httpx

_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
_client: httpx.AsyncClient | None = None


class MarketUpstreamUnavailable(RuntimeError):
    """The provider could not return usable market data."""


class MarketPoolHistoryUnavailable(MarketUpstreamUnavailable):
    """The requested historical pool has no verifiable snapshot."""


def http_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=25, headers={"Accept": "application/json", "User-Agent": _UA})
    return _client


async def aclose() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def get_with_retry(url: str, params: dict[str, Any] | None = None, attempts: int = 3) -> httpx.Response:
    """上游 GET：连接/读超时自动重试（幂等请求），指数退避。"""
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            resp = await http_client().get(url, params=params)
            resp.raise_for_status()
            return resp
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_exc = exc
            if attempt < attempts - 1:
                await asyncio.sleep(0.8 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


def normalize_code(symbol: str) -> str | None:
    code = (symbol or "").strip()
    for suffix in (".SS", ".SZ", ".SH", ".BJ", ".HK", ".US"):
        if code.upper().endswith(suffix):
            code = code[: -len(suffix)]
            break
    if code.upper().startswith(("SH", "SZ", "BJ")):
        code = code[2:]
    code = code.zfill(6)
    return code if len(code) == 6 and code != "000000" else None


def equity_symbol(value: str) -> str | None:
    code = normalize_code(value)
    if not code or not code.isascii() or not code.isdecimal():
        return None
    if code.startswith("6"):
        return f"sh{code}"
    if code.startswith(("0", "3")):
        return f"sz{code}"
    if code.startswith(("4", "8", "92")):
        return f"bj{code}"
    return None


def finite_number(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if isfinite(parsed) else None


def num(value: Any) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return parsed if parsed == parsed else 0.0  # NaN 过滤


class PoolItem(TypedDict, total=False):
    """涨停/炸板/跌停池条目（前端 TopicStock 契约）。"""

    name: str
    code: str
    reason: str
    concepts: Optional[List[str]]
    lbc: int
    time: int | None
    type: str  # 'zt' | 'zb' | 'dt'
    fund: int | None  # 元
    price: float | None
    turnoverRate: float  # %
    zbc: int
    firstBreak: Optional[int]
    lastSealTs: Optional[int]


class PlateItem(TypedDict, total=False):
    """板块宇宙条目（前端 PlateFlow 契约）。"""

    code: str
    name: str
    change: float | None
    netFlow: float | None  # 亿
    ztCount: int | None
    upCount: int | None
    downCount: int | None
    flatCount: int | None
    memberCount: int | None


class SurgeItem(TypedDict, total=False):
    """异动池条目（前端 SurgeLimitStock 契约）。"""

    code: str
    name: str
    plates: List[str]
    analysis: Optional[str]


class QuoteItem(TypedDict, total=False):
    """实时行情快照。"""

    name: str
    price: Optional[float]
    change: float  # %


class FundflowRow(TypedDict, total=False):
    """个股逐日资金流行（单位万元，与前端 FundflowRow 契约一致）。"""

    prodCode: str
    date: str
    mainIn: float
    mainOut: float
    netInflow: float
    superIn: float
    superOut: float
    netSuper: float
    bigIn: float
    bigOut: float
    netBig: float
    mediumIn: float
    mediumOut: float
    netMedium: float
    smallIn: float
    smallOut: float
    netSmall: float


class PlateFundflowPoint(TypedDict, total=False):
    """板块逐日资金流（前端 PlateFlowHistoryPoint 契约）。

    金额单位亿，占比单位 %。分档字段在来源只提供主力口径时为 None。
    """

    date: str  # YYYYMMDD
    mainNetInflow: float
    mainNetInflowRatio: float
    superLargeNetInflow: Optional[float]
    superLargeNetInflowRatio: Optional[float]
    largeNetInflow: Optional[float]
    largeNetInflowRatio: Optional[float]
    midNetInflow: Optional[float]
    midNetInflowRatio: Optional[float]
    smallNetInflow: Optional[float]
    smallNetInflowRatio: Optional[float]


# 分档名 → (净额, 流入, 流出) 在 FundflowRow 中的字段名
_FUNDFLOW_TIERS = {
    "main": ("netInflow", "mainIn", "mainOut"),
    "superLarge": ("netSuper", "superIn", "superOut"),
    "large": ("netBig", "bigIn", "bigOut"),
    "mid": ("netMedium", "mediumIn", "mediumOut"),
    "small": ("netSmall", "smallIn", "smallOut"),
}


def aggregate_member_fundflow(flows: Dict[str, List["FundflowRow"]], days: int) -> List[PlateFundflowPoint]:
    """成分股逐日资金流（万元）按日求和为板块资金流（亿 / %）。

    占比 = 该档净额 / 该档流入流出之和；跨板块同口径可比，与官方板块口径有定义差异。
    """
    by_date: Dict[str, Dict[str, float]] = {}
    for rows in flows.values():
        for row in rows:
            day = str(row.get("date") or "").replace("-", "")
            if not day:
                continue
            acc = by_date.setdefault(day, {})
            for tier, (net, inflow, outflow) in _FUNDFLOW_TIERS.items():
                acc[tier] = acc.get(tier, 0.0) + num(row.get(net))
                acc[f"{tier}Volume"] = acc.get(f"{tier}Volume", 0.0) + num(row.get(inflow)) + num(row.get(outflow))

    def ratio(acc: Dict[str, float], tier: str) -> float:
        volume = acc[f"{tier}Volume"]
        return acc[tier] / volume * 100 if volume > 0 else 0.0

    points: List[PlateFundflowPoint] = []
    for day in sorted(by_date)[-days:]:
        acc = by_date[day]
        point: PlateFundflowPoint = {"date": day}
        for tier in _FUNDFLOW_TIERS:
            prefix = "mainNetInflow" if tier == "main" else f"{tier}NetInflow"
            point[prefix] = acc[tier] / 1e4  # type: ignore[literal-required]
            point[f"{prefix}Ratio"] = ratio(acc, tier)  # type: ignore[literal-required]
        points.append(point)
    return points


def merge_plate_fundflow(
    history: List[PlateFundflowPoint], today: Optional[PlateFundflowPoint], days: int,
) -> List[PlateFundflowPoint]:
    """历史与当日按日期合并（当日覆盖同日历史），升序取最近 days 日。"""
    by_date = {point["date"]: point for point in history}
    if today:
        by_date[today["date"]] = today
    return [by_date[day] for day in sorted(by_date)[-days:]]


class MemberItem(TypedDict, total=False):
    """板块成员（成分 + 实时行情合成，前端 PlateMember 契约）。"""

    code: str
    name: str
    price: float | None
    change: float | None  # %
    amount: float | None  # 亿
    netFlow: float | None  # 亿
    turnoverRate: float | None  # %


class IndexBarItem(TypedDict, total=False):
    """板块指数日线（前端 IndexBar 契约）。"""

    date: str  # YYYYMMDD
    open: float
    close: float
    high: float
    low: float


class PayoffRawItem(TypedDict, total=False):
    """赚钱效应名单的归一化原始项（格式化在前端）。"""

    name: str
    change: float  # %
    plate: str  # strong
    days: int  # strong
    boards: int  # strong
    rank: int  # tdxaidata 人气名次
    heat: float | None  # hot（万）
    tag: str  # hot
    maxDrawdown: float  # bigface
    industryBlock: str  # bigface


class TurnoverData(TypedDict, total=False):
    """成交额分钟数据（数值域；中文格式化在前端）。"""

    current: Optional[float]
    predict: Optional[float]
    previous: Optional[float]
    change: Optional[float]
    points: List[Dict[str, Any]]


class TrendingPlateItem(TypedDict, total=False):
    """趋势板块推荐（催化层）。"""

    plateId: str
    name: str
    description: Optional[str]
    stocks: List[Dict[str, Any]]


class MarketDataSourceBase(ABC):
    """未实现的方法默认抛 NotImplementedError——per-dataset 绑定下允许部分实现。"""

    """市场数据源抽象基类：换数据源 = 继承本类并实现全部领域方法。"""

    SUPPORTED_DATASETS: frozenset[str] = frozenset()
    # 为 True 时实现 fetch_plate_fundflow_history / fetch_plate_fundflow_today，
    # 服务层把日内不变的历史按交易日缓存，只按短 TTL 刷新当日。
    supports_split_plate_fundflow: bool = False

    async def fetch_pool(self, kind: str, date: Optional[str] = None) -> List[PoolItem]:
        """涨停/炸板/跌停池。kind ∈ {'zt','zb','dt'}；date 为 YYYYMMDD。"""
        raise NotImplementedError

    async def fetch_universe(self) -> List[PlateItem]:
        """板块宇宙（全量，按核心涨跌幅降序）。"""
        raise NotImplementedError

    async def fetch_surge(self) -> List[SurgeItem]:
        """异动池。"""
        raise NotImplementedError

    async def fetch_quotes(self, codes: List[str]) -> Dict[str, QuoteItem]:
        """批量实时行情快照，按 6 位代码键控。"""
        raise NotImplementedError

    async def fetch_fundflow(self, codes: List[str], days: int) -> Dict[str, List[FundflowRow]]:
        """个股逐日资金流（day_count 上限 10），按代码键控。不对外提供，仅供板块资金流按成分股聚合。"""
        raise NotImplementedError

    async def fetch_members(self, plate_id: str) -> List[MemberItem]:
        """板块成员（成分 + 实时行情合成）。"""
        raise NotImplementedError

    async def fetch_plate_index(self, plate_id: str, count: int) -> List[IndexBarItem]:
        """板块指数日线。"""
        raise NotImplementedError

    async def fetch_plate_fundflow(self, plate_id: str, days: int) -> List[PlateFundflowPoint]:
        """板块逐日资金流。默认由本来源的成分股 + 个股资金流聚合；有原生板块资金流的来源应覆盖。"""
        members = await self.fetch_members(plate_id)
        codes = list(dict.fromkeys(code for member in members if (code := member.get("code"))))
        if not codes:
            return []
        return aggregate_member_fundflow(await self.fetch_fundflow(codes, days), days)

    async def fetch_payoff(self, kind: str, date: Optional[str] = None) -> List[PayoffRawItem]:
        """赚钱效应名单。kind ∈ {'strong','hot','drawdown'}。"""
        raise NotImplementedError

    async def fetch_turnover(self) -> TurnoverData:
        """成交额分钟数据（数值域）。"""
        raise NotImplementedError

    async def fetch_trending(self) -> List[TrendingPlateItem]:
        """趋势板块推荐（催化层）。"""
        raise NotImplementedError
