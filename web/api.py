import asyncio
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
# 借鉴 encode/starlette(10.5K Star)内置 GZip 中间件,响应压缩 70%+,零新依赖
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from loguru import logger

# 借鉴 la-deps/slowapi(1.0K Star)FastAPI 限流中间件
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
# limiter 实例从独立模块导入,避免路由模块 import web.api 触发循环 import
from web.rate_limiter import limiter, anonymous_read_guard_middleware

# 借鉴 prometheus/client_python(4.2K Star)指标设计的轻量级监控
from web.middleware.metrics import metrics
# 借鉴 open-telemetry/opentelemetry-python(2.0K Star)请求追踪 trace ID
from web.middleware.trace import trace_middleware
from web.middleware.write_limit import write_rate_limit_middleware

_parent_dir = str(Path(__file__).resolve().parent.parent)
if _parent_dir not in sys.path:
    sys.path.insert(0, _parent_dir)

app_state: dict = {}

# P1 修复(2026-08-01):延迟加载重依赖,加速冷启动
# 原代码在模块级 import akshare(约 2-5s)和 src.core 全套模块(约 3-8s),
# Render Free 冷启动(实例休眠后首次请求)需等待所有 import 完成才响应 /api/health,
# 导致用户看到"页面长时间不用启动太慢"。
# 改为:仅标记 _HAS_* 标志位,实际 import 推迟到 lifespan 中异步执行。
_HAS_AKSHARE = False
_HAS_CORE = False


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _HAS_AKSHARE, _HAS_CORE
    # 异步加载重依赖(不阻塞事件循环,其他请求可先响应)
    try:
        # 导入本身即完成延迟加载(模块驻留 sys.modules 供后续使用)
        import akshare  # noqa: F401
        _HAS_AKSHARE = True
        logger.info("akshare loaded successfully")
    except ImportError as e:
        logger.warning(f"import akshare failed: {e}")

    try:
        from src.core.data_source import DataSourceManager
        from src.core.executor import SimulatedBroker, TradeExecutor
        from src.core.risk_manager import RiskManager
        from src.utils.config import get_config
        cfg = get_config()
        tushare_token = cfg.get("tushare.token", "")
        data_source = DataSourceManager(tushare_token=tushare_token)
        risk_manager = RiskManager()
        broker = SimulatedBroker(initial_cash=800_000.0)
        executor = TradeExecutor(broker=broker, risk_manager=risk_manager)
        _HAS_CORE = True

        app_state["data_source"] = data_source
        app_state["risk_manager"] = risk_manager
        app_state["broker"] = broker
        app_state["executor"] = executor
        app_state["config"] = cfg
        logger.info("core modules loaded successfully")
    except ImportError as e:
        logger.warning(f"import src.core failed: {e}")
        app_state["data_source"] = None
        app_state["risk_manager"] = None
        app_state["broker"] = None
        app_state["executor"] = None
        app_state["config"] = None

    # prediction.db 启动维护(建表 + 保留清理;失败仅告警)
    _prediction_startup_maintenance()

    # P0(2026-11-30)：复盘看板启动预热（daemon 线程，绝不阻塞启动）。
    # 冷启动首个 /api/review/board 要并行拉 5 个涨停池，akshare 单次数十秒；
    # 启动后 5s 主动跑一次（90s deadline，比路由的 20s 宽），把模块缓存焐热，
    # 用户第一次打开复盘页时就走"缓存命中"路径。
    _start_review_warmup()

    yield

    app_state.clear()


