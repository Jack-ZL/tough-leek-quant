"""FastAPI 入口。"""
from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import __version__
from app.api import (
    ai_audit,
    factor_evolution,
    hk,
    ml_train,
    stock_debate,
    stock_profile,
)
from app.api import auth as auth_api
from app.bootstrap.errors import (
    capability_denied_handler,
    daily_integrity_error_handler,
    provider_request_error_handler,
    register_exception_handlers,
    shared_work_busy_handler,
)
from app.bootstrap.lifespan import run_application_lifespan
from app.bootstrap.middleware import workload_middleware
from app.bootstrap.routers import register_routers
from app.bootstrap.static import _register_static_routes
from app.config import settings
from app.repository import DataStore, KlineRepository
from app.services.mining_process_lock import MiningProcessLock, MiningProcessLockError
from app.services.quote_service import QuoteService
from app.startup_diagnostics import startup_phase

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# 日志脱敏 (P0-4「通知别烦人、别泄密」): 在 root logger 上挂过滤器,
# 把日志消息里出现的密钥/webhook 地址等敏感值替换为掩码后再输出。
# 必须在 basicConfig 之后安装 (它先建好 root logger), 且幂等可重复调用。
from app.logfile import install_secret_redaction  # noqa: E402

install_secret_redaction()
logger = logging.getLogger(__name__)

# 追加文件日志: uvicorn (含 --reload 开发模式) 默认只有 StreamHandler, 同步/管道等
# 运行时日志仅出现在 dev 终端, 关掉或滚屏后即丢失, 排查「同步后日志没落」时无处可查。
# 落盘到 data/logs/backend.log 与桌面版 (desktop.py:_setup_logging → logs/desktop.log)
# 行为对齐, 事后可查。桌面版 (frozen) 已由 desktop.py 写 desktop.log, 此处跳过避免
# 重复落盘; 大小切割与旧位置迁移见 app/logfile.py。
if not getattr(sys, "frozen", False):
    from app.logfile import attach_rotating_log

    attach_rotating_log("backend.log", max_mb=10, backup_count=3)


