"""ML 模型工场 P2: lang="ml" 自定义因子编译器 (模型引用 → 截面预测列)。

formula 是规范化 JSON 模型引用 (model_path/model_sha256/train_end/feature_names/
horizon/asset_type/algorithm_version), 由模型工场发布端点生成:
- 编译期只做 JSON 校验 + 模型文件哈希校验, 不加载 lightgbm (主进程注册/发布
  不加载 ML 栈, 与 P1 训练纪律一致); Booster 在首次 frame_transform 时懒加载。
- fail-closed: date ≤ train_end 的行恒为 null (固定模型只对训练截止之后的日期
  有效, 杜绝挖掘漏斗样本内污染); 全特征 null 行 → null (部分 NaN 允许, 模型
  训练时即含 NaN); 缺 date/特征列 → 返回 None (与 DSL E013 同口径)。
- 模型身份 (sha256) 编入 formula_text → 内容寻址缓存键与挖掘快照比较天然
  覆盖模型变化, 缓存/快照模块无需感知 ml 档。
- 推理逐行独立 (cross_sectional=False), 挖掘可按 symbol 分批。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

import polars as pl

from app.config import settings
from app.factors.dsl import FACTOR_COLUMN
from app.factors.registry import missing_factor_ids, registry_cache_revision

_MODEL_PATH_PATTERN = re.compile(
    r"^research/ml_train/runs/[A-Za-z0-9_-]{1,64}/model\.txt$"
)
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_REQUIRED_KEYS = (
    "algorithm_version",
    "asset_type",
    "feature_names",
    "horizon",
    "model_path",
    "model_sha256",
    "train_end",
)
_MAX_FEATURES = 40


@dataclass(frozen=True)
class MlModelError:
    code: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


def _fail(code: str, message: str, text: str) -> CompiledMlModel:
    return CompiledMlModel(
        ok=False, errors=[MlModelError(code, message)], formula_text=text
    )


@dataclass
class CompiledMlModel:
    """与 DSL/Python 编译产物同形 (ok/errors/dependencies/frame_transform)。"""

    ok: bool
    errors: list[MlModelError] = field(default_factory=list)
    dependencies: frozenset[str] = frozenset()
    referenced_factors: tuple[str, ...] = ()
    warmup_bars: int = 1
    cross_sectional: bool = False
    formula_text: str = ""
    input_windows: tuple[tuple[str, int], ...] = ()
    feature_names: tuple[str, ...] = ()
    train_end: date | None = None
    model_path: str = ""
    asset_type: str = "stock"
    _booster: Any = field(default=None, repr=False, compare=False)

    def frame_transform(self, frame: pl.DataFrame) -> pl.DataFrame | None:
        if not self.ok:
            return None
        required = {"date", *self.feature_names}
        if not required.issubset(frame.columns):
            return None
        if frame.is_empty():
            return frame.with_columns(
                pl.lit(None).cast(pl.Float64).alias(FACTOR_COLUMN)
            )
        if self._booster is None:
            import lightgbm as lgb  # 懒加载: 只有物化/预测才加载 ML 栈

            self._booster = lgb.Booster(
                model_file=str(Path(settings.data_dir) / self.model_path)
            )
        preds = self._booster.predict(frame.select(self.feature_names).to_numpy())
        all_null = pl.sum_horizontal(
            [pl.col(name).is_null() for name in self.feature_names]
        ) == len(self.feature_names)
        in_sample = pl.col("date") <= pl.lit(self.train_end)
        return frame.with_columns(
            pl.Series(FACTOR_COLUMN, preds, dtype=pl.Float64)
        ).with_columns(
            pl.when(all_null | in_sample)
            .then(None)
            .otherwise(pl.col(FACTOR_COLUMN))
            .alias(FACTOR_COLUMN)
        )


def compile_ml_model(formula: str) -> CompiledMlModel:
    """解析并校验模型引用 (fail-closed); 不加载 Booster。"""
    text = str(formula or "")
    try:
        ref = json.loads(text)
    except ValueError:
        return _fail("ML001", "模型引用不是合法 JSON", text)
    if not isinstance(ref, dict):
        return _fail("ML001", "模型引用必须是 JSON 对象", text)
    missing = [key for key in _REQUIRED_KEYS if key not in ref]
    if missing:
        return _fail("ML002", f"模型引用缺少字段: {missing}", text)

    model_path = ref["model_path"]
    if not isinstance(model_path, str) or not _MODEL_PATH_PATTERN.fullmatch(model_path):
        return _fail(
            "ML002",
            "model_path 非法 (只允许 research/ml_train/runs/<run_id>/model.txt)",
            text,
        )
    model_sha256 = ref["model_sha256"]
    if not isinstance(model_sha256, str) or not _SHA256_PATTERN.fullmatch(model_sha256):
        return _fail("ML002", "model_sha256 必须是 64 位小写十六进制", text)
    try:
        train_end = date.fromisoformat(str(ref["train_end"]))
    except ValueError:
        return _fail("ML002", f"train_end 非法日期: {ref['train_end']}", text)
    raw_features = ref["feature_names"]
    if (
        not isinstance(raw_features, list)
        or not all(isinstance(name, str) and name for name in raw_features)
    ):
        return _fail("ML002", "feature_names 必须是非空字符串列表", text)
    features = tuple(raw_features)
    if not 2 <= len(features) <= _MAX_FEATURES:
        return _fail("ML002", f"feature_names 数量必须在 [2,{_MAX_FEATURES}] 内", text)
    if len(set(features)) != len(features):
        return _fail("ML002", "feature_names 不能包含重复因子", text)
    unknown = missing_factor_ids(features)
    if unknown:
        return _fail("ML005", f"未知因子: {unknown}", text)
    horizon = ref["horizon"]
    if isinstance(horizon, bool) or not isinstance(horizon, int) or not 1 <= horizon <= 20:
        return _fail("ML002", "horizon 必须是 [1,20] 内整数", text)
    asset_type = ref["asset_type"]
    if asset_type not in ("stock", "etf"):
        return _fail("ML002", f"asset_type 必须是 stock/etf: {asset_type}", text)
    algorithm_version = ref["algorithm_version"]
    if not isinstance(algorithm_version, str) or not algorithm_version:
        return _fail("ML002", "algorithm_version 必须是非空字符串", text)

    path = Path(settings.data_dir) / model_path
    try:
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return _fail("ML003", f"模型文件不存在或不可读: {model_path}", text)
    if actual != model_sha256:
        return _fail("ML004", "模型文件哈希与引用不符 (模型已变更或损坏)", text)

    return CompiledMlModel(
        ok=True,
        dependencies=frozenset(features),
        referenced_factors=features,
        formula_text=text,
        feature_names=features,
        train_end=train_end,
        model_path=model_path,
        asset_type=asset_type,
    )


@lru_cache(maxsize=256)
def _compile_cached(text: str, revision: int | None) -> CompiledMlModel:
    return compile_ml_model(text)


def compile_ml_model_cached(text: str) -> CompiledMlModel:
    """进程内编译缓存 (注册表修订号驱动失效, 与 DSL/Python 同模式)。"""
    return _compile_cached(text, registry_cache_revision())