def _start_review_warmup() -> None:
    """启动后台预热复盘看板（daemon 线程，失败只告警）。

    守卫：
    - ``REVIEW_WARMUP_ENABLED=0`` 关闭（线上排障时不想预热就置 0）；
    - ``"pytest" in sys.modules`` 跳过：测试进程不应在后台打真实网络；
    - akshare 未加载则跳过：复盘池抓取依赖 akshare，注定失败只会白占线程。
    """
    if os.getenv("REVIEW_WARMUP_ENABLED", "1").strip() == "0":
        logger.info("review warmup 已按 REVIEW_WARMUP_ENABLED=0 跳过")
        return
    if "pytest" in sys.modules:
        logger.info("review warmup 在测试进程跳过")
        return
    if not _HAS_AKSHARE:
        logger.info("review warmup 跳过: akshare 不可用")
        return

    def _warm() -> None:
        try:
            time.sleep(5)
            from src.analysis.market_review import build_review_board
            board = build_review_board(None, deadline_s=90)
            logger.info(
                "review warmup 完成: available={} quality={} missing={} elapsed_ms={}".format(
                    board.get("available"), board.get("data_quality"),
                    board.get("missing_sections"), board.get("elapsed_ms"),
                )
            )
        except Exception as e:  # noqa: BLE001 — 预热失败绝不影响主服务
            logger.warning(f"review warmup 失败(不影响启动): {e}")

    threading.Thread(target=_warm, name="review-warmup", daemon=True).start()
    logger.info("review warmup 线程已启动(5s 后预热复盘看板)")


def _prediction_startup_maintenance() -> None:
    """prediction.db 启动维护(R5.2): 建表 + 保留策略清理(180/365 天), 失败不阻塞启动。"""
    try:
        from src.core.prediction_store import get_store
        deleted = get_store().cleanup()
        logger.info(f"prediction_store 启动清理完成: {deleted}")
    except Exception as e:  # noqa: BLE001 — 启动维护绝不阻塞主服务
        logger.warning(f"prediction_store 启动维护失败(不影响启动): {e}")


app = FastAPI(
    title="QuantFlow Pro 量化交易系统",
    version="1.0.0",
    lifespan=lifespan,
)

# ===== 限流配置(借鉴 la-deps/slowapi)=====
# 全局限流器:按客户端 IP 限流,保护 Render Free 实例(512MB RAM)
# - LLM 高成本端点(/api/agent/*):3次/分钟
# - 写操作端点(POST/PUT/DELETE):10次/分钟
# - 读操作端点(GET):60次/分钟
app.state.limiter = limiter


def _rate_limit_handler(request: Request, exc: RateLimitExceeded):
    """429 结构化响应(阶段四第 5 项)。

    slowapi 默认处理器只返回 `{"error": "Rate limit exceeded: 3 per 1 minute"}`,
    前端错误卡拿不到可读中文原因。这里保持 `error` 字段向后兼容,同时补
    `detail`(code/message/retryable/limit),与其它错误响应同一套结构。
    """
    limit_text = str(getattr(exc, "detail", "") or "")
    is_llm = request.url.path.startswith("/api/agent/")
    if is_llm:
        code, message = "LLM_RATE_LIMITED", "AI 分析请求过于频繁,请稍后重试。"
    else:
        code, message = "RATE_LIMITED", "请求过于频繁,请稍后重试。"
    response = JSONResponse(
        status_code=429,
        content={
            "error": f"Rate limit exceeded: {limit_text}".strip(),
            "detail": {
                "code": code,
                "message": message,
                "retryable": True,
                "limit": limit_text,
            },
        },
    )
    retry_after = getattr(exc, "retry_after", None)
    if retry_after:
        response.headers["Retry-After"] = str(retry_after)
    return response


app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)
# P1 修复(2026-07-30):必须注册 SlowAPIMiddleware,@limiter.limit 装饰器才会被中间件拦截执行
app.add_middleware(SlowAPIMiddleware)

# ===== GZip 响应压缩(借鉴 encode/starlette 10.5K Star 内置中间件)=====
# 压缩大于 1KB 的 JSON 响应(基金净值/K线数据体积大),Render 带宽节省 70%+
# 浏览器自动解压,前端无感知;CPU 开销可忽略(512MB 实例足够)
app.add_middleware(GZipMiddleware, minimum_size=1000)

_cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000").split(",") if o.strip()]
# 安全修复(2026-10-26):CORS 规范明确禁止 allow_origins=["*"] 与 allow_credentials=True 并用。
# 原实现直接把环境变量里的 "*" 传进去，配合 allow_credentials=True，Starlette 会对带 Cookie
# 的请求**回显任意 Origin**（实测 Origin: https://evil.example 被原样写回
# access-control-allow-origin），等于任意站点都能跨域读取 API 响应。
#
# 处理策略：**对通配符 fail-closed** —— 把 "*" 从白名单里摘掉，而不是"保留通配但关掉
# credentials"。原因：本前端由本服务同源托管（/static/index.html），跨域访问没有合法场景；
# 而保留 "*" 时，任意站点仍可携带猜测的 Authorization 头发起请求，借 200/401 的差异
# 做令牌探测（oracle）。摘掉之后跨域一律不放行，成本为零、收益确定。
# 若确有跨域客户端，请在 CORS_ORIGINS 里显式列出域名（逗号分隔）。
_cors_allow_credentials = True
if "*" in _cors_origins:
    _cors_origins = [o for o in _cors_origins if o != "*"]
    _cors_allow_credentials = False
    logger.error(
        "CORS_ORIGINS 含通配符 '*'，已忽略通配符并拒绝跨域访问（allow_credentials=False）。"
        "如需跨域，请显式配置具体域名（如 https://<app>.onrender.com，逗号分隔）"
    )
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_allow_credentials,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "Authorization", "X-Trace-Id"],
    expose_headers=["X-Trace-Id"],
)

# ===== 安全响应头(借鉴 TypeError/secure 0.7K Star 安全头列表)=====
# 防 XSS/点击劫持/降级攻击,6 个标准安全头
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # CSP 允许 unpkg.com(前端 lightweight-charts CDN)与 data:(内联图表)
    # font-src(2026-11-06,设计系统 v1.0):仅放行展示字体所在 CDN,
    # 不放开 script/style/connect;字体请求失败时按 font-display:swap 回退系统字,
    # 不影响功能与安全面。若后续改为自托管 woff2,应删除该条并回到 'self'。
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://unpkg.com; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self' https://cdn.jsdelivr.net; "
        "img-src 'self' data: https:; "
        "connect-src 'self' https:;"
    )
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=()"
    return response

# ===== 静态资源缓存(阶段 5 S5-08)=====
# 静态文件已有 ETag/Last-Modified 但没有 Cache-Control,浏览器每次访问都要回源验证;
# 补短缓存减少重复访问往返。HTML 只缓存 60s,避免部署后长时间看到旧页面。
@app.middleware("http")
async def add_static_cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if request.method in ("GET", "HEAD") and path.startswith("/static/"):
        if path.endswith(".html"):
            response.headers.setdefault("Cache-Control", "public, max-age=60, must-revalidate")
        else:
            response.headers.setdefault("Cache-Control", "public, max-age=300")
    return response

# 阶段二 R-06:匿名读请求指纹分桶(60/min)+ 全站匿名安全阀(300/min)。
# 注册在 log_requests 之内,429 仍会进入访问日志与 metrics。
app.middleware("http")(anonymous_read_guard_middleware)
# 阶段四:写端点 10 次/分钟(在 trace 之内、业务之外)。
# 阶段五 O1:必须注册在 log_requests **之前**(即更内层),否则限流直接返回的 429
# 会绕过 log_requests → 访问日志与 metrics 里看不到被限流的请求(实测 429 无记录)。
app.middleware("http")(write_rate_limit_middleware)

@app.middleware("http")
async def log_requests(request: Request, call_next):
    start = time.monotonic()
    response = await call_next(request)
    duration_ms = (time.monotonic() - start) * 1000
    duration_sec = duration_ms / 1000
    path = request.url.path
    if path.startswith("/api/"):
        # 记录监控指标(借鉴 prometheus_client 指标设计)
        metrics.record(path, duration_sec, response.status_code)
        # 日志附带 trace_id(借鉴 OpenTelemetry context 传播)
        from web.middleware.trace import get_trace_id
        trace_id = get_trace_id()
        logger.info(f"[{trace_id}] {request.method} {path} - {response.status_code} ({duration_ms:.0f}ms)")
    return response


# ===== 请求追踪 trace ID(借鉴 open-telemetry/opentelemetry-python 2.0K Star)=====
# P2 修复(2026-10-26)：trace 中间件必须**最后注册**（即最外层）。
# Starlette 的 app.middleware("http") 每次把中间件插到最前面，因此"最后注册 = 最外层"。
# 原先 trace 注册在最内层，而 log_requests 在它外层：log_requests 通过 call_next 调进
# 子任务后，trace_middleware 在**子任务**里 set 的 ContextVar 不会回传到父任务上下文，
# 于是 get_trace_id() 恒为空——实测 22/22 条访问日志 trace 段为空（形如 `[] GET /api/...`），
# 而响应头 X-Trace-Id 却是正常的，属于"看起来有、实际没有"。
# 放到最外层后，ContextVar 在进入内层任务前就已赋值，内层均可读到。
app.middleware("http")(trace_middleware)

