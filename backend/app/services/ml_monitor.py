"""ML 模型工场 P3: 监控序列持久化 + 漂移状态机决策 + 主进程回调写回。

持久化契约 (新): ``data/user_data/ml_monitor/{factor_id}.json`` =
    {factor_id, model_sha256, horizon, train_end,
     series: [{date, ic, n}], updated_at}
原子写 (tmp + replace)。model_sha256 与当前发布模型不一致时由 runtime 重置序列。

进程模型: worker 只计算零写入; 本模块 ``apply_monitor_result`` 由
``MiningJobManager(on_result=...)`` 在主进程线程调用, 负责:
1. 原子落盘 IC 序列;
2. 状态迁移 (与 api/factors.update_factor_status 同路径: save_one + 注销重注册);
3. 迁移时发一次告警 (alert_store → alerts.jsonl + SSE)。

阈值为经验值 (UI 注明), 不做配置界面。恢复阈值高于降级阈值形成迟滞防震荡。
"""
from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path
from typing import Any

from app.factors import registry, store
from app.factors.store import STATUSES
from app.services import alert_store

logger = logging.getLogger(__name__)

# ── 漂移状态机阈值 (经验值) ──────────────────────────────
ROLLING_WINDOW = 20          # 滚动窗: 最近 N 个有效 IC 日
MIN_IC_DAYS = 10             # 决策最少样本
NEG_STREAK_WATCH = 5         # active→watch: 连续 N 日 IC<0
NEG_STREAK_RETIRE = 10       # watch→retired: 连续 N 日 IC<0
WATCH_IC = 0.0               # active→watch: 滚动均值跌破
RETIRE_IC = -0.02            # watch→retired: 滚动均值跌破
RECOVER_IC = 0.02            # watch/retired→active: 滚动均值达标 (迟滞)
MONITORED_STATUSES = ("active", "watch", "retired")

_STATUS_ZH = {"active": "生效", "watch": "观察", "retired": "停用", "draft": "草稿"}

THRESHOLDS = {
    "rolling_window": ROLLING_WINDOW,
    "min_ic_days": MIN_IC_DAYS,
    "neg_streak_watch": NEG_STREAK_WATCH,
    "neg_streak_retire": NEG_STREAK_RETIRE,
    "watch_ic": WATCH_IC,
    "retire_ic": RETIRE_IC,
    "recover_ic": RECOVER_IC,
}


def monitor_dir(data_dir: Path | str) -> Path:
    return Path(data_dir) / "user_data" / "ml_monitor"


def series_path(data_dir: Path | str, factor_id: str) -> Path:
    return monitor_dir(data_dir) / f"{factor_id}.json"


def load_series(data_dir: Path | str, factor_id: str) -> dict[str, Any] | None:
    """容错读: 缺失/损坏返回 None (runtime 据此全量回填)。"""
    path = series_path(data_dir, factor_id)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("series"), list):
        return None
    return value


