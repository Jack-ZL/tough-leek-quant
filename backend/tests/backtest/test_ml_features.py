from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta

import polars as pl
import pytest

from app.backtest.ml_features import (
    DEFAULT_HORIZONS,
    attach_forward_labels,
    build_feature_matrix,
    purged_walk_forward,
    train_frame_for_fold,
    train_holdout_split,
)


def _dates(count: int, *, first: date = date(2024, 1, 2)) -> list[date]:
    return [first + timedelta(days=offset) for offset in range(count)]


def _enriched_panel(
    symbols: Sequence[str],
    dates: Sequence[date],
    *,
    missing_rows: frozenset[tuple[str, date]] = frozenset(),
) -> pl.DataFrame:
    """确定性合成 enriched 面板: 价格按全局轴索引生成, 停牌缺行不移动价格。"""
    rows = []
    for symbol_id, symbol in enumerate(symbols):
        for day_id, day in enumerate(dates):
            if (symbol, day) in missing_rows:
                continue
            close = 10.0 + symbol_id * 5.0 + day_id * 0.1
            rows.append({
                "symbol": symbol,
                "date": day,
                "open": close - 0.05,
                "high": close + 0.1,
                "low": close - 0.1,
                "close": close,
                "volume": 1000.0 + day_id,
                "amount": close * (1000.0 + day_id),
                "turnover_rate": 1.0 + day_id / 100.0,
            })
    return pl.DataFrame(rows).sort(["symbol", "date"])


def _label_panel() -> tuple[pl.DataFrame, list[date]]:
    """手算标签样本: B 在 d2 停牌, C 在 d5 有十倍离群收益, D 与 A 完全同价。"""
    dates = _dates(6)
    closes = {
        "A": [10.0, 11.0, 12.0, 13.0, 14.0, 15.0],
        "B": [20.0, 21.0, None, 23.0, 24.0, 25.0],
        "C": [5.0, 5.0, 5.0, 5.0, 5.0, 50.0],
        "D": [10.0, 11.0, 12.0, 13.0, 14.0, 15.0],
    }
    rows = []
    for symbol, series in closes.items():
        for day, close in zip(dates, series, strict=True):
            if close is None:
                continue
            rows.append({"symbol": symbol, "date": day, "close": close})
    return pl.DataFrame(rows).sort(["symbol", "date"]), dates


def _row(frame: pl.DataFrame, symbol: str, day: date) -> dict:
    return frame.filter(
        (pl.col("symbol") == symbol) & (pl.col("date") == day)
    ).row(0, named=True)


def test_feature_matrix_is_point_in_time_under_future_tampering_and_truncation() -> None:
    dates = _dates(60)
    symbols = ["000001.SZ", "000002.SZ", "600000.SH"]
    panel = _enriched_panel(symbols, dates)
    factors = ["change_pct", "momentum_20d"]
    start, end = dates[25], dates[45]

    baseline = build_feature_matrix(panel, factors, start=start, end=end)
    assert baseline.columns == ["symbol", "date", "close", *factors]
    assert baseline["date"].min() == start
    assert baseline["date"].max() == end
    assert baseline.schema["change_pct"] == pl.Float32
    assert baseline.schema["momentum_20d"] == pl.Float32
    assert not baseline.select(pl.col(factors).is_null().any()).row(0)[0]

    cut = dates[35]
    tampered = panel.with_columns(
        pl.when(pl.col("date") > cut)
        .then(pl.col("close") * 3.0)
        .otherwise(pl.col("close"))
        .alias("close")
    )
    tampered_matrix = build_feature_matrix(tampered, factors, start=start, end=end)
    assert tampered_matrix.filter(pl.col("date") <= cut).equals(
        baseline.filter(pl.col("date") <= cut)
    )

    truncated = panel.filter(pl.col("date") <= cut)
    truncated_matrix = build_feature_matrix(truncated, factors, start=start, end=cut)
    assert truncated_matrix.equals(baseline.filter(pl.col("date") <= cut))


