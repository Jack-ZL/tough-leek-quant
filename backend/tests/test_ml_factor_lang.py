"""ML 模型工场 P2: lang="ml" 因子档契约测试。

验收对象 (ml-workbench-p2-plan): 模型引用编译 fail-closed、≤train_end 恒 null、
内容寻址缓存键覆盖模型身份 (CONTRIBUTING §6.1/§9: 命中/失效都要测)。
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from app.config import settings
from app.factors import materialize_cache
from app.factors.ml_model import compile_ml_model
from app.factors.registry import _active_registry, unregister_factor
from app.factors.store import register_definition, to_spec

_FEATURES = ("change_pct", "momentum_20d")


@pytest.fixture(autouse=True)
def _isolated_ml_env(tmp_path: Path, monkeypatch):
    """模型/缓存写临时目录; 用例后注销 uf_ml_* 注册表残留 (进程级全局)。"""
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    materialize_cache.invalidate(disk=True)
    yield
    for fid in [k for k in _active_registry() if k.startswith("uf_ml_")]:
        unregister_factor(fid)
    materialize_cache.invalidate(disk=True)


def _make_model(run_id: str = "mltest", seed: int = 7) -> tuple[str, str]:
    """训练微型 LightGBM 模型写入 research 目录; 返回 (相对路径, sha256)。"""
    import lightgbm as lgb

    rng = np.random.default_rng(seed)
    n = 400
    x = rng.normal(size=(n, 2))
    y = x[:, 0] * 0.5 + x[:, 1] * 0.3 + rng.normal(scale=0.1, size=n)
    booster = lgb.train(
        {
            "objective": "regression",
            "num_leaves": 7,
            "num_threads": 1,
            "verbose": -1,
            "seed": seed,
            "deterministic": True,
            "force_row_wise": True,
        },
        lgb.Dataset(x, label=y, feature_name=list(_FEATURES)),
        num_boost_round=5,
    )
    rel = f"research/ml_train/runs/{run_id}/model.txt"
    path = Path(settings.data_dir) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    booster.save_model(str(path))
    return rel, hashlib.sha256(path.read_bytes()).hexdigest()


def _ref(model_path: str, sha: str, train_end: str = "2024-12-31", **overrides) -> str:
    payload = {
        "algorithm_version": "ml-train-v1",
        "asset_type": "stock",
        "feature_names": list(_FEATURES),
        "horizon": 5,
        "model_path": model_path,
        "model_sha256": sha,
        "train_end": train_end,
    }
    payload.update(overrides)
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _definition(fid: str, formula: str, version: int = 1) -> dict:
    return {
        "id": fid,
        "label": fid,
        "kind": "custom",
        "lang": "ml",
        "formula": formula,
        "status": "draft",
        "version": version,
    }


def _register(fid: str, formula: str, version: int = 1) -> None:
    import contextlib

    with contextlib.suppress(ValueError):
        unregister_factor(fid)
    register_definition(_definition(fid, formula, version))


def _frame(n: int = 8, start: date = date(2025, 6, 28), seed: int = 3) -> pl.DataFrame:
    """单 symbol 连续日历日帧 (含 train_end 前后); 特征列直接物化。"""
    rng = np.random.default_rng(seed)
    return pl.DataFrame({
        "symbol": ["600000.SH"] * n,
        "date": [start + timedelta(days=i) for i in range(n)],
        "change_pct": rng.normal(0, 1, n),
        "momentum_20d": rng.normal(0, 1, n),
    })


def _big_frame(seed: int = 3) -> pl.DataFrame:
    """≥ _MIN_ROWS 的大帧 (全部日期 > train_end), 走缓存路径。"""
    return _frame(n=60_000, start=date(2025, 1, 1), seed=seed)


# ============================================================ 编译 fail-closed
class TestCompile:
    def test_valid_reference(self):
        rel, sha = _make_model()
        compiled = compile_ml_model(_ref(rel, sha))
        assert compiled.ok, [e.to_dict() for e in compiled.errors]
        assert compiled.dependencies == frozenset(_FEATURES)
        assert compiled.cross_sectional is False
        assert compiled.warmup_bars == 1
        assert compiled.asset_type == "stock"

    def test_bad_json(self):
        compiled = compile_ml_model("not-json")
        assert not compiled.ok
        assert compiled.errors[0].code == "ML001"

    def test_missing_key(self):
        rel, sha = _make_model()
        payload = json.loads(_ref(rel, sha))
        del payload["model_sha256"]
        compiled = compile_ml_model(json.dumps(payload))
        assert not compiled.ok
        assert compiled.errors[0].code == "ML002"

    def test_path_traversal_rejected(self):
        _, sha = _make_model()
        for bad in (
            "../../etc/passwd",
            "research/ml_train/runs/../x/model.txt",
            "research/ml_train/runs/mltest/other.txt",
        ):
            compiled = compile_ml_model(_ref(bad, sha))
            assert not compiled.ok, bad
            assert compiled.errors[0].code == "ML002"

    def test_hash_mismatch(self):
        rel, _ = _make_model()
        compiled = compile_ml_model(_ref(rel, "0" * 64))
        assert not compiled.ok
        assert compiled.errors[0].code == "ML004"

    def test_missing_file(self):
        compiled = compile_ml_model(
            _ref("research/ml_train/runs/nofile/model.txt", "a" * 64)
        )
        assert not compiled.ok
        assert compiled.errors[0].code == "ML003"

    def test_unknown_factor(self):
        rel, sha = _make_model()
        compiled = compile_ml_model(
            _ref(rel, sha, feature_names=["change_pct", "no_such_factor"])
        )
        assert not compiled.ok
        assert compiled.errors[0].code == "ML005"

    def test_invalid_fields(self):
        rel, sha = _make_model()
        cases = [
            {"feature_names": ["change_pct"]},
            {"feature_names": ["change_pct", "change_pct"]},
            {"horizon": 0},
            {"horizon": 21},
            {"asset_type": "future"},
            {"train_end": "not-a-date"},
            {"model_sha256": "XYZ"},
        ]
        for overrides in cases:
            compiled = compile_ml_model(_ref(rel, sha, **overrides))
            assert not compiled.ok, overrides
            assert compiled.errors[0].code == "ML002"


class TestToSpec:
    def test_ml_spec(self):
        rel, sha = _make_model()
        spec = to_spec(_definition("uf_ml_spec1", _ref(rel, sha)))
        assert spec.lang == "ml"
        assert spec.kind == "custom"
        assert spec.dependencies == frozenset(_FEATURES)
        assert spec.inputs == frozenset(_FEATURES)
        assert spec.asset_types == frozenset({"stock"})
        assert spec.warmup_bars == 1
        assert spec.stability == "experimental"

    def test_bad_reference_rejected(self):
        with pytest.raises(ValueError, match="模型引用无效"):
            to_spec(_definition("uf_ml_spec2", "not-json"))

    def test_unknown_lang_still_rejected(self):
        with pytest.raises(ValueError, match="未知 lang"):
            to_spec({"id": "uf_ml_spec3", "label": "x", "kind": "custom",
                     "lang": "ruby", "formula": "close"})


# ============================================================ 物化 fail-closed
class TestFrameTransform:
    def test_train_end_mask_and_null_features(self):
        rel, sha = _make_model()
        compiled = compile_ml_model(_ref(rel, sha, train_end="2025-06-30"))
        frame = _frame(n=8, start=date(2025, 6, 28))
        # 样本外的一行全特征 null → 预测必须 null
        frame = frame.with_columns(
            pl.when(pl.col("date") == date(2025, 7, 2))
            .then(None)
            .otherwise(pl.col("change_pct"))
            .alias("change_pct"),
            pl.when(pl.col("date") == date(2025, 7, 2))
            .then(None)
            .otherwise(pl.col("momentum_20d"))
            .alias("momentum_20d"),
        )
        out = compiled.frame_transform(frame)
        assert out is not None
        from app.factors.dsl import FACTOR_COLUMN

        values = out[FACTOR_COLUMN].to_list()
        dates = out["date"].to_list()
        for day, value in zip(dates, values, strict=True):
            if day <= date(2025, 6, 30) or day == date(2025, 7, 2):
                assert value is None, day
            else:
                assert value is not None and np.isfinite(value), day

    def test_missing_column_returns_none(self):
        rel, sha = _make_model()
        compiled = compile_ml_model(_ref(rel, sha))
        assert compiled.frame_transform(_frame().drop("momentum_20d")) is None
        assert compiled.frame_transform(_frame().drop("date")) is None

    def test_empty_frame(self):
        rel, sha = _make_model()
        compiled = compile_ml_model(_ref(rel, sha))
        out = compiled.frame_transform(_frame().head(0))
        assert out is not None
        assert out.height == 0


# ============================================================ 集成 + 缓存契约
class TestMaterializeAndCache:
    def test_materialize_attaches_and_masks(self):
        from app.strategy.scoring import materialize_scoring_columns

        rel, sha = _make_model()
        _register("uf_ml_mat1", _ref(rel, sha, train_end="2025-06-30"))
        frame = _frame(n=8, start=date(2025, 6, 28))
        out = materialize_scoring_columns(frame, ["uf_ml_mat1"])
        assert set(out.columns) - set(frame.columns) == {"uf_ml_mat1"}
        values = out["uf_ml_mat1"].to_list()
        for day, value in zip(out["date"].to_list(), values, strict=True):
            if day <= date(2025, 6, 30):
                assert value is None
            else:
                assert value is not None

    def test_cache_hit_lru_and_disk(self):
        from app.strategy.scoring import materialize_scoring_columns

        rel, sha = _make_model()
        _register("uf_ml_cache1", _ref(rel, sha))
        frame = _big_frame()
        cold = materialize_scoring_columns(frame, ["uf_ml_cache1"])
        assert materialize_cache.stats()["miss"] == 1
        warm = materialize_scoring_columns(frame, ["uf_ml_cache1"])
        assert materialize_cache.stats()["lru_hit"] == 1
        assert warm["uf_ml_cache1"].equals(cold["uf_ml_cache1"])
        materialize_cache.invalidate()  # 清 LRU, 磁盘保留
        disk_warm = materialize_scoring_columns(frame, ["uf_ml_cache1"])
        assert materialize_cache.stats()["disk_hit"] == 1
        assert disk_warm["uf_ml_cache1"].equals(cold["uf_ml_cache1"])

    def test_model_change_invalidates(self):
        from app.strategy.scoring import materialize_scoring_columns

        rel1, sha1 = _make_model(run_id="mlv1", seed=7)
        _register("uf_ml_cache2", _ref(rel1, sha1))
        frame = _big_frame()
        materialize_scoring_columns(frame, ["uf_ml_cache2"])
        # 换模型 (不同训练数据 → 不同文件哈希) → 键变 → 未命中
        rel2, sha2 = _make_model(run_id="mlv2", seed=99)
        assert sha1 != sha2
        _register("uf_ml_cache2", _ref(rel2, sha2), version=2)
        materialize_scoring_columns(frame, ["uf_ml_cache2"])
        assert materialize_cache.stats()["miss"] == 2

    def test_train_end_change_invalidates(self):
        from app.strategy.scoring import materialize_scoring_columns

        rel, sha = _make_model()
        _register("uf_ml_cache3", _ref(rel, sha, train_end="2024-12-31"))
        frame = _big_frame()
        v1 = materialize_scoring_columns(frame, ["uf_ml_cache3"])
        assert v1["uf_ml_cache3"].null_count() == 0
        # train_end 推后到帧区间内 → 部分行变 null (键变 + 结果变)
        _register("uf_ml_cache3", _ref(rel, sha, train_end="2025-06-30"), version=2)
        v2 = materialize_scoring_columns(frame, ["uf_ml_cache3"])
        assert materialize_cache.stats()["miss"] == 2
        assert v2["uf_ml_cache3"].null_count() > 0
        assert not v1["uf_ml_cache3"].equals(v2["uf_ml_cache3"])

    def test_feature_content_change_invalidates(self):
        from app.strategy.scoring import materialize_scoring_columns

        rel, sha = _make_model()
        _register("uf_ml_cache4", _ref(rel, sha))
        base = materialize_scoring_columns(_big_frame(), ["uf_ml_cache4"])
        changed = materialize_scoring_columns(
            _big_frame().with_columns(pl.col("change_pct") * 2.0), ["uf_ml_cache4"]
        )
        assert materialize_cache.stats()["miss"] == 2
        assert not base["uf_ml_cache4"].equals(changed["uf_ml_cache4"])