from web.routes import agent as agent_route
from web.routes import config as config_route
from web.routes import dashboard as dashboard_route
from web.routes import data_health as data_health_route
from web.routes import fund as fund_route
from web.routes import global_market as global_route
from web.routes import holdings as holdings_route
from web.routes import evolution as evolution_route
from web.routes import market as market_route
from web.routes import mcp as mcp_route
from web.routes import monitor as monitor_route
from web.routes import news as news_route
from web.routes import portfolio as portfolio_route
from web.routes import prediction as prediction_route
from web.routes import review as review_route
from web.routes import scripts as scripts_route
from web.routes import skills as skills_route
from web.routes import strategy as strategy_route
from web.routes import trade as trade_route
from src.utils.auth import require_admin

app.include_router(dashboard_route.router, prefix="/api/dashboard", tags=["仪表盘"])
app.include_router(strategy_route.router, prefix="/api/strategy", tags=["策略"])
# 策略自进化 B6(设计文档 §2): 6 端点挂载, 全部 require_admin + 复用回测单飞锁
app.include_router(evolution_route.router, prefix="/api/strategy/evolution", tags=["策略进化"])
app.include_router(trade_route.router, prefix="/api/trade", tags=["交易"])
app.include_router(monitor_route.router, prefix="/api/monitor", tags=["监控"])
app.include_router(config_route.router, prefix="/api/config", tags=["配置"])
app.include_router(market_route.router, prefix="/api/market", tags=["行情"])
# MCP: 只读数据能力暴露给 AI Agent(无 /api 前缀, 标准 JSON-RPC 2.0, 限流 60/min)
app.include_router(mcp_route.router, tags=["MCP"])
app.include_router(agent_route.router, prefix="/api/agent", tags=["AI Agent"])
app.include_router(fund_route.router, prefix="/api/fund", tags=["基金"])
app.include_router(global_route.router, prefix="/api/global", tags=["国际市场"])
app.include_router(scripts_route.router, prefix="/api/scripts", tags=["话术库"])
app.include_router(news_route.router, prefix="/api/news", tags=["消息面"])
app.include_router(holdings_route.router, prefix="/api/holdings", tags=["重仓股板块"])
# 阶段七:数据源健康度(借鉴 zvt recorder 状态;只读,无需鉴权)
app.include_router(data_health_route.router, prefix="/api/data", tags=["数据源健康"])
# 短线复盘 + 出手三问(只读,复用行情数据源)
app.include_router(review_route.router, prefix="/api/review", tags=["短线复盘"])
# 金融技能库 + 一句话调度(只生成方案,不自动执行写操作)
app.include_router(skills_route.router, prefix="/api/agent", tags=["技能调度"])
# 阶段六批次A:组合盯盘/风险/X-Ray/Webhook/账本导入导出(全部挂 require_admin,scan 例外见路由内说明)
app.include_router(portfolio_route.router, prefix="/api/portfolio", tags=["组合阶段六"])
# 时段预测/推荐/准确率闭环(A1~A8 + export;写端点逐个 require_admin,公开读见路由内鉴权表)
app.include_router(prediction_route.router, prefix="/api/prediction", tags=["时段预测"])

_static_dir = Path(__file__).resolve().parent / "static"
if _static_dir.is_dir():
    app.mount("/static", StaticFiles(directory=str(_static_dir), html=True), name="static")


@app.get("/")
async def root(request: Request):
    # S9-19: 重定向必须透传查询串, 否则文档承诺的 ?shell=off 回滚开关从根路径进入时被静默丢弃
    query = request.url.query
    return RedirectResponse(url="/static/index.html" + (("?" + query) if query else ""))


@app.head("/")
async def root_head():
    # Uptime 类监控默认用 HEAD 探活;GET-only 路由对 HEAD 返回 405 会被误判宕机
    return Response(status_code=200)


