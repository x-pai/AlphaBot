"""市场数据源工厂：默认按数据集绑定腾讯/东财/同花顺；tdxaidata 为严格全量切换。"""

from __future__ import annotations

import json
from typing import Dict, Type

from app.core.config import settings
from app.services.market_data_sources.base import MarketDataSourceBase
from app.services.market_data_sources.eastmoney import EastmoneyMarketDataSource
from app.services.market_data_sources.ths import ThsMarketDataSource
from app.services.market_data_sources.tdxaidata import TdxAiDataMarketDataSource
from app.services.market_data_sources.tencent import TencentMarketDataSource


class MarketDataSourceConfigurationError(ValueError):
    """市场数据源配置未知或不支持所绑定的数据集。"""


class MarketDataSourceFactory:
    """tdxaidata 严格全量切换；其他情况按 默认来源 → 显式绑定 → 跟随板块目录 → 默认绑定 解析。"""

    _source_classes: Dict[str, Type[MarketDataSourceBase]] = {
        "eastmoney": EastmoneyMarketDataSource,
        "ths": ThsMarketDataSource,
        "tdxaidata": TdxAiDataMarketDataSource,
        "tencent": TencentMarketDataSource,
    }
    _instances: Dict[str, MarketDataSourceBase] = {}

    # 无显式绑定、且默认来源不支持该数据集时的来源。
    _default_bindings: Dict[str, str] = {
        "quotes": "tencent",
        "universe": "tencent",
        "members": "tencent",
        "plate_index": "tencent",
        "surge": "tencent",
        "trending": "tencent",
        "pools": "eastmoney",
        "payoff_strong": "eastmoney",
        "turnover": "ths",
        "payoff_hot": "ths",
        "payoff_drawdown": "ths",
    }
    _explicit_bindings: Dict[str, str] = {}
    # 板块目录、成分股与板块日线共用一套板块代码，最终解析结果必须同源。
    _board_datasets = frozenset({"universe", "members", "plate_index"})
    # 派生数据集：板块代码来自 universe，必须与其同源，不可单独绑定。
    _derived_bindings: Dict[str, str] = {"plate_fundflow": "universe"}
    # 默认跟随 universe 的数据集（板块名需与板块目录同一体系），但允许显式绑定覆盖。
    _universe_followers = frozenset({"surge", "trending"})

    @classmethod
    def _validate_source_name(cls, source_name: str, setting_name: str) -> None:
        if source_name not in cls._source_classes:
            valid = ", ".join(sorted(cls._source_classes))
            raise MarketDataSourceConfigurationError(
                f"{setting_name}={source_name!r} is unknown; expected one of: {valid}"
            )

    @classmethod
    def _resolve_name(cls, dataset: str) -> str:
        if dataset in cls._derived_bindings:
            source_name = cls._resolve_name(cls._derived_bindings[dataset])
            if dataset not in cls._source_classes[source_name].SUPPORTED_DATASETS:
                raise MarketDataSourceConfigurationError(f"{source_name} does not support {dataset}")
            return source_name
        if dataset not in cls._default_bindings:
            raise MarketDataSourceConfigurationError(f"unknown market dataset: {dataset}")

        default_name = settings.DEFAULT_MARKET_DATA_SOURCE.strip().lower()
        cls._validate_source_name(default_name, "DEFAULT_MARKET_DATA_SOURCE")

        if default_name == "tdxaidata":
            if any(name != "tdxaidata" for name in cls._explicit_bindings.values()):
                raise MarketDataSourceConfigurationError(
                    "DEFAULT_MARKET_DATA_SOURCE=tdxaidata requires all bindings to use tdxaidata"
                )
            if dataset not in cls._source_classes[default_name].SUPPORTED_DATASETS:
                raise MarketDataSourceConfigurationError(f"tdxaidata does not support {dataset}")
            return default_name

        if dataset in cls._explicit_bindings:
            source_name = cls._explicit_bindings[dataset]
            source_class = cls._source_classes[source_name]
            if dataset not in source_class.SUPPORTED_DATASETS:
                raise MarketDataSourceConfigurationError(
                    f"market dataset {dataset!r} is not supported by explicitly bound source {source_name!r}"
                )
            return source_name

        if dataset in cls._universe_followers:
            universe_source = cls._resolve_name("universe")
            if dataset in cls._source_classes[universe_source].SUPPORTED_DATASETS:
                return universe_source

        if dataset in cls._source_classes[default_name].SUPPORTED_DATASETS:
            return default_name
        return cls._default_bindings[dataset]

    @classmethod
    def resolve(cls, dataset: str) -> tuple[str, MarketDataSourceBase]:
        """原子地取得有效来源名和实例，供一次请求固定使用。"""
        source_name = cls._resolve_name(dataset)
        if source_name not in cls._instances:
            cls._instances[source_name] = cls._source_classes[source_name]()
        return source_name, cls._instances[source_name]

    @classmethod
    def get_data_source(cls, dataset: str) -> MarketDataSourceBase:
        """获取数据集当前来源实例。"""
        return cls.resolve(dataset)[1]

    @classmethod
    def reconfigure(cls, bindings: Dict[str, str]) -> None:
        """完整校验后原子应用显式绑定；非法项不会造成部分更新。"""
        if not isinstance(bindings, dict):
            raise MarketDataSourceConfigurationError("MARKET_DATA_BINDINGS must be a JSON object")

        validated: Dict[str, str] = {}
        for dataset, source_name in bindings.items():
            if dataset in cls._derived_bindings:
                raise MarketDataSourceConfigurationError(
                    f"{dataset} 跟随 {cls._derived_bindings[dataset]} 的来源，不可单独绑定"
                )
            if dataset not in cls._default_bindings:
                raise MarketDataSourceConfigurationError(f"unknown market dataset in bindings: {dataset!r}")
            if not isinstance(source_name, str):
                raise MarketDataSourceConfigurationError(f"source for {dataset!r} must be a string")
            source_name = source_name.strip().lower()
            cls._validate_source_name(source_name, f"MARKET_DATA_BINDINGS[{dataset!r}]")
            if dataset not in cls._source_classes[source_name].SUPPORTED_DATASETS:
                raise MarketDataSourceConfigurationError(
                    f"market dataset {dataset!r} is not supported by source {source_name!r}"
                )
            validated[dataset] = source_name

        if settings.DEFAULT_MARKET_DATA_SOURCE.strip().lower() == "tdxaidata" and any(
            name != "tdxaidata" for name in validated.values()
        ):
            raise MarketDataSourceConfigurationError("tdxaidata full switch forbids mixed source bindings")
        previous = cls._explicit_bindings
        cls._explicit_bindings = validated
        try:
            board_sources = {cls._resolve_name(dataset) for dataset in cls._board_datasets}
            if len(board_sources) > 1:
                raise MarketDataSourceConfigurationError(
                    "板块目录、成分股与板块日线须使用同一来源（同一套板块代码），"
                    f"当前解析为 {sorted(board_sources)}，请让 universe、members、plate_index 同源"
                )
            cls.current_bindings()
        except MarketDataSourceConfigurationError:
            cls._explicit_bindings = previous
            raise

    @classmethod
    def current_bindings(cls) -> Dict[str, str]:
        """返回所有数据集当前实际解析到的来源。"""
        return {dataset: cls._resolve_name(dataset) for dataset in (*cls._default_bindings, *cls._derived_bindings)}

    @classmethod
    async def aclose(cls) -> None:
        """释放具备异步关闭接口的数据源资源。"""
        for source_name, instance in tuple(cls._instances.items()):
            close = getattr(instance, "aclose", None)
            if close is not None:
                await close()
                cls._instances.pop(source_name, None)


def _load_bindings_from_settings() -> None:
    raw = settings.MARKET_DATA_BINDINGS
    if not raw:
        return
    try:
        bindings = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MarketDataSourceConfigurationError("MARKET_DATA_BINDINGS must contain valid JSON") from exc
    MarketDataSourceFactory.reconfigure(bindings)


_load_bindings_from_settings()
MarketDataSourceFactory.current_bindings()
