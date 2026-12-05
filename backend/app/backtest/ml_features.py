"""ML 模型工场 P0: 特征/标签层 (纯数据工程, 不含模型)。

纪律 (与挖掘/GP 进化同一口径):
- 特征只允许回看型指标 (point-in-time): 调用方必须多载预热历史, 本模块只裁剪
  输出窗口, 绝不为历史行回填未来信息。
- 标签是唯一未来信息: _fwd_{h}d / _label_{h}d / _target_date_{h}d 全部按全局
  交易日轴 join 锚定; 目标行缺失 (停牌/退市/超出轴) → null, 绝不按 symbol shift。
  标签列永不进入特征矩阵。
- purged walk-forward: train/test 之间 purge=horizon, test 之后 embargo≥horizon;
  训练帧中标签锚定日超过 train_end 的行必须剔除 (train_frame_for_fold)。
- 保留窗 (train_holdout_split) 只在最终裁决时碰一次, 不进入任何调参循环。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date

import polars as pl

from app.backtest.factor import FactorBacktestService
from app.backtest.mining import (
    ValidationFold,
    _make_validation_fold,
    _train_panel_for_fold,
)
from app.factors.registry import (
    RAW_CLOSE_FACTORS,
    factor_calculation_order,
    missing_factor_ids,
)
from app.indicators.pipeline import ENRICHED_STORAGE_COLS

DEFAULT_HORIZONS: tuple[int, ...] = (5, 10, 20)

_BASE_REQUIRED_COLUMNS = frozenset({
    "symbol", "date", "open", "high", "low", "close", "volume",
})


def _sorted_unique_dates(trading_dates: Sequence[date]) -> tuple[date, ...]:
    dates = tuple(sorted(set(trading_dates)))
    if not dates:
        raise ValueError("trading_dates must not be empty")
    return dates


def build_feature_matrix(
    panel: pl.DataFrame,
    factor_names: Sequence[str],
    *,
    start: date,
    end: date,
) -> pl.DataFrame:
    """从含预热历史的 enriched 面板物化 point-in-time 特征矩阵。

    输入须含完整回看历史 (调用方按因子预热需求多载); 输出只保留
    date ∈ [start, end] 且 close 有效的行。缺列、乱序/重复键、未知因子或
    无法物化的因子一律 ValueError (fail-closed, 不静默降级)。
    """
    names = tuple(str(name) for name in factor_names)
    if not names:
        raise ValueError("factor_names must not be empty")
    if len(set(names)) != len(names):
        raise ValueError("factor_names must not contain duplicates")
    unknown = missing_factor_ids(names)
    if unknown:
        raise ValueError(f"unknown factors: {unknown}")
    if start > end:
        raise ValueError("start must not be after end")
    missing = sorted(_BASE_REQUIRED_COLUMNS - set(panel.columns))
    if missing:
        raise ValueError(f"feature panel is missing required columns: {missing}")

    ordered = factor_calculation_order(names)
    required = set(ordered)
    if required & RAW_CLOSE_FACTORS:
        required.add("raw_close")
    enriched_needed = (required & set(ENRICHED_STORAGE_COLS)) - _BASE_REQUIRED_COLUMNS
    missing_enriched = sorted(enriched_needed - set(panel.columns))
    if missing_enriched:
        raise ValueError(
            f"feature panel is missing enriched dependency columns: {missing_enriched}"
        )

    symbol = pl.col("symbol")
    day = pl.col("date")
    previous_symbol = symbol.shift(1)
    previous_day = day.shift(1)
    invalid_key = panel.select(
        (
            symbol.is_null()
            | day.is_null()
            | (symbol < previous_symbol).fill_null(False)
            | (
                (symbol == previous_symbol)
                & (day <= previous_day)
            ).fill_null(False)
        ).any()
    ).item()
    if invalid_key:
        raise ValueError(
            "feature panel requires non-null, unique symbol/date keys "
            "sorted by symbol and strictly increasing date"
        )

    missing_factors = set(names) - set(panel.columns)
    computed = (
        FactorBacktestService._compute_missing_factors(
            panel,
            missing_factors,
            assume_sorted=True,
        )
        if missing_factors
        else panel
    )
    unavailable = sorted(set(names) - set(computed.columns))
    if unavailable:
        raise ValueError(f"factors cannot be materialized from panel: {unavailable}")

    return computed.filter(
        (pl.col("date") >= start)
        & (pl.col("date") <= end)
        & pl.col("close").is_not_null()
        & (pl.col("close") > 0)
    ).select([
        "symbol",
        "date",
        "close",
        *(
            pl.col(name).cast(pl.Float32, strict=False).alias(name)
            for name in names
        ),
    ])


def attach_forward_labels(
    panel: pl.DataFrame,
    *,
    trading_dates: Sequence[date],
    horizons: Sequence[int] = DEFAULT_HORIZONS,
) -> pl.DataFrame:
    """按全局交易日轴生成前向收益标签 (唯一未来信息, 永不进入特征)。

    每个 horizon 生成三列:
    - _fwd_{h}d: 目标日 close / 当日 close - 1 (前复权口径, Float32);
    - _label_{h}d: 按 date 截面 rank/count ∈ (0, 1] (average 法, 离群值不扭曲他人秩);
    - _target_date_{h}d: 标签锚定日。
    目标行缺失 (停牌/退市/超出交易轴) → 标签为 null, 绝不按 symbol shift 错配。
    """
    missing = sorted({"symbol", "date", "close"} - set(panel.columns))
    if missing:
        raise ValueError(f"label panel is missing required columns: {missing}")
    if panel.select(pl.struct("symbol", "date").n_unique()).item() != panel.height:
        raise ValueError("label panel requires unique symbol/date keys")
    if panel.select(
        (pl.col("close").is_null() | (pl.col("close") <= 0)).any()
    ).item():
        raise ValueError("label panel contains invalid close rows")
    horizon_values = tuple(int(value) for value in horizons)
    if not horizon_values:
        raise ValueError("horizons must not be empty")
    if len(set(horizon_values)) != len(horizon_values):
        raise ValueError("horizons must not contain duplicates")
    if any(value <= 0 for value in horizon_values):
        raise ValueError("horizons must be positive")
    dates = _sorted_unique_dates(trading_dates)
    date_dtype = panel.schema["date"]

    prices = panel.select("symbol", "date", "close")
    result = panel
    for horizon in horizon_values:
        fwd_col = f"_fwd_{horizon}d"
        label_col = f"_label_{horizon}d"
        target_col = f"_target_date_{horizon}d"
        if {fwd_col, label_col, target_col} & set(result.columns):
            raise ValueError(f"label columns for horizon {horizon} already exist")
        if len(dates) > horizon:
            date_map = pl.DataFrame(
                {"date": dates[:-horizon], target_col: dates[horizon:]},
                schema={"date": date_dtype, target_col: date_dtype},
            )
        else:
            date_map = pl.DataFrame(schema={"date": date_dtype, target_col: date_dtype})
        lookup = prices.select(
            "symbol",
            pl.col("date").alias(target_col),
            pl.col("close").alias("_target_close"),
        )
        labels = (
            prices.join(date_map, on="date", how="left", maintain_order="left")
            .join(lookup, on=["symbol", target_col], how="left", maintain_order="left")
            .select(
                "symbol",
                "date",
                pl.when(pl.col("_target_close").is_not_null())
                .then(pl.col("_target_close") / pl.col("close") - 1.0)
                .otherwise(None)
                .cast(pl.Float32)
                .alias(fwd_col),
                target_col,
            )
            .with_columns(
                (
                    pl.col(fwd_col).rank(method="average").over("date")
                    / pl.col(fwd_col).count().over("date")
                ).cast(pl.Float32).alias(label_col)
            )
        )
        result = result.join(
            labels.select("symbol", "date", fwd_col, label_col, target_col),
            on=["symbol", "date"],
            how="left",
            maintain_order="left",
        )
    return result


def purged_walk_forward(
    trading_dates: Sequence[date],
    *,
    horizon: int,
    train_bars: int,
    test_bars: int,
    step_bars: int | None = None,
    embargo_bars: int | None = None,
) -> tuple[ValidationFold, ...]:
    """滚动 purged walk-forward 切窗 (交易日轴, 非日历日)。

    每折 train → purge(=horizon) → test → embargo(≥horizon)。purge 间隙保证
    训练标签的锚定日不落入测试窗; embargo 阻断测试窗与下一折训练窗的序列相关。
    step_bars 默认 test_bars (测试窗互不重叠)。确定性: 相同输入重复调用结果相同。
    """
    if horizon <= 0:
        raise ValueError("horizon must be positive")
    if train_bars <= 0 or test_bars <= 0:
        raise ValueError("train_bars and test_bars must be positive")
    step = test_bars if step_bars is None else step_bars
    if step <= 0:
        raise ValueError("step_bars must be positive")
    extra_embargo = 0 if embargo_bars is None else embargo_bars
    if extra_embargo < 0:
        raise ValueError("embargo_bars must not be negative")
    embargo = max(horizon, extra_embargo)
    labels = tuple(value.isoformat() for value in _sorted_unique_dates(trading_dates))
    required = train_bars + horizon + test_bars
    if len(labels) < required:
        raise ValueError(
            "insufficient trading bars for purged walk-forward: "
            f"need at least {required}, got {len(labels)}"
        )
    folds: list[ValidationFold] = []
    start = 0
    index = 0
    while start + required <= len(labels):
        folds.append(_make_validation_fold(
            labels,
            level="outer",
            outer_index=index,
            inner_index=None,
            train_start=start,
            train_bars=train_bars,
            test_bars=test_bars,
            purge_bars=horizon,
            embargo_bars=embargo,
        ))
        index += 1
        start += step
    return tuple(folds)


def train_holdout_split(
    trading_dates: Sequence[date],
    *,
    holdout_ratio: float = 0.25,
    min_holdout_days: int = 20,
    min_train_days: int = 100,
) -> tuple[tuple[date, ...], tuple[date, ...]]:
    """按交易日轴切训练/保留窗 (与 GP 进化同一纪律)。

    n_holdout = max(min_holdout_days, round(n * holdout_ratio)); 训练窗不足
    min_train_days 时抛错。保留窗只在最终裁决时碰一次, 不进入任何调参循环。
    """
    if not 0.0 < holdout_ratio < 1.0:
        raise ValueError("holdout_ratio must be in (0, 1)")
    if min_holdout_days <= 0 or min_train_days <= 0:
        raise ValueError("min_holdout_days and min_train_days must be positive")
    dates = _sorted_unique_dates(trading_dates)
    n_holdout = max(min_holdout_days, round(len(dates) * holdout_ratio))
    n_train = len(dates) - n_holdout
    if n_train < min_train_days:
        raise ValueError(
            "insufficient trading bars for train/holdout split: "
            f"need at least {min_train_days + n_holdout}, got {len(dates)}"
        )
    return dates[:n_train], dates[n_train:]


def train_frame_for_fold(
    panel: pl.DataFrame,
    fold: ValidationFold,
    *,
    horizon: int,
) -> pl.DataFrame:
    """取折内训练帧, 剔除标签锚定日超过 train_end 的行。

    复用挖掘的 _train_panel_for_fold: 先把 _target_date_{h}d 别名成它识别的
    _target_date 列名, 裁剪后还原原列名。
    """
    if horizon <= 0:
        raise ValueError("horizon must be positive")
    target_col = f"_target_date_{horizon}d"
    if "date" not in panel.columns or target_col not in panel.columns:
        raise ValueError(f"panel is missing date or label endpoint column: {target_col}")
    if "_target_date" in panel.columns:
        raise ValueError("panel must not contain a reserved _target_date column")
    train = _train_panel_for_fold(
        panel.rename({target_col: "_target_date"}),
        "date",
        fold,
    )
    return train.rename({"_target_date": target_col})