# ===== P1(2026-11-30)：数据源真实可用性探测 =====
# 根因：原 /api/health 的 `akshare`/`checks.data_source` 只反映"import 成功"，
# 而三个扫描端点在 503 SCAN_DATA_UNAVAILABLE 时 health 仍报 akshare:true ——
# 健康页与真实取数能力脱节。这里对两个核心上游（东财/腾讯）做**浅但真实**的
# 网络探测：各 2s 超时、总守卫 3s、60s TTL 缓存，任何异常都吞掉只记日志
# （探活接口自己绝不能变成新的故障点）。
_PROBE_TTL_S = 60.0
_PROBE_TIMEOUT_S = 2.0
_PROBE_TOTAL_GUARD_S = 3.0
_probe_lock = threading.Lock()
_probe_payload: dict | None = None
_probe_at: float = 0.0
# 有界：2 个上游各一个线程，绝不使用默认 executor（默认池被挂起任务占满会拖慢全站）
_PROBE_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="health-probe")


def _probe_eastmoney() -> dict:
    """东财 push2 轻量探针：委托生产同款会话/端点（data_source_v2）。

    2026-11-30 线上修复：原实现是裸 `requests.get('.../api/qt/ulist.np/get')`，
    既没有生产会话（`_EM_SESSION` 带 Chrome UA + `Referer: https://www.eastmoney.com/`）
    也不是生产端点（`/api/qt/stock/get?secid=1.000001&fields=f12,f43`），
    被上游按 HTTP 502 拒绝 → 把"其实可用"的东财误报成 unavailable，
    健康页因此骗人。现在直接复用 data_source_v2 的生产探测函数：
    请求同源、判据同源（200 且 data 为真），探针才配得上"真实可用性"。
    """
    started = time.monotonic()
    try:
        # 延迟 import：/api/health 属冷启动首屏路径，模块级 import 会拖慢首响应
        from src.core.data_source_v2 import probe_eastmoney_available

        result = probe_eastmoney_available(timeout=_PROBE_TIMEOUT_S)
        if not isinstance(result, dict):
            raise TypeError(f"unexpected probe result: {type(result).__name__}")
        latency = result.get("latency_ms")
        if not isinstance(latency, int):
            latency = int((time.monotonic() - started) * 1000)
        ok = bool(result.get("ok"))
        error = result.get("error")
        if ok:
            return {"ok": True, "latency_ms": latency, "error": None}
        # 失败必须给出非空 error：前端靠它区分"空数据/HTTP 码/网络异常"
        message = error if isinstance(error, str) and error else "probe failed"
        return {"ok": False, "latency_ms": latency, "error": message}
    except Exception as e:  # noqa: BLE001 — 探针失败只记录，不冒泡
        return {"ok": False, "latency_ms": int((time.monotonic() - started) * 1000), "error": type(e).__name__}


def _probe_tencent() -> dict:
    """腾讯行情轻量探针：含 v_sh000001 且 `~` 分段 ≥ 6 即 ok。"""
    import requests

    started = time.monotonic()
    try:
        resp = requests.get(
            "https://qt.gtimg.cn/q=sh000001",
            timeout=_PROBE_TIMEOUT_S,
            headers={"Referer": "https://gu.qq.com/"},
        )
        latency = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            return {"ok": False, "latency_ms": latency, "error": f"HTTP {resp.status_code}"}
        text = resp.text or ""
        if "v_sh000001" not in text:
            return {"ok": False, "latency_ms": latency, "error": "missing v_sh000001"}
        # 腾讯返回 `v_sh000001="1~上证指数~000001~...";` —— 先剥掉 = 左侧与引号，
        # 再按 `~` 分段计数；分段过少说明被网关/WAF 截断（比如只回了 HTML 片段）。
        raw_value = text.split("=", 1)[-1].strip()
        raw_value = raw_value.strip(";").strip('"').strip("'")
        if len(raw_value.split("~")) < 6:
            return {"ok": False, "latency_ms": latency, "error": "short payload"}
        return {"ok": True, "latency_ms": latency, "error": None}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "latency_ms": int((time.monotonic() - started) * 1000), "error": type(e).__name__}