@asynccontextmanager
async def _application_lifespan(app: FastAPI):
    # 半日市日历: 从 data_dir/half_days.json 载入经交易所公告核实的日期。
    # 表默认空 → 退化全日市 (宁可漏标不可误标, 见 app.market); fail-open,
    # 缺失/损坏只警告不阻断启动。量比分母 (market_time) 据此半日市感知。
    try:
        with startup_phase(logger, "half-day calendar registration"):
            from app.services.trading_day import load_half_days_config

            _half_days = load_half_days_config(settings.data_dir)
        if _half_days:
            logger.info("half-day dates registered: %d", _half_days)
    except Exception as e:  # noqa: BLE001
        logger.warning("half-day calendar load failed (ignored): %s", e)
    async with run_application_lifespan(
        app,
        data_store_cls=DataStore,
        repository_cls=KlineRepository,
        quote_service_cls=QuoteService,
        log=logger,
    ):
        # dev 新增任务管理器: bootstrap 完成核心启动后初始化 (独立 namespace,
        # 与挖掘/守护共用 heavy 槽); 关停时先于 bootstrap 的逆序关闭执行。
        from app.services.mining_jobs import MiningRunStore
        from app.services.mining_manager import MiningJobManager

        # 公式进化 (P2-22a): 同样复用挖掘任务编排, 独立 namespace;
        # 与挖掘/守护共用 heavy 槽, 全市场面板任务全局串行。
        with startup_phase(logger, "evolution manager initialization"):
            evolution_manager = MiningJobManager(
                settings.data_dir,
                kind="evolution",
                store=MiningRunStore(settings.data_dir, namespace="evolution"),
            )
        with startup_phase(logger, "evolution run recovery"):
            recovered_evolution_runs = evolution_manager.recover_interrupted()
        app.state.evolution_manager = evolution_manager
        if recovered_evolution_runs:
            logger.warning(
                "recovered %d interrupted evolution runs", recovered_evolution_runs
            )
        # ML 模型工场 (P1): 同样复用挖掘任务编排, 独立 namespace;
        # 与挖掘/守护/进化共用 heavy 槽, 全市场面板任务全局串行。
        with startup_phase(logger, "ml train manager initialization"):
            ml_train_manager = MiningJobManager(
                settings.data_dir,
                kind="ml_train",
                store=MiningRunStore(settings.data_dir, namespace="ml_train"),
            )
        with startup_phase(logger, "ml train run recovery"):
            recovered_ml_train_runs = ml_train_manager.recover_interrupted()
        app.state.ml_train_manager = ml_train_manager
        if recovered_ml_train_runs:
            logger.warning(
                "recovered %d interrupted ml_train runs", recovered_ml_train_runs
            )
        # ML 模型工场 (P2): 单日期截面预测, 独立 namespace; 与训练共用 heavy 槽。
        with startup_phase(logger, "ml predict manager initialization"):
            ml_predict_manager = MiningJobManager(
                settings.data_dir,
                kind="ml_predict",
                store=MiningRunStore(settings.data_dir, namespace="ml_predict"),
            )
        with startup_phase(logger, "ml predict run recovery"):
            recovered_ml_predict_runs = ml_predict_manager.recover_interrupted()
        app.state.ml_predict_manager = ml_predict_manager
        if recovered_ml_predict_runs:
            logger.warning(
                "recovered %d interrupted ml_predict runs", recovered_ml_predict_runs
            )
        # ML 模型工场 (P3): 每日 IC 回填 + 漂移状态机; worker 零写入,
        # 序列落盘/状态迁移/告警经 on_result 回调在主进程完成。共用 heavy 槽。
        from app.services.ml_monitor import apply_monitor_result

        with startup_phase(logger, "ml monitor manager initialization"):
            ml_monitor_manager = MiningJobManager(
                settings.data_dir,
                kind="ml_monitor",
                store=MiningRunStore(settings.data_dir, namespace="ml_monitor"),
                on_result=lambda result: apply_monitor_result(settings.data_dir, result),
            )
        with startup_phase(logger, "ml monitor run recovery"):
            recovered_ml_monitor_runs = ml_monitor_manager.recover_interrupted()
        app.state.ml_monitor_manager = ml_monitor_manager
        if recovered_ml_monitor_runs:
            logger.warning(
                "recovered %d interrupted ml_monitor runs", recovered_ml_monitor_runs
            )
        # 钉钉智能机器人长连接(可选通道, 失败不阻断启动)
        try:
            from app.services.dingtalk_bot_service import DingtalkBotService
            dingtalk_bot_service = DingtalkBotService()
            dingtalk_bot_service.set_app_state(app.state)
            app.state.dingtalk_bot_service = dingtalk_bot_service
            dingtalk_bot_service.boot_check()
        except Exception as e:  # noqa: BLE001
            logger.warning("dingtalk_bot_service init failed: %s", e)
        try:
            yield
        finally:
            emanager = getattr(app.state, "evolution_manager", None)
            if emanager:
                emanager.shutdown()
            mlmanager = getattr(app.state, "ml_train_manager", None)
            if mlmanager:
                mlmanager.shutdown()
            mlpmanager = getattr(app.state, "ml_predict_manager", None)
            if mlpmanager:
                mlpmanager.shutdown()
            mlmmanager = getattr(app.state, "ml_monitor_manager", None)
            if mlmmanager:
                mlmmanager.shutdown()
            dbot = getattr(app.state, "dingtalk_bot_service", None)
            if dbot:
                dbot.stop()
    # cooldown 记录兜底落盘 (P0-4): 运行期是节流写 (≥60s), 关停时把
    # 最后一段脏数据刷盘, 保证重启后冷却期内的告警不会立刻重推。
    meng = getattr(app.state, "monitor_engine", None)
    if meng:
        meng.flush_cooldown()


@asynccontextmanager
async def lifespan(app: FastAPI):
    mining_process_lock = MiningProcessLock(settings.data_dir)
    lock_acquired = True
    try:
        mining_process_lock.acquire()
    except MiningProcessLockError:
        # 撞锁不再让整个后端起不来 (典型: 旧实例挂死在 shutdown 持锁不放):
        # 面板以降级模式启动 — 挖掘启动入口返回 409, 用户可在挖掘页查看
        # 持有者并 (满足陈旧判定时) 强制释放, 之后自动恢复。
        lock_acquired = False
        logger.warning(
            "挖掘锁被其他进程占用, 面板以降级模式启动 (挖掘功能暂不可用; "
            "可在挖掘页查看锁状态并强制释放)"
        )
    app.state.mining_process_lock = mining_process_lock
    app.state.mining_lock_acquired = lock_acquired
    try:
        async with _application_lifespan(app):
            yield
    finally:
        # 用 lock.acquired 而非启动时的 flag: 强制释放接管后同样要在退出时释放
        if mining_process_lock.acquired:
            mining_process_lock.release()


