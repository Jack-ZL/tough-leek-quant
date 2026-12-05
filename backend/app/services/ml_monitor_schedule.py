"""ML 模型工场 P3: 每日 IC 回填任务的调度入口 (镜像 guardian_schedule)。

由 lab_schedule.run_scheduled_lab 在日同步管道成功后调用 (第三 try 块)。
日 claim ``ml-monitor-daily-{北京日}`` 保证幂等; config 开关默认启用。
无已发布 ml 因子时任务直接 succeeded (runtime 零开销)。
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any

from app.factors import store
from app.services import preferences
from app.services.mining_schedule import beijing_date

logger = logging.getLogger(__name__)


def build_ml_monitor_fingerprint(repo: Any) -> dict[str, Any]:
    """数据指纹 = 最新 enriched 分区 + 已发布 ml 模型集合摘要 (溯源用)。"""
    latest = repo.latest_enriched_date("stock")
    models = [
        definition
        for definition in store.load_all(repo.store.data_dir)
        if definition.get("lang") == "ml" and definition.get("status") != "draft"
    ]
    payload = json.dumps(
        sorted(
            (str(d.get("id")), str(d.get("status")), str(d.get("updated_at")))
            for d in models
        ),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return {
        "latest_enriched_date": latest.isoformat() if latest else None,
        "models": {
            "count": len(models),
            "digest": hashlib.sha256(payload).hexdigest(),
        },
    }


def run_daily_ml_monitor(app_state: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """每日 ml 监控回填: 开关 → 工作日 → 数据 → 日 claim → 入队。"""
    config = preferences.get_ml_monitor_schedule()
    if not config["ml_monitor_schedule_enabled"]:
        return {"status": "disabled"}
    day = beijing_date(now)
    if day.weekday() > 4:
        return {"status": "weekday_mismatch", "date": day.isoformat()}
    manager = getattr(app_state, "ml_monitor_manager", None)
    repo = getattr(app_state, "repo", None)
    if manager is None or repo is None:
        raise RuntimeError("ml_monitor manager or repository is unavailable")
    if repo.latest_enriched_date("stock") is None:
        return {"status": "no_data"}
    run_id = f"ml-monitor-daily-{day.isoformat()}"
    if manager.store.get(run_id) is not None:
        return {"status": "already_claimed", "run_id": run_id}
    fingerprint = build_ml_monitor_fingerprint(repo)
    fingerprint["source_claim"] = run_id
    manifest = manager.start(
        {},
        fingerprint,
        force=False,
        source="scheduled",
        run_id=run_id,
    )
    return {"status": "enqueued", "run_id": manifest["run_id"]}