def _probe_data_sources() -> dict:
    """并行探测核心上游，60s TTL 缓存。

    Returns:
        {"probed_at", "cached", "sources": {"eastmoney": {...}, "tencent": {...}},
         "status": "ok"|"partial"|"unavailable"}
    """
    global _probe_payload, _probe_at

    now = time.time()
    with _probe_lock:
        cached_hit = _probe_payload is not None and (now - _probe_at) < _PROBE_TTL_S
        if cached_hit:
            payload = dict(_probe_payload or {})
            payload["cached"] = True
            return payload

    sources: dict[str, dict] = {}
    try:
        futures = {
            "eastmoney": _PROBE_POOL.submit(_probe_eastmoney),
            "tencent": _PROBE_POOL.submit(_probe_tencent),
        }
        done, pending = wait(set(futures.values()), timeout=_PROBE_TOTAL_GUARD_S)
        name_by_future = {future: name for name, future in futures.items()}
        for future in done:
            name = name_by_future[future]
            try:
                sources[name] = future.result(timeout=0)
            except Exception as e:  # noqa: BLE001
                sources[name] = {"ok": False, "latency_ms": 0, "error": type(e).__name__}
        for future in pending:
            # 不调 result()：探针线程不可杀，超时即判失败
            sources[name_by_future[future]] = {
                "ok": False, "latency_ms": int(_PROBE_TOTAL_GUARD_S * 1000), "error": "probe timeout",
            }
    except Exception as e:  # noqa: BLE001 — 探测框架异常也要给出可用的结构
        logger.warning(f"health: data source probe failed: {e}")
    for name in ("eastmoney", "tencent"):
        sources.setdefault(name, {"ok": False, "latency_ms": 0, "error": "not probed"})

    ok_count = sum(1 for info in sources.values() if info.get("ok"))
    status = "ok" if ok_count == len(sources) else ("partial" if ok_count else "unavailable")
    payload = {
        "probed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "cached": False,
        "sources": sources,
        "status": status,
    }
    with _probe_lock:
        _probe_payload = payload
        _probe_at = time.time()
    return dict(payload)


def _runtime_sources_summary() -> dict:
    """运行期数据源状态摘要（真实流量里已经断掉的源）。

    `snapshot()` 会铺满全部登记源（未探测为 unknown），这里压缩成计数 + 名称列表，
    健康页只需关心"哪些真的断了/降级了"。
    """
    try:
        from src.core.data_health import snapshot
        snap = snapshot()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"health: runtime sources snapshot failed: {e}")
        return {"tracked": 0, "down": [], "degraded": [], "unknown": 0}
    sources = snap.get("sources") or []
    down = [s.get("name") for s in sources if s.get("status") == "down"]
    degraded = [s.get("name") for s in sources if s.get("status") == "degraded"]
    unknown = sum(1 for s in sources if s.get("status") == "unknown")
    return {"tracked": len(sources), "down": down, "degraded": degraded, "unknown": unknown}


def _readonly_enabled() -> bool:
    """是否配置了只读/体验令牌（READONLY_TOKENS / READONLY_TOKEN）。"""
    try:
        from src.utils.auth import _get_readonly_tokens
        return bool(_get_readonly_tokens())
    except Exception:  # noqa: BLE001
        return False


