"""异动监控 API — 竞价/盘中/偏移三类异动。

- /intraday: 盘中量价信号聚合 (enriched 当日信号列, 零新增采集)
- /overview: 偏移异动边缘总览 (交易所异动规则口径的接近度)
- /limit-events: 涨停/跌停事件时间线 (已有分钟K派生封板/开板/回封, 零新增采集)
"""
from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.services.abnormal_moves import build_intraday, build_overview
from app.services.limit_events import build_limit_events

router = APIRouter(prefix="/api/abnormal", tags=["abnormal"])


@router.get("/intraday")
def abnormal_intraday(
    request: Request,
    limit: int = Query(500, ge=1, le=2000),
):
    """盘中异动: 涨停/炸板/跌停翘板/跌停/新高/新低/放量 信号命中行。"""
    repo = request.app.state.repo
    return build_intraday(repo, limit=limit)


@router.get("/overview")
def abnormal_overview(
    request: Request,
    min_closeness: float = Query(0.5, ge=0.0, le=1.0),
    limit: int = Query(200, ge=1, le=1000),
):
    """异动边缘总览: 规则表 + 各窗口实时偏离 + 接近度排序。

    min_closeness: 0.5=观察 / 0.7=边缘 / 1.0=已触发。
    """
    repo = request.app.state.repo
    quote_service = getattr(request.app.state, "quote_service", None)
    return build_overview(repo, quote_service, min_closeness=min_closeness, limit=limit)


@router.get("/limit-events")
def abnormal_limit_events(
    request: Request,
    direction: str = Query("up", pattern="^(up|down)$"),
    limit: int = Query(200, ge=1, le=2000),
):
    """涨停 (up) / 跌停 (down) 事件时间线: 首封时间/开板次数/封板时长/回封序列。

    分钟K缺失时 minute_available=False, rows/events 为空 (安全降级)。
    """
    repo = request.app.state.repo
    return build_limit_events(repo, direction=direction, limit=limit)