def test_forward_labels_use_global_axis_and_null_on_missing_target() -> None:
    panel, dates = _label_panel()
    result = attach_forward_labels(panel, trading_dates=dates, horizons=(2,))

    assert result.schema["_fwd_2d"] == pl.Float32
    assert result.schema["_label_2d"] == pl.Float32
    assert result.height == panel.height

    a0 = _row(result, "A", dates[0])
    assert a0["_target_date_2d"] == dates[2]
    assert a0["_fwd_2d"] == pytest.approx(12.0 / 10.0 - 1.0, abs=1e-6)

    # B 在 d2 停牌: 目标行缺失 → null, 不得按 symbol shift 错配到 d3。
    b0 = _row(result, "B", dates[0])
    assert b0["_target_date_2d"] == dates[2]
    assert b0["_fwd_2d"] is None
    assert b0["_label_2d"] is None
    b1 = _row(result, "B", dates[1])
    assert b1["_fwd_2d"] == pytest.approx(23.0 / 21.0 - 1.0, abs=1e-6)

    # 超出交易轴 → 三列全 null。
    a4 = _row(result, "A", dates[4])
    assert a4["_target_date_2d"] is None
    assert a4["_fwd_2d"] is None
    assert a4["_label_2d"] is None

    # 截面 rank/count ∈ (0, 1]; A/D 并列取 average 秩 2.5/3。
    labels = result.get_column("_label_2d").drop_nulls()
    assert labels.min() > 0.0
    assert labels.max() <= 1.0
    assert a0["_label_2d"] == pytest.approx(2.5 / 3.0, abs=1e-6)
    assert _row(result, "D", dates[0])["_label_2d"] == pytest.approx(2.5 / 3.0, abs=1e-6)
    assert _row(result, "C", dates[0])["_label_2d"] == pytest.approx(1.0 / 3.0, abs=1e-6)

    # d3: 4 个有效值 (A/D 并列), C 的十倍离群收益只占据最高秩, 不扭曲他人秩。
    c3 = _row(result, "C", dates[3])
    assert c3["_fwd_2d"] == pytest.approx(9.0, abs=1e-6)
    assert c3["_label_2d"] == pytest.approx(1.0, abs=1e-6)
    assert _row(result, "A", dates[3])["_label_2d"] == pytest.approx(2.5 / 4.0, abs=1e-6)
    assert _row(result, "D", dates[3])["_label_2d"] == pytest.approx(2.5 / 4.0, abs=1e-6)
    assert _row(result, "B", dates[3])["_label_2d"] == pytest.approx(1.0 / 4.0, abs=1e-6)

    # 全 null 截面 (d4/d5) 的标签保持 null。
    tail = result.filter(pl.col("date") >= dates[4])
    assert tail["_fwd_2d"].null_count() == tail.height
    assert tail["_label_2d"].null_count() == tail.height


def test_default_horizons_and_beyond_axis_nulls() -> None:
    panel, dates = _label_panel()
    result = attach_forward_labels(panel, trading_dates=dates)
    for horizon in DEFAULT_HORIZONS:
        assert f"_fwd_{horizon}d" in result.columns
        assert f"_label_{horizon}d" in result.columns
        assert f"_target_date_{horizon}d" in result.columns
    # 轴长 6: h=5 只有 d0 有目标; h=10/20 全部超出轴。
    assert result["_fwd_5d"].null_count() == result.height - 4
    assert result["_fwd_10d"].null_count() == result.height
    assert result["_fwd_20d"].null_count() == result.height