def save_series(data_dir: Path | str, payload: dict[str, Any]) -> None:
    directory = monitor_dir(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{payload['factor_id']}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    tmp.replace(path)


def rolling_stats(series: list[dict[str, Any]]) -> dict[str, Any]:
    """从 IC 序列计算滚动均值 / 连续负天数 / 最新 IC (纯函数, 供 runtime 与 API 复用)。"""
    values = [
        float(entry["ic"])
        for entry in series
        if isinstance(entry, dict)
        and isinstance(entry.get("ic"), (int, float))
        and math.isfinite(float(entry["ic"]))
    ]
    n_days = len(values)
    rolling = values[-ROLLING_WINDOW:]
    rolling_mean = sum(rolling) / len(rolling) if rolling else None
    neg_streak = 0
    for value in reversed(values):
        if value < 0:
            neg_streak += 1
        else:
            break
    return {
        "n_days": n_days,
        "rolling_mean": rolling_mean,
        "neg_streak": neg_streak,
        "ic_latest": values[-1] if values else None,
    }


def decide_status(status: str, series: list[dict[str, Any]]) -> tuple[str, str | None]:
    """漂移状态机: 返回 (建议状态, 迁移原因)。样本不足或无迁移时原因 None。"""
    stats = rolling_stats(series)
    mean = stats["rolling_mean"]
    streak = stats["neg_streak"]
    if stats["n_days"] < MIN_IC_DAYS or mean is None:
        return status, None
    # 自动恢复 (迟滞): 观察/停用 → 生效, 阈值高于降级阈值。
    if status in ("watch", "retired") and mean >= RECOVER_IC and streak == 0:
        return "active", (
            f"滚动 {ROLLING_WINDOW} 日 IC 均值 {mean:.4f} ≥ {RECOVER_IC} "
            "且无连续负日, 自动恢复"
        )
    if status == "active" and (mean < WATCH_IC or streak >= NEG_STREAK_WATCH):
        reason = (
            f"滚动 IC 均值 {mean:.4f} < {WATCH_IC}"
            if mean < WATCH_IC
            else f"连续 {streak} 日 IC < 0"
        )
        return "watch", reason
    if status == "watch" and (mean < RETIRE_IC or streak >= NEG_STREAK_RETIRE):
        reason = (
            f"滚动 IC 均值 {mean:.4f} < {RETIRE_IC}"
            if mean < RETIRE_IC
            else f"连续 {streak} 日 IC < 0"
        )
        return "retired", reason
    return status, None


def apply_monitor_result(data_dir: Path | str, result: dict[str, Any]) -> dict[str, Any]:
    """主进程回调: 落盘序列 + 应用状态迁移 + 告警。失败逐条隔离, 不抛断 run。

    fail-closed: 仅当定义当前状态与 worker 观测一致时才迁移 (避免覆盖并发人工流转);
    序列无论是否迁移都落盘 (监控数据与状态解耦)。
    """
    data_dir = Path(data_dir)
    definitions = {
        str(d.get("id")): d for d in store.load_all(data_dir)
    }
    applied: list[dict[str, Any]] = []
    for item in result.get("items", []):
        if not isinstance(item, dict) or item.get("error"):
            continue
        factor_id = str(item.get("factor_id") or "")
        if not factor_id:
            continue
        try:
            save_series(data_dir, {
                "factor_id": factor_id,
                "model_sha256": item.get("model_sha256"),
                "horizon": item.get("horizon"),
                "train_end": item.get("train_end"),
                "series": item.get("series") or [],
                "updated_at": store._now(),
            })
        except OSError:
            logger.exception("ml_monitor: 序列落盘失败 factor=%s", factor_id)
            continue
        suggested = item.get("suggested_status")
        current = item.get("status")
        if (
            not suggested
            or suggested == current
            or suggested not in STATUSES
        ):
            continue
        try:
            definition = definitions.get(factor_id)
            if definition is None or definition.get("status") != current:
                # 并发人工流转或定义已删: 跳过迁移 (序列已落盘)。
                continue
            definition["status"] = suggested
            definition["updated_at"] = store._now()
            # 与 api/factors.update_factor_status 同路径: 注销重注册 (不升版本) + 落盘。
            registry.unregister_factor(factor_id)
            store.register_definition(definition)
            store.save_one(data_dir, definition)
            label = str(definition.get("label") or factor_id)
            reason = str(item.get("reason") or "")
            message = (
                f"ML 模型「{label}」自动{_STATUS_ZH.get(current, current)}"
                f"→{_STATUS_ZH.get(suggested, suggested)}: {reason}"
            )
            alert_store.append(data_dir, {
                "ts": int(time.time() * 1000),
                "source": "ml_monitor",
                "type": "ml_monitor",
                "severity": "info" if suggested == "active" else "warning",
                "rule_id": None,
                "rule_name": "",
                "symbol": "",
                "name": label,
                "factor_id": factor_id,
                "from": current,
                "to": suggested,
                "message": message,
            })
            applied.append({
                "factor_id": factor_id,
                "from": current,
                "to": suggested,
                "reason": reason,
            })
        except Exception:
            logger.exception("ml_monitor: 状态迁移失败 factor=%s", factor_id)
    return {"applied": applied, "n_applied": len(applied)}