app = FastAPI(
    title="Tick Stock Panel",
    version=__version__,
    description="A 股策略 + 回测面板 — TickFlow 适配",
    lifespan=lifespan,
)

register_exception_handlers(app)

# CORS 允许来源白名单: 默认为空 (仅同源访问, 防止任意恶意网页跨域读/写本机面板)。
# 生产/桌面/Docker/Vite 代理均天然同源; 确有独立外部前端需求时通过 CORS_ALLOW_ORIGINS 配置。
# 🔴 该常量同时被下方认证中间件的 is_cross_origin_request(request, _CORS_ALLOW_ORIGINS)
# 消费, 不只是 CORS 头的白名单 —— 改动它会一并影响跨站管理请求的判定。
_CORS_ALLOW_ORIGINS = tuple(
    origin.strip().rstrip("/")
    for origin in settings.cors_allow_origins.split(",")
    if origin.strip() and origin.strip() != "*"
)
# CORS: 仅允许本机来源 (前端与 API 同源部署, 跨域只发生在本地开发场景,
# 如 Vite dev server)。此前的 allow_origins=["*"] 会让用户浏览的任意网页
# 都能跨域读取 API 响应 — 在未设密码状态下可直接窃取明文密钥。
# 注: allow_credentials=True 与通配来源不能共存 (浏览器规范), 会话走
# SameSite=Lax cookie, 跨站请求本就不携带, 关闭 credentials 不影响同源前端。
_LOCAL_ORIGIN_RE = r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$"
# 🔴 本机正则与外部白名单必须合并成**一次**注册: CORSMiddleware 若被 add 两次,
# 响应里会出现两个 Access-Control-Allow-Origin 头, 浏览器按规范直接判失败。
# Starlette 的 is_allowed_origin 对 allow_origins 与 allow_origin_regex 取或, 故
# 白名单为空时行为等价于「只放行本机」, 与原实现一致。
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(_CORS_ALLOW_ORIGINS),
    allow_origin_regex=_LOCAL_ORIGIN_RE,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# ================================================================
# 访问认证中间件
# ================================================================
# 拦截所有 /api/ 请求, 三种状态:
#   1. 未设密码 + 本机回环 → 放行(让服务器主人访问面板 + 调 /api/auth/setup 设密码)
#   2. 未设密码 + 内网/公网 → 拒绝(403, 防裸奔也防抢占; 引导本机设密码)
#      内网不放行: 0.0.0.0 监听时同一 Wi-Fi 的任意设备都能到达, 而 API 含
#      明文密钥回显、SSRF、策略代码执行等端点, 不能以"私网 IP"为可信依据。
#   3. 已设密码              → 检查 session, 无效则 401(前端跳登录)
# 白名单: /api/auth/* (设密码/登录本身)、/health 等探活。
_AUTH_WHITELIST_PREFIX = ("/api/auth/",)
_AUTH_WHITELIST_EXACT = (
    "/health",
    "/api/health",
    "/openapi.json",
    "/api/openapi.json",
    "/docs",
    "/redoc",
    # SSE 事件流: EventSource 带不了 Authorization 头, 凭证即 query 里的
    # 一次性票据, 端点内校验 (api/events.py); POST /api/events/ticket 不在
    # 白名单, 仍走网关 Bearer 通道
    "/api/events",
)