@app.get("/api/health")
async def health_check():
    from src.core.ai_service import _check_api_keys

    keys = _check_api_keys()
    # 返回各 key 的配置状态(布尔值,不泄露 key 本身),供前端状态展示与诊断
    has_keys = any([keys.get("ttapi"), keys.get("agnes"), keys.get("tavily"),
                    keys.get("tinyfish"), keys.get("openai_key"), keys.get("api_key")]) or bool(os.getenv("ZHIPU_API_KEY"))
    # 2026-11-08 修复：原实现只查上述 4 个 key + ZHIPU 特判，而 llm_router 实际支持
    # 15+ Provider —— 只配 GROQ/DeepSeek 等其它 Provider 时，AI 完全可用却报
    # ai_ready=false，前端因此显示"AI 不可用"。改为以路由器「实际可用 Provider」
    # 为准，并保留 key 判定作为兜底（例如只配视觉 OCR 凭证、无文本 Provider 的场景）。
    try:
        from src.core.llm_router import get_llm_router
        _providers = get_llm_router().health_check()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"health: llm router probe failed: {exc}")
        _providers = {}
    available_providers = [name for name, info in _providers.items() if info.get("available")]
    # 2026-12-27 Q-26：区分「已配置（未实探）」与「实探通过」，避免在 Provider
    # 上游密钥/服务失效时健康页仍把配置态说成"可用 Provider"。
    _probe_times = [
        info["last_probe"]["at"]
        for info in _providers.values()
        if isinstance(info.get("last_probe"), dict) and info["last_probe"].get("at")
    ]
    ai_availability_basis = "probe" if _probe_times else "config_and_circuit"
    ai_last_probe_at = max(_probe_times) if _probe_times else None
    ai_verified_providers = [
        name for name, info in _providers.items()
        if isinstance(info.get("last_probe"), dict) and info["last_probe"].get("ok") is True
    ]
    has_ai = bool(available_providers) or has_keys
    # 阶段六:把"能不能用"拆成可判定项,状态码仍保持 200(fail-open 探活),
    # 但 degraded=True 让运维/前端一眼看出是"降级运行"而非"完全正常"。
    checks = {
        "data_source": bool(_HAS_AKSHARE and _HAS_CORE),
        "ai": bool(has_ai),
    }
    # P1(2026-11-30)：真实上游探测 + 运行期断源摘要。
    # `data_sources.status` 仍区分 ok / partial / unavailable（单路挂为 partial），
    # 而业务健康 `degraded` 与 `state` 统一：partial 也会标记为 degraded，
    # 不再出现 `degraded:false` 与 `state:"degraded"` 并存的矛盾。
    data_sources = await asyncio.to_thread(_probe_data_sources)
    runtime_sources = _runtime_sources_summary()
    # 2026-12-27 P1-05 / Q-11：三态健康口径（up / degraded / down）。
    # status 恒为 "ok" 仅表示**进程存活**（Render 探活依赖 HTTP 200 + status=ok）；
    # degraded 统一与 state 对齐：state != "up" 时即为 True，杜绝
    # `status:"ok", degraded:false, state:"degraded"` 的自相矛盾。
    reasons: list[str] = []
    if not checks["data_source"]:
        reasons.append("行情数据源依赖缺失（akshare/核心模块未就绪）")
    if not checks["ai"]:
        reasons.append("AI 分析不可用（无可用 Provider）")
    ds_status = data_sources.get("status")
    if ds_status in ("partial", "unavailable"):
        down_names = [
            name for name, info in (data_sources.get("sources") or {}).items()
            if isinstance(info, dict) and info.get("ok") is False
        ]
        label = "全部不可用" if ds_status == "unavailable" else "部分不可用"
        reasons.append(f"核心行情源{label}" + (f"：{'、'.join(down_names)}" if down_names else ""))
    runtime_down = runtime_sources.get("down") or []
    if runtime_down:
        reasons.append(f"运行期断源 {len(runtime_down)} 个：{'、'.join(str(x) for x in runtime_down)}")
    if runtime_sources.get("degraded"):
        reasons.append(f"运行期降级 {len(runtime_sources['degraded'])} 个：{'、'.join(str(x) for x in runtime_sources['degraded'])}")
    hard_down = (not checks["data_source"]) or ds_status == "unavailable"
    if hard_down:
        health_state = "down"
    elif reasons:
        health_state = "degraded"
    else:
        health_state = "up"
    return {
        # 进程存活探针（liveness）：与业务健康三态 state 分离，避免探活失败误杀实例
        "status": "ok",
        "liveness": "ok",
        "degraded": health_state != "up",
        "state": health_state,
        "degraded_reasons": reasons,
        "checks": checks,
        "data_sources": data_sources,
        "runtime_sources": runtime_sources,
        # 部署版本(便于核对线上到底跑的哪个 commit;Render 自动注入 RENDER_GIT_COMMIT)
        "version": (os.getenv("RENDER_GIT_COMMIT") or os.getenv("GIT_COMMIT") or "unknown")[:7],
        "akshare": _HAS_AKSHARE,
        "core_modules": _HAS_CORE,
        "ai_ready": has_ai,
        "ai_keys": keys,
        # 2026-12-27 M-05/M-06：是否配置了只读/体验令牌（READONLY_TOKENS）
        "readonly_enabled": _readonly_enabled(),
        # 路由器视角的**已配置** Provider 列表（空数组表示当前没有任何 LLM 配置）。
        # 是否"实探可用"看 ai_availability_basis / ai_verified_providers，
        # 不要把配置态误读成上游连通性已验证。
        "ai_providers": available_providers,
        "ai_availability_basis": ai_availability_basis,
        "ai_last_probe_at": ai_last_probe_at,
        "ai_verified_providers": ai_verified_providers,
        # 监控指标(借鉴 prometheus/client_python 指标设计)
        "metrics": metrics.snapshot(),
        # P0:缓存命中率统计(借鉴 prometheus client_py 的 info 指标)
        "cache_stats": _get_cache_stats(),
    }