def test_attach_forward_labels_fail_closed() -> None:
    panel, dates = _label_panel()
    with pytest.raises(ValueError, match="required columns"):
        attach_forward_labels(panel.drop("close"), trading_dates=dates)
    with pytest.raises(ValueError, match="unique"):
        attach_forward_labels(
            pl.concat([panel, panel.head(1)]).sort(["symbol", "date"]),
            trading_dates=dates,
        )
    with pytest.raises(ValueError, match="invalid close"):
        attach_forward_labels(
            panel.with_columns(pl.lit(0.0).alias("close")),
            trading_dates=dates,
        )
    with pytest.raises(ValueError, match="empty"):
        attach_forward_labels(panel, trading_dates=dates, horizons=())
    with pytest.raises(ValueError, match="positive"):
        attach_forward_labels(panel, trading_dates=dates, horizons=(0,))
    with pytest.raises(ValueError, match="duplicates"):
        attach_forward_labels(panel, trading_dates=dates, horizons=(5, 5))
    with pytest.raises(ValueError, match="trading_dates"):
        attach_forward_labels(panel, trading_dates=[])
    labeled = attach_forward_labels(panel, trading_dates=dates, horizons=(2,))
    with pytest.raises(ValueError, match="already exist"):
        attach_forward_labels(labeled, trading_dates=dates, horizons=(2,))


def test_purged_walk_forward_gaps_embargo_and_determinism() -> None:
    dates = _dates(120)
    labels = [value.isoformat() for value in dates]
    kwargs = {"horizon": 5, "train_bars": 60, "test_bars": 20, "step_bars": 20}

    folds = purged_walk_forward(dates, **kwargs)
    assert len(folds) == 2
    first, second = folds
    assert first.train_labels == tuple(labels[0:60])
    assert first.purge_labels == tuple(labels[60:65])
    assert first.test_labels == tuple(labels[65:85])
    assert first.embargo_labels == tuple(labels[85:90])
    assert second.train_labels == tuple(labels[20:80])
    assert second.test_labels == tuple(labels[85:105])

    # train_end 与 test_start 之间恰好隔 horizon 个交易日 (purge 间隙)。
    gap = labels.index(first.test_start) - labels.index(first.train_end) - 1
    assert gap == 5

    # 确定性: 重复调用逐折相等; step 默认等于 test_bars。
    assert purged_walk_forward(dates, **kwargs) == folds
    assert purged_walk_forward(dates, horizon=5, train_bars=60, test_bars=20) == folds

    # embargo 取 max(horizon, 显式值)。
    wide = purged_walk_forward(
        dates, horizon=5, train_bars=60, test_bars=20, embargo_bars=10
    )
    assert len(wide[0].embargo_labels) == 10
    narrow = purged_walk_forward(
        dates, horizon=5, train_bars=60, test_bars=20, embargo_bars=2
    )
    assert len(narrow[0].embargo_labels) == 5

    # 末折 embargo 被剩余轴截断。
    tail = purged_walk_forward(dates[:88], horizon=5, train_bars=60, test_bars=20)
    assert len(tail) == 1
    assert len(tail[0].embargo_labels) == 3

    with pytest.raises(ValueError, match="insufficient"):
        purged_walk_forward(dates[:84], horizon=5, train_bars=60, test_bars=20)
    for bad in (
        {"horizon": 0},
        {"train_bars": 0},
        {"test_bars": 0},
        {"step_bars": 0},
        {"embargo_bars": -1},
    ):
        params = {"horizon": 5, "train_bars": 60, "test_bars": 20} | bad
        with pytest.raises(ValueError):
            purged_walk_forward(dates, **params)


def test_train_frame_for_fold_drops_labels_anchored_beyond_train_end() -> None:
    dates = _dates(120)
    panel = _enriched_panel(["000001.SZ", "000002.SZ"], dates)
    features = build_feature_matrix(
        panel, ["change_pct"], start=dates[0], end=dates[-1]
    )
    labeled = attach_forward_labels(features, trading_dates=dates, horizons=(5,))
    fold = purged_walk_forward(dates, horizon=5, train_bars=60, test_bars=20)[0]

    train = train_frame_for_fold(labeled, fold, horizon=5)
    assert "_target_date_5d" in train.columns
    assert "_target_date" not in train.columns
    # train_end = dates[59]; dates[55..59] 的标签锚定日超出 train_end, 必须剔除。
    assert train["date"].max() == dates[54]
    assert train["_target_date_5d"].max() == dates[59]
    assert set(train["date"].unique().to_list()) == set(dates[:55])

    with pytest.raises(ValueError, match="_target_date_10d"):
        train_frame_for_fold(labeled, fold, horizon=10)
    with pytest.raises(ValueError, match="reserved"):
        train_frame_for_fold(
            labeled.with_columns(pl.col("_target_date_5d").alias("_target_date")),
            fold,
            horizon=5,
        )


