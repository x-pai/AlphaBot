"""市场模块的股票与板块过滤规则：唯一真相源为 app/config/market_filter.json。

后端在接口出口过滤（板块目录、异动/股票池的相关板块、趋势板块、各类股票名单），
并经 /market/source-info 把同一份规则下发给前端，前端只用它做降权与白名单。
规则在进程启动时加载，修改配置文件后重启后端生效。
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "market_filter.json"

_ROMAN_SUFFIX = re.compile(r"[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]")
_LATIN_ROMAN_TAIL = re.compile(r"([^A-Za-z0-9_])[IVX]{2,}$", re.IGNORECASE)
_SHENWAN = re.compile(r"[（(]申万[）)]")
_BRACKETS_SPACES = re.compile(r"[()（）\s]")
_ST = re.compile(r"ST", re.IGNORECASE)


def normalize_plate_name(name: str) -> str:
    """与前端 format.ts 的 normalizePlateName 保持一致。"""
    text = unicodedata.normalize("NFKC", name or "")
    text = _SHENWAN.sub("", text).replace("申万", "")
    text = _ROMAN_SUFFIX.sub("", text)
    text = _LATIN_ROMAN_TAIL.sub(r"\1", text)
    return _BRACKETS_SPACES.sub("", text).strip()


def _flatten_rules(plates: dict[str, Any]) -> tuple[list[str], list[str]]:
    """展开按类别组织的规则（v2: plates.categories[].exact/patterns）；兼容扁平写法（v1）。"""
    exact = list(plates.get("excludeExact") or [])
    patterns = list(plates.get("excludePatterns") or [])
    for category in plates.get("categories") or []:
        exact += [name for name in category.get("exact") or [] if name not in exact]
        patterns += [pattern for pattern in category.get("patterns") or [] if pattern not in patterns]
    return exact, patterns


class MarketFilter:
    def __init__(self, config: dict[str, Any]):
        plates = config.get("plates") or {}
        stocks = config.get("stocks") or {}
        self.config = config
        self.exclude_st = bool(stocks.get("excludeSt", False))
        self.activity: dict[str, Any] = dict(config.get("activity") or {})
        self._exact_names, self._pattern_sources = _flatten_rules(plates)
        self._exact = {normalize_plate_name(name) for name in self._exact_names}
        self._whitelist = {normalize_plate_name(name) for name in plates.get("whitelist") or []}
        self._patterns = [re.compile(pattern) for pattern in self._pattern_sources]
        self.fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]

    def is_excluded_plate(self, name: str) -> bool:
        key = normalize_plate_name(name)
        if not key:
            return True
        if key in self._whitelist:
            return False
        return key in self._exact or any(pattern.search(name) for pattern in self._patterns)

    def relevant_plates(self, names: Iterable[str]) -> list[str]:
        """保持相关性顺序，去掉被排除与重复的板块名。"""
        seen: set[str] = set()
        result = []
        for name in names:
            key = normalize_plate_name(name)
            if key and key not in seen and not self.is_excluded_plate(name):
                seen.add(key)
                result.append(name)
        return result

    def is_st_stock(self, name: str) -> bool:
        """与前端 isDelistingRiskStock 保持一致：名称含 ST 或以「退」结尾。"""
        text = (name or "").strip()
        return bool(_ST.search(text)) or text.endswith("退")

    def keep_stock(self, item: Any) -> bool:
        return not (self.exclude_st and isinstance(item, dict) and self.is_st_stock(str(item.get("name") or "")))

    def public_plate_filter(self) -> dict[str, Any]:
        """下发给前端 plateFilter 的结构（与 strategy.ts 的 StrategyConfig['plateFilter'] 对齐）。"""
        plates = self.config.get("plates") or {}
        return {
            "excludeExact": list(self._exact_names),
            "excludePatterns": list(self._pattern_sources),
            "deweightPatterns": list(plates.get("deweightPatterns") or []),
            "whitelist": list(plates.get("whitelist") or []),
            "deweight": plates.get("deweight", 1),
        }


@lru_cache(maxsize=1)
def market_filter() -> MarketFilter:
    return MarketFilter(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