@app.get("/api/health/llm")
async def llm_health_check():
    """LLM Provider 健康检查 - 返回各 Provider 的状态、优先级、限流配置

    2026-11-07 增量：新增 `routing` 段（难度分层路由可观测面）：
    - `routing.tiers`：deep/standard/light 三档的有序 provider 名数组
    - `routing.routes`：每档逐跳的 provider/model/label/available/same_upstream_as
    - `routing.budgets_seconds`：各档当前生效的总预算（秒）
    - `routing.last_routing`：最近一次路由决策（tier/provider/model/latency/fallback）
    - `routing.same_upstream_groups`：同源 Provider 分组（zhipu_glm_45 与 zhipu_glm 共享配额）

    匿名可读，且**绝不含 api_key / Authorization / key 片段**（AC9/AC10）。
    """
    from src.core.llm_router import get_llm_router, _llm_cache
    router = get_llm_router()
    providers = router.health_check()
    probe_times = [
        info["last_probe"]["at"]
        for info in providers.values()
        if isinstance(info.get("last_probe"), dict) and info["last_probe"].get("at")
    ]
    basis = "probe" if probe_times else "config_and_circuit"
    verified_providers = [
        name for name, info in providers.items()
        if isinstance(info.get("last_probe"), dict) and info["last_probe"].get("ok") is True
    ]
    return {
        "status": "ok",
        "total_providers": len(providers),
        # available_providers 历史含义为"已配置且未熔断"，保留兼容；
        # 已实探通过者以 verified_available_providers 为准。
        "available_providers": [name for name, info in providers.items() if info["available"]],
        "verified_available_providers": verified_providers,
        "free_providers": [name for name, info in providers.items() if info["free_tier"]],
        "availability_basis": basis,
        "availability_note": (
            "已通过连通性实探" if basis == "probe"
            else "仅基于配置与熔断状态，尚未实探，不代表上游密钥/服务可用"
        ),
        "last_probe_at": max(probe_times) if probe_times else None,
        "providers": providers,
        # 难度分层路由矩阵（tier → 有序链 / 预算 / 最近一次决策）
        "routing": router.routing_health(),
        # P0:LLM 响应缓存统计(节省免费额度)
        "response_cache": _llm_cache.stats(),
    }


@app.post("/api/health/llm/probe")
def llm_probe(
    provider: str | None = None,
    tier: str | None = None,
    _: None = Depends(require_admin),
):
    """LLM 连通性自检:对单个/全部 Provider 或某个难度档位的链发一条 ping

    Args:
        provider: 指定 Provider 名（如 `agnes`）；与 `tier` 同时给出时 `provider` 优先。
        tier: 按难度档位探活（deep/standard/light）。会用该档的 model 覆盖逐跳打一次，
            例如 `?tier=deep` 会真实探测 zhipu_glm → ly77625 → agnes(agnes-3.0-flash)。
    """
    from fastapi import HTTPException
    from src.core.llm_router import get_llm_router

    result = get_llm_router().probe(name=provider, tier=tier)
    if result.get("status") == "error":
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


def _get_cache_stats() -> dict:
    """聚合各层缓存命中率统计(供 /api/health 返回)

    P0 新增:统一暴露 LLM 缓存 + DataCache 内存层命中率,
    便于运维监控缓存效果,优化 TTL 配置。
    """
    stats: dict = {}
    try:
        from src.core.llm_router import _llm_cache
        stats["llm"] = _llm_cache.stats()
    except Exception:
        pass
    try:
        # 用临时实例获取默认统计(实际命中率在各路由的 DataCache 实例中)
        # 此处仅返回 LLM 缓存统计,DataCache 统计需通过依赖注入获取
        stats["data_cache_note"] = "per-instance stats, see route logs"
    except Exception:
        pass
    return stats
