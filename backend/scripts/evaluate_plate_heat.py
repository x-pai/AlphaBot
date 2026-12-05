"""检验板块指标是否有参考意义：改动 theme_heat 阈值或趋势视角口径之前先跑一遍。

用法（在 backend 目录）：
    PYTHONPATH=. .venv/bin/python scripts/evaluate_plate_heat.py [--days 60] [--cache-dir data/market/eval_cache]

数据直接取上游（腾讯板块与日线、腾讯板块资金流、同花顺涨停原因、腾讯个股所属板块），不经过 Redis；
个股所属板块与历史涨停原因缓存在 --cache-dir，重跑只补新的。首次运行约几分钟。

输出三张表：
1. 持续性：各指标对「未来 3 日涨停集中度」的秩相关（题材接下来还有没有人炒）。
2. 涨跌：各指标对「未来 3 日相对全体中位数的超额涨幅」的秩相关与前后 10% 差（预测涨跌的能力）。
3. 状态：theme_heat.classify 各状态的样本量与未来 3 日集中度，顺序应与标签含义一致。
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import statistics
from pathlib import Path

from app.services import theme_heat
from app.services.market_data_sources.base import equity_symbol
from app.services.market_data_sources.tencent import TencentMarketDataSource
from app.services.market_data_sources.ths import ThsMarketDataSource
from app.services.market_filter import market_filter

HORIZON = 3


def spearman(x: list[float], y: list[float]) -> float:
    n = len(x)

    def ranks(values):
        order = sorted(range(n), key=lambda i: values[i])
        out = [0.0] * n
        for rank, i in enumerate(order):
            out[i] = rank
        return out

    rx, ry, mean = ranks(x), ranks(y), (n - 1) / 2
    den = sum((r - mean) ** 2 for r in rx)
    return sum((a - mean) * (b - mean) for a, b in zip(rx, ry)) / den if den else 0.0


async def gather_limited(limit: int, coros):
    gate = asyncio.Semaphore(limit)

    async def run(coro):
        async with gate:
            return await coro

    return await asyncio.gather(*(run(c) for c in coros), return_exceptions=True)


async def load(days: int, cache_dir: Path):
    tencent, ths = TencentMarketDataSource(), ThsMarketDataSource()
    boards = await tencent.fetch_universe()
    size = {b["code"]: b["memberCount"] for b in boards if b.get("memberCount")}
    codes = list(size)

    klines = await gather_limited(4, [
        TencentMarketDataSource._json("/ifzqgtimg/appstock/app/newfqkline/get", {"param": f"{c},day,,,{days + 10},"})
        for c in codes
    ])
    close: dict[str, dict[str, float]] = {}
    amount: dict[tuple[str, str], float] = {}  # 成交额（元）
    for code, payload in zip(codes, klines):
        bars = (payload.get(code) or {}).get("day") if isinstance(payload, dict) else None
        close[code] = {bar[0].replace("-", ""): float(bar[2]) for bar in bars or [] if len(bar) > 2}
        for bar in bars or []:
            if len(bar) > 8 and float(bar[8] or 0) > 0:
                amount[(code, bar[0].replace("-", ""))] = float(bar[8]) * 1e4
    trade_days = sorted({d for series in close.values() for d in series})[-days:]

    flows = await gather_limited(4, [
        TencentMarketDataSource._json("/cgi/cgi-bin/fundflow/hsfundtab", {"code": c, "type": "historyFundFlow"})
        for c in codes
    ])
    ratio: dict[tuple[str, str], float] = {}  # 主力净占比 = 主力净额 / 成交额（与界面同口径）
    for code, payload in zip(codes, flows):
        rows = ((payload.get("historyFundFlow") or {}).get("oneDayKlineList") or []) if isinstance(payload, dict) else []
        for row in rows:
            key = (code, str(row.get("date") or "").replace("-", ""))
            if row.get("mainNetIn") not in (None, "") and key in amount:
                ratio[key] = float(row["mainNetIn"]) / amount[key] * 100

    cache_dir.mkdir(parents=True, exist_ok=True)
    reasons_path, plates_path = cache_dir / "ths_reasons.json", cache_dir / "stock_plates.json"
    reasons = json.loads(reasons_path.read_text()) if reasons_path.exists() else {}
    missing = [d for d in trade_days if d not in reasons]
    for day, result in zip(missing, await gather_limited(3, [ths.fetch_limit_up_reasons(d) for d in missing])):
        if isinstance(result, list):
            reasons[day] = result
    reasons_path.write_text(json.dumps(reasons, ensure_ascii=False))

    plates = json.loads(plates_path.read_text()) if plates_path.exists() else {}
    stocks = {s["code"] for d in trade_days for s in reasons.get(d, [])} - set(plates)
    symbols = {code: symbol for code in stocks if (symbol := equity_symbol(code))}
    results = await gather_limited(6, [tencent.fetch_stock_plates(s) for s in symbols.values()])
    for code, result in zip(symbols, results):
        if isinstance(result, list):
            plates[code] = [list(item) for item in result]
    plates_path.write_text(json.dumps(plates, ensure_ascii=False))

    counts: dict[str, list[int]] = {c: [0] * len(trade_days) for c in codes}
    totals = []
    for i, day in enumerate(trade_days):
        kept = [s for s in reasons.get(day, []) if market_filter().keep_stock(s)]
        totals.append(len(kept))
        for stock in kept:
            for plate in {p[0] for p in plates.get(stock["code"], [])}:
                if plate in counts:
                    counts[plate][i] += 1
    conc = {c: [theme_heat.concentration(n, size[c], totals[i]) for i, n in enumerate(counts[c])] for c in codes}
    return trade_days, codes, size, close, ratio, counts, conc


def report(trade_days, codes, size, close, ratio, counts, conc):
    def change(code, i, j):
        a, b = close[code].get(trade_days[i]), close[code].get(trade_days[j])
        return (b / a - 1) * 100 if a and b else None

    def future_excess(i):
        values = {c: v for c in codes if (v := change(c, i, i + HORIZON)) is not None}
        mid = statistics.median(values.values()) if values else 0
        return {c: v - mid for c, v in values.items()}

    indicators = {
        "主力净占比": lambda c, i: ratio.get((c, trade_days[i])),  # 腾讯只给约 20 天
        "当日涨幅": lambda c, i: change(c, i - 1, i) if i > 0 else None,
        "当日涨停家数": lambda c, i: counts[c][i],
        "当日集中度": lambda c, i: conc[c][i],
        "10日平均集中度": lambda c, i: statistics.mean(conc[c][i - 9:i + 1]) if i >= 9 else None,
    }
    print(f"样本：{len(trade_days)} 个交易日（{trade_days[0]}~{trade_days[-1]}），{len(codes)} 个板块\n")
    print(f"{'指标':14s} {'持续性IC':>8s} {'涨跌IC':>8s} {'前后10%超额':>10s} {'天数':>4s}")
    for name, fn in indicators.items():
        persist, ret_ic, spread, used = [], [], [], 0
        for i in range(len(trade_days) - HORIZON):
            rows = [(c, v) for c in codes if (v := fn(c, i)) is not None]
            if len(rows) < 100:
                continue
            used += 1
            future = [statistics.mean(conc[c][i + 1:i + 1 + HORIZON]) for c, _ in rows]
            persist.append(spearman([v for _, v in rows], future))
            excess = future_excess(i)
            pairs = [(v, excess[c]) for c, v in rows if c in excess]
            ret_ic.append(spearman([p[0] for p in pairs], [p[1] for p in pairs]))
            pairs.sort(key=lambda p: p[0])
            n = len(pairs) // 10
            spread.append(statistics.mean(p[1] for p in pairs[-n:]) - statistics.mean(p[1] for p in pairs[:n]))
        if used:
            print(f"{name:14s} {statistics.mean(persist):+8.3f} {statistics.mean(ret_ic):+8.3f} "
                  f"{statistics.mean(spread):+9.2f}% {used:4d}")

    print(f"\n{'状态':6s} {'日均板块数':>8s} {'近3日集中度':>10s} {'未来3日集中度':>12s}")
    groups: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    evaluated = 0
    for i in range(theme_heat.LEVEL_DAYS - 1, len(trade_days) - HORIZON):
        evaluated += 1
        for c in codes:
            result = theme_heat.classify(conc[c][:i + 1])
            groups[result["state"]].append((result["recent"], statistics.mean(conc[c][i + 1:i + 1 + HORIZON])))
    for state in theme_heat.STATES:
        rows = groups.get(state, [])
        if rows:
            print(f"{state:6s} {len(rows) / evaluated:8.1f} {statistics.mean(r[0] for r in rows):10.2f} "
                  f"{statistics.mean(r[1] for r in rows):12.2f}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=int, default=60)
    parser.add_argument("--cache-dir", type=Path, default=Path("data/market/eval_cache"))
    args = parser.parse_args()
    report(*asyncio.run(load(args.days, args.cache_dir)))


if __name__ == "__main__":
    main()