# 性能埋点中间件复用 bootstrap 实现 (与 dev 原实现一致)。
app.middleware("http")(workload_middleware)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    # 仅 /api/ 走认证; 静态资源(前端页面/assets)放行, 由前端处理跳转
    if not path.startswith("/api/"):
        return await call_next(request)
    # CORS 预检不带凭据, 直接放行 (CORSMiddleware 在外层应答)
    if request.method == "OPTIONS":
        return await call_next(request)
    # 防跨站写请求 (CSRF / 恶意网页直打本机面板): 非 Bearer 写操作拒绝跨站 Origin / Sec-Fetch-Site
    authz = request.headers.get("authorization", "")
    if (
        request.method in _MUTATING_METHODS
        and not authz.startswith("Bearer ")
        and auth_api.is_cross_origin_request(request, _CORS_ALLOW_ORIGINS)
    ):
        return JSONResponse(status_code=403, content={"detail": "拒绝跨站写请求"})
    # 白名单放行(设密码/登录/探活本身不拦)
    if path.startswith(_AUTH_WHITELIST_PREFIX) or path in _AUTH_WHITELIST_EXACT:
        return await call_next(request)

    # ── API Token 通道 (外部调用方; 与密码会话并行, 见 open-platform-plan §4) ──
    if authz.startswith("Bearer "):
        from app.services import api_gateway
        # 网络门禁先行: 默认仅本机/内网可调 Token 通道 (API_TOKEN_LOCAL_ONLY=0 放开);
        # 先于 evaluate 拦截 → 不消耗限流额度, 公网探测者也拿不到 Token 有效性信号
        gate = api_gateway.token_network_verdict(auth_api._client_ip(request))
        if gate is not None:
            return JSONResponse(
                status_code=gate["status"], content={"detail": gate["detail"]},
            )
        verdict = api_gateway.evaluate(
            settings.data_dir, request.method, path, authz[len("Bearer "):].strip(),
        )
        if verdict["status"] is not None:
            return JSONResponse(
                status_code=verdict["status"], content={"detail": verdict["detail"]},
                headers=verdict["headers"],
            )
        response = await call_next(request)
        for k, v in verdict["headers"].items():
            response.headers[k] = v
        return response

    from app.services import auth as auth_service
    # 情况 1+2: 未设密码
    if not auth_service.is_configured():
        # 本机回环 → 放行(服务器主人可访问, 并去 /login 设密码)
        if auth_api._is_loopback_request(request):
            return await call_next(request)
        # 内网/公网 → 拒绝。不裸奔, 也不给外部设密码的机会(防抢占)。
        # 内网不放行: 同一 Wi-Fi 的任意设备都能到达 0.0.0.0 监听, 且
        # _client_ip 对私网直连采信 XFF, 伪造 X-Forwarded-For 即可冒充本机。
        return JSONResponse(
            status_code=403,
            content={
                "detail": "面板尚未初始化访问密码,请通过 SSH 隧道/本机浏览器访问以设置密码",
                "code": "NOT_INITIALIZED",
            },
        )

    # 情况 3: 已设密码, 检查会话
    token = request.cookies.get(auth_api.COOKIE_NAME)
    if token and auth_service.is_valid_session(token):
        return await call_next(request)
    # 未登录: 401(前端跳登录页)
    return JSONResponse(status_code=401, content={"detail": "未登录或会话已过期"})


# 上游此处原有 `if _CORS_ALLOW_ORIGINS: app.add_middleware(CORSMiddleware, ...)`。
# 已合并到文件上方的单次注册 (allow_origins + allow_origin_regex 一起给),
# 保留会导致中间件重复注册与重复 CORS 响应头。


# dev 新增路由: 在 register_routers 之前注册, 保证二开路由仍位于所有核心路由之后。
app.include_router(factor_evolution.router)  # P2-22a: GP 公式进化(幸存者发布为 uf_evo_* 草稿因子)
app.include_router(ml_train.router)  # P1: ML 模型工场 (LightGBM 基线训练 + purged CV + holdout 裁决)
app.include_router(stock_debate.router)
app.include_router(stock_profile.router)  # P1-13: 个股资料(解禁/质押/回购/股东户数)
app.include_router(ai_audit.router)  # P2-23: AI 分析不可篡改账本(倒查/校验)
app.include_router(hk.router)  # 港股数据入口(方案 §4 闸3: 独立路由, 不与 A 股端点混用)

register_routers(app)


@app.exception_handler(HTTPException)
async def http_exception_redact_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """HTTPException 统一出口脱敏 (P0-4)。

    部分端点会把上游错误/内部路径拼进 detail 直接回给前端 (如代理转发失败),
    若其中夹带了 webhook 地址或密钥, 会随响应体泄露给浏览器/抓包者。
    这里在返回前对字符串 detail 过一遍 secrets_store.redact();
    非字符串 detail (dict 等) 原样透传, 保持既有行为。
    """
    detail = exc.detail
    if isinstance(detail, str):
        from app.secrets_store import redact

        detail = redact(detail)
    headers = getattr(exc, "headers", None)
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": detail},
        headers=headers,
    )


_static = Path(settings.static_dir)
if _static.exists():
    _register_static_routes(app, _static)

__all__ = [
    "DataStore",
    "KlineRepository",
    "MiningProcessLock",
    "QuoteService",
    "_application_lifespan",
    "_register_static_routes",
    "app",
    "auth_middleware",
    "capability_denied_handler",
    "daily_integrity_error_handler",
    "lifespan",
    "provider_request_error_handler",
    "shared_work_busy_handler",
    "workload_middleware",
]