def test_train_holdout_split_discipline() -> None:
    dates = _dates(200)
    train, holdout = train_holdout_split(dates)
    assert len(train) == 150
    assert len(holdout) == 50
    assert train[-1] < holdout[0]
    assert train + holdout == tuple(dates)

    # min_holdout_days 兜底: round(200*0.05)=10 → 取 20。
    small_train, small_holdout = train_holdout_split(dates, holdout_ratio=0.05)
    assert len(small_holdout) == 20
    assert len(small_train) == 180

    with pytest.raises(ValueError, match="insufficient"):
        train_holdout_split(_dates(100))
    with pytest.raises(ValueError, match="holdout_ratio"):
        train_holdout_split(dates, holdout_ratio=0.0)
    with pytest.raises(ValueError, match="holdout_ratio"):
        train_holdout_split(dates, holdout_ratio=1.0)
    with pytest.raises(ValueError, match="trading_dates"):
        train_holdout_split([])


def test_build_feature_matrix_fail_closed_on_bad_inputs() -> None:
    dates = _dates(40)
    panel = _enriched_panel(["000001.SZ", "000002.SZ"], dates)
    start, end = dates[25], dates[35]

    with pytest.raises(ValueError, match="required columns"):
        build_feature_matrix(panel.drop("volume"), ["change_pct"], start=start, end=end)
    with pytest.raises(ValueError, match="sorted"):
        build_feature_matrix(panel.reverse(), ["change_pct"], start=start, end=end)
    with pytest.raises(ValueError, match="unique"):
        build_feature_matrix(
            pl.concat([panel, panel.head(1)]).sort(["symbol", "date"]),
            ["change_pct"],
            start=start,
            end=end,
        )
    with pytest.raises(ValueError, match="unknown factors"):
        build_feature_matrix(panel, ["no_such_factor"], start=start, end=end)
    with pytest.raises(ValueError, match="enriched dependency"):
        build_feature_matrix(panel, ["vwap_bias"], start=start, end=end)
    with pytest.raises(ValueError, match="enriched dependency"):
        build_feature_matrix(
            panel.drop("turnover_rate"), ["turnover_rate"], start=start, end=end
        )
    with pytest.raises(ValueError, match="empty"):
        build_feature_matrix(panel, [], start=start, end=end)
    with pytest.raises(ValueError, match="duplicates"):
        build_feature_matrix(
            panel, ["change_pct", "change_pct"], start=start, end=end
        )
    with pytest.raises(ValueError, match="start"):
        build_feature_matrix(panel, ["change_pct"], start=end, end=start)


def test_feature_matrix_filters_warmup_and_invalid_close() -> None:
    dates = _dates(40)
    panel = _enriched_panel(["000001.SZ"], dates)
    matrix = build_feature_matrix(
        panel, ["change_pct"], start=dates[10], end=dates[30]
    )
    assert matrix["date"].min() == dates[10]
    assert matrix["date"].max() == dates[30]
    assert matrix.height == 21

    for invalid in (None, 0.0):
        broken = panel.with_columns(
            pl.when(pl.col("date") == dates[15])
            .then(invalid)
            .otherwise(pl.col("close"))
            .alias("close")
        )
        filtered = build_feature_matrix(
            broken, ["change_pct"], start=dates[10], end=dates[30]
        )
        assert dates[15] not in filtered["date"].to_list()
        assert filtered.height == 20
