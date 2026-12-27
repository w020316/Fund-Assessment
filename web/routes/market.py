from __future__ import annotations

import asyncio
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

try:
    import akshare as ak
    _HAS_AKSHARE = True
except ImportError:
    _HAS_AKSHARE = False
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from loguru import logger

from src.analysis.ddx_streak import build_ddx_streak, fetch_flow_streak
from src.core import data_source_v2 as ds2
from src.core.cache import DataCache
from src.core.data_validator import get_data_validator
from src.utils.convert import opt_float, safe_float as _safe_float, safe_str as _safe_str
from web.rate_limiter import limiter

router = APIRouter()

cache = DataCache(default_ttl=60)


class ResponseMeta(BaseModel):
    """API 响应元数据 - 数据质量与来源信息"""
    data_source: str = ""
    quality_score: float = 0.0
    cached: bool = False
    timestamp: str = ""


# M-03(2026-11-17):这是**乐观默认**,不是质量评估结果。
# 只适用于"取数成功、但没有单独评估质量"的端点(如纯转发上游一次真值)。
# ⚠ 任何**可能返回空列表/空字典/降级**的端点必须显式传 quality_score
# (通常用 _rows_quality(...)), 不要依赖这个默认 —— 否则"抓取失败"会拿到
# 80 分 + degraded=False, 前端无法区分"确实没有数据"与"没拿到数据"。
# 本轮**不**把默认值改成 fail-closed(50/0):全文件 60+ 处调用点会一起翻成
# degraded, 把健康端点误标成降级。已确认这是有意的范围收敛, 记为遗留项。
_DEFAULT_QUALITY = 80.0


_CODE_RE = re.compile(r"^\d{6}$")


def _code_or_422(code: str = Query("", description="股票代码(可选,为空时走默认标的)")) -> str:
    """可选股票代码校验: 空串放行, 非空必须是 6 位数字(A-09, 2026-11-17)。

    根因: `/margin`、`/block_trades`、`/shareholder` 原先把 `code: Query("")` 原样
    拼进上游 filter(`f'(SCODE="{code}")'`), 攻击者传 `600519")+OR+(1=1` 就能改写
    东财查询条件;异常又被 `except Exception` 吞成"无数据", 接口成了任意报表探测器。
    这里不用 `Query(pattern=...)`:那会把空串也判 422, 破坏前端 `code ? code : '600519'`
    的兜底。data_source_v2 侧另有 `_is_stock_code` 做纵深防御(连请求都不发)。
    """
    if code and not _CODE_RE.fullmatch(code):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_STOCK_CODE",
                "message": "股票代码必须是 6 位数字(例如 600519)。",
                "field": "code",
            },
        )
    return code


def _code_strict(code: str = Query(..., description="股票代码")) -> str:
    """必填股票代码校验: 必须 6 位数字(S9-04, 2026-11-24)。

    根因: /chanlun、/signals 只限长度未限字符集, 非法串会打进 pytdx 二进制
    协议与缓存 key, 绕过 A-09 后建立的 `_CODE_RE` 统一防线。必填端点不能
    复用 `_code_or_422`(它放行空串), 故单独收口;detail 结构与其保持一致。
    """
    if not _CODE_RE.fullmatch(code):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_STOCK_CODE",
                "message": "股票代码必须是 6 位数字(例如 600519)。",
                "field": "code",
            },
        )
    return code


# python 的 `_` 作为依赖参数名只表示"这一项不参与业务逻辑"，FastAPI 仍会执行它。
# 白名单按**端点**收敛，不做全站铺开：全站严格校验会打断既有客户端（比如前端
# cache-buster 用的 `_t=1`），只挂 K 线/缠论/信号这三个本次修复涉及的端点。
#
# 2026-11-30 收口：白名单必须按**端点**拆分，不能三端点共用一份。
# `limit` 只是 stock_kline 的 `count` 兼容别名，chanlun / signals 的入参里**没有**
# 它 —— 共用白名单会让 `?limit=3` 被放行、然后被 FastAPI 静默丢弃，正好是本类
# 缺陷（静默忽略）的翻版，只是换了个端点。
_KLINE_QUERY_WHITELIST: frozenset[str] = frozenset(
    {"code", "period", "count", "limit", "refresh", "_t", "_", "token"}
)
# chanlun / signals 的真实入参：code(depends) + period + count，外加前端
# cache-buster（`_t`）与 `token` / `_` / `refresh` 这些已知通用参数。
_CHANLUN_QUERY_WHITELIST: frozenset[str] = frozenset(
    {"code", "period", "count", "refresh", "_t", "_", "token"}
)
_SIGNALS_QUERY_WHITELIST: frozenset[str] = frozenset(
    {"code", "period", "count", "refresh", "_t", "_", "token"}
)


def _reject_unknown_query_for(allowed: frozenset[str]):
    """工厂：为单个端点生成"未知查询参数 → 400"的依赖（C-06，2026-11-30）。

    根因：FastAPI 默认忽略未声明的 query 参数，调用方传 `limit=3`（并不存在的
    参数名）既不报错也不生效，前端以为"取了 3 条"而实际拿到 120 条 —— 静默错误
    比 400 危险得多。这里显式拒绝，并回传**该端点**允许的参数集合，便于调用方自查。

    Args:
        allowed: 该端点接受的全部查询参数名（必须与函数签名逐一对应）。

    Returns:
        可直接用于 ``Depends(...)`` 的依赖函数。
    """

    def _reject_unknown_query(request: Request) -> None:
        """校验查询参数；有未知项则抛 400。"""
        unknown = sorted({k for k in request.query_params.keys() if k not in allowed})
        if unknown:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "UNKNOWN_QUERY_PARAM",
                    "message": f"不支持的查询参数: {', '.join(unknown)}",
                    "allowed": sorted(allowed),
                },
            )

    return _reject_unknown_query


# 三个端点各自的依赖实例（在模块加载时绑定好白名单，避免每次请求重复构造）。
_reject_kline_query = _reject_unknown_query_for(_KLINE_QUERY_WHITELIST)
_reject_chanlun_query = _reject_unknown_query_for(_CHANLUN_QUERY_WHITELIST)
_reject_signals_query = _reject_unknown_query_for(_SIGNALS_QUERY_WHITELIST)


# mootdx 是常驻 socket 客户端, 挂起时 to_thread 会占用默认执行器线程且不可取消;
# 与 strategy.py 扫描端点同款: 专用 2 线程池 + wait_for, 把挂起面封顶在池内(S9-01)。
_KLINE_POOL_SIZE = 2
_kline_pool = ThreadPoolExecutor(max_workers=_KLINE_POOL_SIZE, thread_name_prefix="kline")
_KLINE_TIMEOUT_S = 15.0


def _rows_quality(rows: Any, base: float = _DEFAULT_QUALITY) -> float:
    """按"有没有拿到行"给质量分:空 → 0.0(降级), 非空 → base。

    A-07(2026-11-17):/hot_stocks、/hot_stocks_signal、/news、/global_news 此前
    取到空列表也走 `_build_meta` 的乐观默认 80 分, 前端于是拿到
    `degraded=false` + 空列表, 把"抓取失败"读成"今天没有"。
    """
    return float(base) if rows else 0.0


def _build_meta(
    data_source: str,
    cached: bool = False,
    quality_score: float | None = None,
    stale: bool = False,
    extra: dict | None = None,
) -> dict:
    """构建响应元数据"""
    resolved_quality = (
        quality_score
        if quality_score is not None
        else (100.0 if cached else _DEFAULT_QUALITY)
    )
    meta = ResponseMeta(
        data_source=data_source,
        quality_score=resolved_quality,
        cached=cached,
        timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    ).model_dump()
    # 2026-11-05 R-06: 显式的降级信号。质量分 < 70(最常见于空数据/降级路径的 0.0)
    # 时标记 degraded, 前端据此展示"数据降级", 避免把默认 80/100 当成真实质量。
    meta["degraded"] = resolved_quality < 70
    # 2026-10-26：stale=True 表示"这份数据已过 TTL，正在后台刷新"，
    # 前端可据此显示"数据稍有延迟"，也便于线上排查命中路径。
    if stale:
        meta["stale"] = True
    # 2026-11-07 U6：允许各接口补充结构化元信息（如个股详情的 sections/completeness），
    # 前端据此区分"这一块真的没有数据"与"这一块是 0"。
    if extra:
        meta.update(extra)
    return meta


def _meta_source(name: str, default: str = "eastmoney") -> str:
    """数据源模块最近一次实际使用的上游（兜底生效时不谎报 eastmoney）。"""
    try:
        return ds2.get_last_source(name, default)
    except Exception:
        return default


def _flow_field_quality(rows, field: str) -> tuple[float | None, dict]:
    """板块资金流字段完整度 → 需要覆盖的质量分与附加元信息。

    2026-11-08 修复：上游在东财资金流接口失效时仍会返回 50 条板块，但
    ``main_net_inflow`` 全为 0。此时若沿用默认质量分（新鲜 80 / 缓存 100），
    前端会把"没拿到资金流"渲染成"资金流为 0"，用户看到 50 行数据会误以为
    一切正常 —— 这比空容器更危险，因为空容器至少诚实。

    返回 ``(quality_score 或 None, extra)``：``None`` 表示数据健康、维持原有
    默认质量分，不改变既有行为；仅在全 0 或低完整度时才下调，使 ``degraded``
    为真，前端据此显示"不可用"而不是 0。
    """
    total = len(rows) if rows else 0
    if total == 0:
        return 0.0, {"unavailable_fields": [field], "field_completeness": {field: 0.0}}

    def _val(row):
        if isinstance(row, dict):
            return row.get(field)
        return getattr(row, field, None)

    non_zero = sum(1 for r in rows if _val(r) not in (None, 0, 0.0))
    if non_zero == 0:
        return 0.0, {"unavailable_fields": [field], "field_completeness": {field: 0.0}}
    ratio = non_zero / total
    extra = {"field_completeness": {field: round(ratio, 2)}}
    if ratio < 0.6:
        return 60.0, extra
    return None, extra


def _flow_fields_quality(rows, fields: tuple[str, ...]) -> tuple[float | None, dict]:
    """多字段版本：任一字段全 0 都记入 unavailable_fields，质量分取最差值。"""
    worst: float | None = None
    completeness: dict[str, float] = {}
    unavailable: list[str] = []
    for f in fields:
        q, extra = _flow_field_quality(rows, f)
        completeness.update(extra.get("field_completeness", {}))
        unavailable.extend(extra.get("unavailable_fields", []))
        if q is not None and (worst is None or q < worst):
            worst = q
    out: dict = {"field_completeness": completeness}
    if unavailable:
        out["unavailable_fields"] = unavailable
    return worst, out


# ===== stale-while-revalidate（2026-10-26）=====
# 背景：/api/market/hot_stocks 冷态实测 0.999s、/sector_ranking 0.586s，
# 而 TTL 分别只有 60s —— 每逢过期的那一位用户就要等完整一轮外部请求，
# 这正是首屏 LCP 被拉到 1.3s+ 的直接原因（阶段 0 §4.3）。
# 策略：过期但在容忍窗口内 → 立即返回旧数据并投递后台刷新任务；
# 同一 key 只允许一个在途刷新，避免并发过期时打爆上游。
_refreshing: set[str] = set()


def _schedule_refresh(cache_key: str, fetcher, describe: str) -> None:
    """后台刷新缓存（fire-and-forget，异常只记日志）。"""
    if cache_key in _refreshing:
        return
    _refreshing.add(cache_key)

    async def _run() -> None:
        try:
            data = await fetcher()
            if data is not None:
                cache.set(cache_key, data)
                logger.debug(f"SWR 后台刷新完成: {cache_key}")
        except Exception as e:
            logger.warning(f"SWR 后台刷新失败 {describe}: {type(e).__name__}: {e}")
        finally:
            _refreshing.discard(cache_key)

    try:
        asyncio.create_task(_run())
    except RuntimeError as e:  # 无事件循环（如同步调用场景）
        _refreshing.discard(cache_key)
        logger.warning(f"SWR 无法投递后台任务 {describe}: {e}")


class StockRealtimeItem(BaseModel):
    """个股实时行情(C-02 收尾 2026-11-17)。数值字段可为 None —— 上游(腾讯/新浪)
    对停牌/退市/异常行可能返回空串或缺失字段, 缺失必须如实为空(前端渲染「—」),
    不能强制成 0 冒充"0.00 / 0.00%"。与 HotStocksItem(M-04)同一口径。"""
    code: str
    name: str
    price: float | None = None
    change: float | None = None
    change_pct: float | None = None
    volume: float | None = None
    amount: float | None = None
    high: float | None = None
    low: float | None = None
    open: float | None = None
    prev_close: float | None = None


class KlineItem(BaseModel):
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float


class FundRealtimeItem(BaseModel):
    code: str
    name: str
    nav: float
    estimated_nav: float
    change: float
    change_pct: float
    update_time: str


class FundHistoryItem(BaseModel):
    date: str
    nav: float
    acc_nav: float
    change_pct: float


class IndexRealtimeItem(BaseModel):
    """指数实时行情(C-02 收尾 2026-11-17)。数值字段可为 None, 缺失渲染「—」。"""
    code: str
    name: str
    price: float | None = None
    change: float | None = None
    change_pct: float | None = None
    volume: float | None = None
    amount: float | None = None
    # 腾讯指数行情 parts[37] 口径为万元；显式透出单位供前端统一换算（Q-04 / C-03）
    amount_unit: str = "wan_yuan"


class HotStocksItem(BaseModel):
    """热门股条目。数值字段可为 None —— 上游对退市/停牌股返回 `-`,
    缺失必须如实为空(前端渲染「—」), 不能强制成 0 冒充"0.00%"。M-04。"""
    code: str
    name: str
    price: float | None = None
    change_pct: float | None = None
    volume: float | None = None
    amount: float | None = None


class HotStocksResponse(BaseModel):
    top_gainers: list[HotStocksItem]
    top_losers: list[HotStocksItem]
    top_volume: list[HotStocksItem]


class SectorFlowItem(BaseModel):
    """板块资金流(C-02 收尾 2026-11-17)。数值字段可为 None:
    "主力净流入 0" 与 "没拿到资金流" 是两件事, 缺失不得伪造成 0;
    完整度由 _flow_field_quality 如实计入(None 不算 non-zero), 前端按
    unavailable_fields / 「—」区分。"""
    sector: str
    code: str = ""
    change_pct: float | None = None
    main_net_inflow: float | None = None
    large_order_ratio: float | None = None


class SectorStockItem(BaseModel):
    """板块成分股。价格/涨跌幅/成交额缺失均为 None, 不补 0。"""
    code: str
    name: str
    price: float | None = None
    change_pct: float | None = None
    amount: float | None = None


@router.get("/stock_realtime")
async def stock_realtime(codes: str = Query(..., max_length=200, description="股票代码，逗号分隔(最多20个)")):
    # P2-2 修复(2026-07-30):限制 codes 长度+数量,防止超长字符串撑大缓存键和外部请求 URL
    code_list = [c.strip() for c in codes.split(",") if c.strip()]
    if len(code_list) > 20:
        raise HTTPException(400, "单次最多查询 20 个股票代码")
    cache_key = f"market:stock_realtime:{codes}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("tencent", cached=True)}
    # P1 修复(2026-08-01):整个函数体包裹,确保数据源/模型构造/cache.set 异常也返回空数据而非 500
    try:
        data = await asyncio.to_thread(ds2.get_realtime_quote_tencent, code_list)
        result: list[StockRealtimeItem] = []
        for item in data:
            # C-02 收尾(2026-11-17):数值字段缺失 → None, 不再 _safe_float 兜 0。
            # 涨跌额缺失或为 0 且价/昨收齐全时, 用真实数据推导(与旧口径一致);
            # 价/昨收也缺失时保持 None, 绝不静默当 0。
            price = opt_float(item.get("price"))
            prev_close = opt_float(item.get("prev_close"))
            change = opt_float(item.get("change"))
            if change in (None, 0.0) and price is not None and prev_close not in (None, 0.0):
                change = round(price - prev_close, 2)
            result.append(StockRealtimeItem(
                code=_safe_str(item.get("code")),
                name=_safe_str(item.get("name")),
                price=price,
                change=change,
                change_pct=opt_float(item.get("change_pct")),
                volume=opt_float(item.get("volume")),
                amount=opt_float(item.get("amount")),
                high=opt_float(item.get("high")),
                low=opt_float(item.get("low")),
                open=opt_float(item.get("open")),
                prev_close=prev_close,
            ))
        cache.set(cache_key, result)
        quality_score = 80.0
        if result:
            validator = get_data_validator()
            scores = []
            for r in result:
                vr = validator.validate_quote(r.model_dump())
                scores.append(vr.quality_score)
            quality_score = sum(scores) / len(scores) if scores else 80.0
        return {"data": result, "_meta": _build_meta("tencent", cached=False, quality_score=quality_score)}
    except Exception as e:
        logger.warning(f"stock_realtime failed: {e}")
        return {"data": [], "_meta": _build_meta("tencent", cached=False, quality_score=0.0)}


@router.get("/stock_kline")
async def stock_kline(
    request: Request,
    code: str = Query(..., description="股票代码"),
    period: str = Query("daily", pattern="^(daily|weekly|monthly)$", description="周期: daily/weekly/monthly"),
    count: int | None = Query(None, ge=1, le=500, description="返回条数(最大500)"),
    limit: int | None = Query(None, ge=1, le=500, description="count 的兼容别名"),
    _: None = Depends(_reject_kline_query),
):
    """个股 K 线。

    C-06(2026-11-30)：原 `count: int = Query(120)` 会静默忽略调用方传的 `limit=3`
    ——不报错也不生效，前端以为拿到了 3 条。现在 `limit` 是显式别名：
    只传一个就用它；都传且不一致 → 400；未知查询参数 → 400（见
    ``_reject_unknown_query_for`` / ``_KLINE_QUERY_WHITELIST``）。
    """
    # 解析条数：都没传→120；只传一个→用它；都传且不等→400 conflict
    if count is not None and limit is not None:
        if count != limit:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "PARAM_CONFLICT",
                    "message": f"count 与 limit 不一致(count={count}, limit={limit}),请只传一个",
                    "retryable": False,
                },
            )
        resolved_count = count
        limit_alias_used = False
    elif count is not None:
        resolved_count = count
        limit_alias_used = False
    elif limit is not None:
        resolved_count = limit
        limit_alias_used = True
    else:
        resolved_count = 120
        limit_alias_used = False
    length_extra = {"limit_alias_used": limit_alias_used}

    cache_key = f"market:stock_kline:{code}:{period}:{resolved_count}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {
            "data": cached,
            "_meta": _build_meta(
                "multi", cached=True,
                extra={"count": len(cached or []), **length_extra},
            ),
        }
    # P1 修复(2026-08-01):整个函数体包裹,确保数据源/模型构造/cache.set 异常也返回空数据而非 500
    try:
        data = await asyncio.to_thread(ds2.get_kline_mootdx, code, period=period, count=resolved_count)
        result: list[KlineItem] = []
        for item in data:
            result.append(KlineItem(
                date=_safe_str(item.get("date")),
                open=_safe_float(item.get("open")),
                high=_safe_float(item.get("high")),
                low=_safe_float(item.get("low")),
                close=_safe_float(item.get("close")),
                volume=_safe_float(item.get("volume")),
                amount=_safe_float(item.get("amount")),
            ))
        cache.set(cache_key, result, ttl=300)
        quality_score = 80.0
        if result:
            validator = get_data_validator()
            vr = validator.validate_kline([r.model_dump() for r in result], expected_count=resolved_count)
            quality_score = vr.quality_score
        return {
            "data": result,
            "_meta": _build_meta(
                "multi", cached=False, quality_score=quality_score,
                extra={"count": len(result), **length_extra},
            ),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"stock_kline failed: {e}")
        return {
            "data": [],
            "_meta": _build_meta(
                "multi", cached=False, quality_score=0.0,
                extra={"count": 0, **length_extra},
            ),
        }


@router.get("/chanlun")
async def chanlun_structure(
    code: str = Depends(_code_strict),
    period: str = Query("daily", pattern="^(daily|weekly|monthly)$", description="周期"),
    count: int = Query(180, ge=60, le=500, description="K 线条数"),
    _: None = Depends(_reject_chanlun_query),
):
    """简化缠论结构：分型 / 笔 / 中枢 / MACD 面积背驰 / 买卖点观察。

    注意：本端点**没有** `limit` 参数（它只是 stock_kline 的 count 别名），
    因此 `?limit=3` 会被 ``_CHANLUN_QUERY_WHITELIST`` 判为未知参数返回 400，
    而不是放行后静默忽略。
    """
    cache_key = f"market:chanlun:{code}:{period}:{count}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("multi", cached=True)}
    try:
        loop = asyncio.get_running_loop()
        rows = await asyncio.wait_for(
            loop.run_in_executor(
                _kline_pool, lambda: ds2.get_kline_mootdx(code, period=period, count=count)
            ),
            timeout=_KLINE_TIMEOUT_S,
        )
        from src.analysis.chanlun import analyze_chanlun
        data = analyze_chanlun(rows, code=code, period=period)
        quality = 80.0 if data.get("available") else 0.0
        cache.set(cache_key, data, ttl=300)
        return {"data": data, "_meta": _build_meta("multi", cached=False, quality_score=quality)}
    except Exception as e:
        logger.warning(f"chanlun failed: {e}")
        payload = {
            "code": code, "period": period, "available": False,
            "reason": "K 线获取失败，暂无法做结构分析",
            "bars": [], "fractals": [], "strokes": [], "pivots": [],
            "divergence": None, "signals": [], "summary": None,
            "note": "简化缠论：仅供结构参考，不构成买卖建议。",
        }
        return {"data": payload, "_meta": _build_meta("multi", cached=False, quality_score=0.0)}


@router.get("/signals")
async def stock_signals(
    code: str = Depends(_code_strict),
    period: str = Query("daily", pattern="^(daily|weekly|monthly)$", description="周期"),
    count: int = Query(180, ge=60, le=500, description="K 线条数"),
    _: None = Depends(_reject_signals_query),
):
    """个股多信号扫描（规则引擎，不含 LLM）。

    注意：本端点**没有** `limit` 参数（它只是 stock_kline 的 count 别名），
    因此 `?limit=3` 会被 ``_SIGNALS_QUERY_WHITELIST`` 判为未知参数返回 400。
    """
    cache_key = f"market:signals:{code}:{period}:{count}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("multi", cached=True)}
    try:
        loop = asyncio.get_running_loop()
        rows = await asyncio.wait_for(
            loop.run_in_executor(
                _kline_pool, lambda: ds2.get_kline_mootdx(code, period=period, count=count)
            ),
            timeout=_KLINE_TIMEOUT_S,
        )
        from src.analysis.signal_scan import scan_signals
        data = scan_signals(rows, code=code, period=period)
        quality = 80.0 if data.get("available") else 0.0
        cache.set(cache_key, data, ttl=300)
        return {"data": data, "_meta": _build_meta("multi", cached=False, quality_score=quality)}
    except Exception as e:
        logger.warning(f"stock_signals failed: {e}")
        payload = {
            "code": code, "period": period, "available": False,
            "reason": "K 线获取失败，暂无法扫描信号",
            "bars": 0, "signals": [], "summary": None,
            "note": "规则信号：不含 LLM，不构成买卖建议。",
        }
        return {"data": payload, "_meta": _build_meta("multi", cached=False, quality_score=0.0)}


@router.get("/fund_realtime")
async def fund_realtime(codes: str = Query(..., description="基金代码，逗号分隔")):
    code_list = [c.strip() for c in codes.split(",") if c.strip()]
    if not code_list or any(not _CODE_RE.fullmatch(c) for c in code_list):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_STOCK_CODE",
                "message": "基金代码必须是 6 位数字(多个代码用逗号分隔)。",
                "field": "codes",
            },
        )
    cache_key = f"market:fund_realtime:{','.join(code_list)}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("akshare", cached=True)}
    data_source = "akshare"
    if _HAS_AKSHARE:
        result: list[FundRealtimeItem] = []
        try:
            for fund_code in code_list:
                try:
                    df = await asyncio.to_thread(ak.fund_em_open_fund_info, fund_code, indicator="单位净值走势")
                    if df is None or df.empty:
                        continue
                    latest = df.iloc[-1]
                    prev = df.iloc[-2] if len(df) >= 2 else latest
                    nav = _safe_float(latest.get("单位净值"))
                    prev_nav = _safe_float(prev.get("单位净值"))
                    change = nav - prev_nav if prev_nav != 0 else 0.0
                    change_pct = (change / prev_nav * 100) if prev_nav != 0 else 0.0
                    result.append(FundRealtimeItem(
                        code=fund_code, name="", nav=nav, estimated_nav=nav,
                        change=round(change, 4), change_pct=round(change_pct, 2),
                        update_time=_safe_str(latest.get("净值日期")),
                    ))
                except Exception:
                    continue
        except Exception as e:
            logger.warning(f"fetch fund_realtime via akshare failed: {e}")
        if result:
            cache.set(cache_key, result)
            return {"data": result, "_meta": _build_meta("akshare", cached=False)}
    data = await asyncio.to_thread(ds2.get_fund_realtime_tencent, code_list)
    result = [FundRealtimeItem(**item) for item in data]
    data_source = "tencent"
    cache.set(cache_key, result)
    return {"data": result, "_meta": _build_meta(data_source, cached=False)}


@router.get("/fund_history")
async def fund_history(
    code: str = Depends(_code_strict),
    period: str = Query("1y", description="周期: 1m/3m/6m/1y/3y/all"),
    days: Optional[int] = Query(None, ge=1, le=500, description="仅保留最近 N 条交易日净值（1–500）"),
):
    cache_key = f"market:fund_history:{code}:{period}"
    cached = cache.get(cache_key)
    if cached is not None:
        sliced = cached[-days:] if days is not None else cached
        return {"data": sliced, "_meta": _build_meta("akshare", cached=True)}
    data_source = "akshare"
    if _HAS_AKSHARE:
        try:
            df = await asyncio.to_thread(ak.fund_em_open_fund_info, code, indicator="单位净值走势")
            if df is None or df.empty:
                result = await asyncio.to_thread(_fund_history_tencent_fallback, code, period)
                data_source = "tencent"
                cache.set(cache_key, result, ttl=300)
                sliced = result[-days:] if days is not None else result
                return {"data": sliced, "_meta": _build_meta(data_source, cached=False)}
            period_days = {"1m": 30, "3m": 90, "6m": 180, "1y": 365, "3y": 1095, "all": 99999}
            window_days = period_days.get(period, 365)
            cutoff = datetime.now() - timedelta(days=window_days)
            df["净值日期"] = pd.to_datetime(df["净值日期"], errors="coerce")
            df = df[df["净值日期"] >= cutoff].sort_values("净值日期")
            result: list[FundHistoryItem] = []
            prev_nav: Optional[float] = None
            for _, row in df.iterrows():
                nav = _safe_float(row.get("单位净值"))
                acc_nav = _safe_float(row.get("累计净值"), nav)
                if prev_nav is not None and prev_nav != 0:
                    change_pct = round((nav - prev_nav) / prev_nav * 100, 2)
                else:
                    change_pct = 0.0
                result.append(FundHistoryItem(
                    date=_safe_str(row.get("净值日期"))[:10],
                    nav=nav, acc_nav=acc_nav, change_pct=change_pct,
                ))
                prev_nav = nav
            cache.set(cache_key, result, ttl=300)
            sliced = result[-days:] if days is not None else result
            return {"data": sliced, "_meta": _build_meta("akshare", cached=False)}
        except Exception as e:
            logger.warning(f"fetch fund_history via akshare failed: {e}")
    result = await asyncio.to_thread(_fund_history_tencent_fallback, code, period)
    data_source = "tencent"
    cache.set(cache_key, result, ttl=300)
    sliced = result[-days:] if days is not None else result
    return {"data": sliced, "_meta": _build_meta(data_source, cached=False)}


def _fund_history_tencent_fallback(code: str, period: str) -> list[FundHistoryItem]:
    data = ds2.get_fund_history_tencent(code, period=period)
    return [FundHistoryItem(**item) for item in data]


@router.get("/index_realtime")
async def index_realtime():
    units_extra = {"units": {"amount": "wan_yuan", "volume": "lots"}}
    cache_key = "market:index_realtime"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("tencent", cached=True, extra=units_extra)}
    # P1 修复(2026-07-31):整个函数体包裹,确保模型构造/cache.set 异常也返回空数据而非 500
    try:
        data = await asyncio.to_thread(ds2.get_index_realtime)
        result: list[IndexRealtimeItem] = []
        for item in data:
            # C-02 收尾(2026-11-17):缺失 → None, 前端渲染「—」, 不伪造成 0。
            result.append(IndexRealtimeItem(
                code=_safe_str(item.get("code")),
                name=_safe_str(item.get("name")),
                price=opt_float(item.get("price")),
                change=opt_float(item.get("change")),
                change_pct=opt_float(item.get("change_pct")),
                volume=opt_float(item.get("volume")),
                amount=opt_float(item.get("amount")),
            ))
        cache.set(cache_key, result)
        return {"data": result, "_meta": _build_meta("tencent", cached=False, extra=units_extra)}
    except Exception as e:
        logger.warning(f"index_realtime failed: {e}")
        return {"data": [], "_meta": _build_meta("tencent", cached=False, quality_score=0.0, extra=units_extra)}


_HOT_STOCKS_SOURCE_KEY = "market:hot_stocks:source"


async def _fetch_hot_stocks() -> dict:
    """抓取三大排行（三个外部请求并行）。抽出来供"首次请求"与"后台刷新"复用。"""
    top_gainers_data, top_losers_data, top_volume_data = await asyncio.gather(
        asyncio.to_thread(ds2.get_stock_ranking_em, "f3", 0, 10),
        asyncio.to_thread(ds2.get_stock_ranking_em, "f3", 1, 10),
        asyncio.to_thread(ds2.get_stock_ranking_em, "f6", 0, 10),
    )

    def _to_item(item: dict) -> HotStocksItem:
        return HotStocksItem(
            code=_safe_str(item.get("code")),
            name=_safe_str(item.get("name")),
            # M-04: `_opt_float` 只把"真的缺失"变成 None, 有值语义不变
            price=opt_float(item.get("price")),
            change_pct=opt_float(item.get("change_pct")),
            volume=opt_float(item.get("volume")),
            amount=opt_float(item.get("amount")),
        )

    payload = HotStocksResponse(
        top_gainers=[_to_item(i) for i in top_gainers_data],
        top_losers=[_to_item(i) for i in top_losers_data],
        top_volume=[_to_item(i) for i in top_volume_data],
    ).model_dump()
    # 三个榜各自走"东财→新浪"兜底，记下实际来源，供缓存命中时也能如实标注
    marks = {
        ds2.get_last_source(f"stock_ranking:{field}:{order}", "")
        for field, order in (("f3", 0), ("f3", 1), ("f6", 0))
    } - {""}
    source = marks.pop() if len(marks) == 1 else ("mixed" if marks else "eastmoney")
    cache.set(_HOT_STOCKS_SOURCE_KEY, source, ttl=660)
    return payload


def _hot_stocks_rows(payload: Any) -> list:
    """三个榜单合并成一行列表: **三个都为空**才算"没拿到数据"。"""
    if not isinstance(payload, dict):
        return []
    rows: list = []
    for key in ("top_gainers", "top_losers", "top_volume"):
        rows.extend(payload.get(key) or [])
    return rows


@router.get("/hot_stocks")
async def hot_stocks():
    cache_key = "market:hot_stocks"
    cached, is_stale = cache.get_with_stale(cache_key, max_stale=600)
    if cached is not None:
        if is_stale:
            _schedule_refresh(cache_key, _fetch_hot_stocks, "hot_stocks")
        source = cache.get(_HOT_STOCKS_SOURCE_KEY) or "eastmoney"
        return {
            "data": cached,
            "_meta": _build_meta(
                source, cached=True, stale=is_stale,
                # 缓存命中非空时沿用 _build_meta(cached=True) 的 100 分约定,
                # 只有"缓存的也是空集合"才降到 0(degraded)
                quality_score=_rows_quality(_hot_stocks_rows(cached), base=100.0),
            ),
        }
    # P1 修复(2026-07-31):整个函数体包裹,确保模型构造/cache.set 异常也返回空数据而非 500
    try:
        payload = await _fetch_hot_stocks()
        cache.set(cache_key, payload)
        source = cache.get(_HOT_STOCKS_SOURCE_KEY) or "eastmoney"
        return {
            "data": payload,
            "_meta": _build_meta(
                source, cached=False,
                quality_score=_rows_quality(_hot_stocks_rows(payload)),
            ),
        }
    except Exception as e:
        logger.warning(f"hot_stocks failed: {e}")
        return {"data": HotStocksResponse(top_gainers=[], top_losers=[], top_volume=[]).model_dump(), "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


class DdxStreakItem(BaseModel):
    code: str
    name: str
    price: float | None = None
    change_pct: float | None = None
    streak: int
    net_today: float | None = None
    net_sum: float | None = None
    ratio_today: float | None = None
    start_date: str | None = None
    end_date: str | None = None
    source: str | None = None


class StockFlowPoint(BaseModel):
    date: str
    main_net: float
    main_ratio: float | None = None
    super_large_net: float | None = None
    large_net: float | None = None
    medium_net: float | None = None
    small_net: float | None = None


class StockFlowStreak(BaseModel):
    code: str
    streak: int | None = None
    net_today: float | None = None
    net_sum: float | None = None
    ratio_today: float | None = None
    start_date: str | None = None
    end_date: str | None = None
    source: str = "unavailable"
    history_available: bool = False
    history: list[StockFlowPoint] = Field(default_factory=list)


_DDX_CANDIDATES = 12
_DDX_WORKERS = 3
_DDX_TTL = 300
# A-04(2026-11-17):limit 直接参与缓存键,任意取值(1..30)会把缓存打散成 30 份,
# 等价于绕过 300s 缓存反复全量取数。归一到 3 个档位,缓存键只有 3 种。
_DDX_LIMIT_TIERS = (5, 10, 12)


def _normalize_ddx_limit(limit: int) -> int:
    """把 1..30 的 limit 归一化到 ``_DDX_LIMIT_TIERS`` 中"不小于请求值"的最小档。

    语义是"至少给这么多":请求 3 条也按 5 条取数并缓存(前端只展示需要的前 N 条),
    请求 20 条则封顶 12 条(候选池本身最多 12 只,再多也拿不到)。
    """
    for tier in _DDX_LIMIT_TIERS:
        if limit <= tier:
            return tier
    return _DDX_LIMIT_TIERS[-1]


# 上游（东财个股资金流）对突发请求敏感：一轮全部失败后冷却 2 分钟，
# 避免工作台每分钟重试把 IP 打进限流，反而拖垮其他东财接口。
_DDX_FAIL_COOLDOWN = 120
_ddx_failed_at: float = 0.0
_ddx_refreshing: set[str] = set()


async def _ddx_candidates(limit: int = _DDX_CANDIDATES) -> list[dict]:
    """候选池：东财涨幅/成交额 TOP10，不足时用同花顺涨停池补齐。

    两个来源互相兜底：东财排行被限流时，同花顺仍能给出当日强势股，
    避免资金连增面板直接空掉。
    """
    payload = cache.get("market:hot_stocks")
    if payload is None:
        payload = await _fetch_hot_stocks()
        cache.set("market:hot_stocks", payload)
    seen: set[str] = set()
    out: list[dict] = []
    for bucket in ("top_gainers", "top_volume"):
        for row in payload.get(bucket) or []:
            code = _safe_str(row.get("code"))
            if not code or code in seen:
                continue
            seen.add(code)
            out.append({
                "code": code,
                "name": _safe_str(row.get("name")),
                "price": _safe_float(row.get("price")),
                "change_pct": _safe_float(row.get("change_pct")),
            })
            if len(out) >= limit:
                return out
    if len(out) < limit:
        try:
            ths = await asyncio.wait_for(asyncio.to_thread(ds2.get_hot_stocks_ths), timeout=2.5)
        except Exception as e:
            logger.warning(f"ddx candidates ths fallback skipped: {type(e).__name__}: {e}")
            ths = []
        for row in ths or []:
            code = _safe_str(row.get("code"))
            if not code or code in seen:
                continue
            seen.add(code)
            out.append({
                "code": code,
                "name": _safe_str(row.get("name")),
                "price": _safe_float(row.get("price")),
                "change_pct": _safe_float(row.get("change_pct")),
            })
            if len(out) >= limit:
                break
    return out


def _ddx_quality(payload: dict) -> float:
    """按候选池成败数推导质量分；缓存命中与新鲜取数共用同一口径。"""
    sampled = int(payload.get("sampled") or 0)
    failed = int(payload.get("failed") or 0)
    return 0.0 if sampled == 0 or failed >= sampled else (60.0 if failed else 100.0)


def _ddx_source(sources: dict) -> str:
    """meta.data_source 反映实际取数来源；多源混合时标 multi。"""
    keys = [k for k in (sources or {}) if k]
    if not keys:
        return "eastmoney"
    return keys[0] if len(keys) == 1 else "multi"


async def _build_ddx_payload(limit: int, min_days: int) -> tuple[dict, float]:
    """拉取候选池资金流并生成响应体；返回 (payload, quality_score)。"""
    candidates = await _ddx_candidates()
    empty = {"items": [], "sampled": 0, "failed": 0, "sources": {}, "min_days": min_days, "trade_date": None}
    if not candidates:
        return empty, 0.0

    result = await asyncio.to_thread(build_ddx_streak, candidates, min_days, _DDX_WORKERS, 15.0)
    rows = result["items"][:limit]
    payload = {
        "items": [DdxStreakItem(**row).model_dump() for row in rows],
        "sampled": result["sampled"],
        "failed": result["failed"],
        "sources": result.get("sources") or {},
        # C-03: 源在冷却窗口内被跳过的次数 —— 与 failed(真失败)分开,
        # 前端/运维据此区分"源冷却"与"今天确实没有连增"。
        "skipped": result.get("skipped") or {},
        "min_days": min_days,
        "trade_date": rows[0]["end_date"] if rows else None,
    }
    return payload, _ddx_quality(payload)


def _schedule_ddx_refresh(cache_key: str, limit: int, min_days: int) -> None:
    """SWR：旧快照仍可读时后台补一轮，避免用户等到取数完成。"""
    if cache_key in _ddx_refreshing:
        return
    _ddx_refreshing.add(cache_key)

    async def _run() -> None:
        try:
            payload, quality = await _build_ddx_payload(limit, min_days)
            cache.set(cache_key, payload, ttl=_DDX_TTL if quality > 0 else 60)
        except Exception as e:
            logger.warning(f"SWR 后台刷新失败 ddx_streak: {type(e).__name__}: {e}")
        finally:
            _ddx_refreshing.discard(cache_key)

    try:
        asyncio.create_task(_run())
    except RuntimeError as e:
        _ddx_refreshing.discard(cache_key)
        logger.warning(f"SWR 无法投递后台任务 ddx_streak: {e}")


# A-05(2026-11-17):该端点每轮要给候选池逐只拉资金流(1~3s, 最坏 15s 预算),
# 无限制刷会持续打东财并占住线程。6 次/分钟/桶 + 300s 缓存 + 单飞足够。
@router.get("/ddx_streak")
@limiter.limit("6/minute")
async def ddx_streak(
    request: Request,
    limit: int = Query(12, ge=1, le=30, description="返回条数"),
    min_days: int = Query(2, ge=1, le=10, description="最少连增交易日数"),
):
    """资金连增：候选池内连续主力净流入的个股。

    口径为"从最近交易日起主力净流入额连续为正的交易日数"，不是通达信
    DDX 大单净量；前端按"资金连增"展示。失败股票计入 failed，不用 0 顶替。
    limit 会先归一到 {5,10,12} 三档再进缓存键(A-04)。
    """
    global _ddx_failed_at
    limit = _normalize_ddx_limit(limit)
    cache_key = f"market:ddx_streak:{limit}:{min_days}"
    cached, is_stale = cache.get_with_stale(cache_key, max_stale=3600)
    if cached is not None:
        if is_stale:
            _schedule_ddx_refresh(cache_key, limit, min_days)
        return {
            "data": cached,
            "_meta": _build_meta(
                _ddx_source(cached.get("sources") or {}), cached=True, stale=is_stale,
                quality_score=_ddx_quality(cached),
                extra={"sources": cached.get("sources") or {}},
            ),
        }

    empty = {"items": [], "sampled": 0, "failed": 0, "sources": {}, "min_days": min_days, "trade_date": None}
    if _ddx_failed_at and time.monotonic() - _ddx_failed_at < _DDX_FAIL_COOLDOWN:
        # 冷却期不是"候选池为空"：显式标记，前端据此区分限流与筛选无结果
        return {
            "data": dict(empty, cooldown=True),
            "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0, extra={"sources": {}}),
        }

    try:
        payload, quality = await _build_ddx_payload(limit, min_days)
        sampled, failed = payload["sampled"], payload["failed"]
        all_failed = sampled == 0 or failed >= sampled
        _ddx_failed_at = time.monotonic() if all_failed else 0.0
        # 全失败也短缓存，配合冷却把重试间隔压到分钟级
        cache.set(cache_key, payload, ttl=60 if all_failed else _DDX_TTL)
        return {
            "data": payload,
            "_meta": _build_meta(
                _ddx_source(payload.get("sources") or {}), cached=False, quality_score=quality,
                extra={"sources": payload.get("sources") or {}},
            ),
        }
    except Exception as e:
        _ddx_failed_at = time.monotonic()
        logger.warning(f"ddx_streak failed: {e}")
        return {
            "data": empty,
            "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0, extra={"sources": {}}),
        }


@router.get("/stock_flow_streak")
async def stock_flow_streak(
    code: str = Query(..., min_length=6, max_length=6, pattern=r"^\d{6}$", description="6 位股票代码"),
):
    """单只个股资金流连增（个股详情用）。

    与 /ddx_streak 的口径一致；历史源不可用时退到新浪当日快照，并在
    ``history_available`` 中明确标出"只有今日、没有连增"。
    """
    cache_key = f"market:stock_flow_streak:v2:{code}"
    cached = cache.get(cache_key)
    if cached is not None:
        quality = 100.0 if cached.get("history_available") else (60.0 if cached.get("source") != "unavailable" else 0.0)
        return {
            "data": cached,
            "_meta": _build_meta(
                "mixed", cached=True, quality_score=quality,
                extra={"source": cached.get("source"), "history_points": len(cached.get("history") or [])},
            ),
        }

    try:
        stats = await asyncio.to_thread(fetch_flow_streak, code, True)
    except Exception as e:
        logger.warning(f"stock_flow_streak {code} failed: {e}")
        stats = None

    if not stats:
        payload = StockFlowStreak(code=code).model_dump()
        cache.set(cache_key, payload, ttl=60)
        return {
            "data": payload,
            "_meta": _build_meta(
                "mixed", cached=False, quality_score=0.0,
                extra={"source": "unavailable", "history_points": 0, "reason": "历史资金流与当日快照均未取到"},
            ),
        }

    payload = StockFlowStreak(code=code, **stats).model_dump()
    quality = 100.0 if payload["history_available"] else 60.0
    extra: dict = {"source": payload.get("source"), "history_points": len(payload.get("history") or [])}
    if not payload.get("history"):
        extra["reason"] = (
            "仅取得当日快照，历史多日序列未返回"
            if payload["history_available"]
            else "历史资金流不可用，仅有当日快照或均未取到"
        )
    cache.set(cache_key, payload, ttl=300)
    return {
        "data": payload,
        "_meta": _build_meta(
            "mixed", cached=False, quality_score=quality,
            extra=extra,
        ),
    }


@router.get("/sector_flow")
async def sector_flow():
    cache_key = "market:sector_flow"
    source_key = f"{cache_key}:source"
    cached = cache.get(cache_key)
    if cached is not None:
        q, extra = _flow_fields_quality(cached, ("main_net_inflow", "large_order_ratio"))
        source = cache.get(source_key) or "eastmoney"
        return {"data": cached, "_meta": _build_meta(source, cached=True, quality_score=q, extra=extra)}
    # P1 修复(2026-07-31):整个函数体包裹,确保模型构造/cache.set 异常也返回空数据而非 500
    try:
        data = await asyncio.to_thread(ds2.get_sector_ranking)
        result: list[SectorFlowItem] = []
        for item in data:
            # C-02 收尾(2026-11-17):缺失 → None, 完整度由 _flow_field_quality 如实计入。
            result.append(SectorFlowItem(
                sector=_safe_str(item.get("name")),
                code=_safe_str(item.get("code")),
                change_pct=opt_float(item.get("change_pct")),
                main_net_inflow=opt_float(item.get("main_net_inflow")),
                large_order_ratio=opt_float(item.get("main_inflow_pct")),
            ))
        cache.set(cache_key, result)
        source = _meta_source("sector_ranking")
        cache.set(source_key, source, ttl=660)
        q, extra = _flow_fields_quality(result, ("main_net_inflow", "large_order_ratio"))
        return {"data": result, "_meta": _build_meta(source, cached=False, quality_score=q, extra=extra)}
    except Exception as e:
        logger.warning(f"sector_flow failed: {e}")
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


@router.get("/sector_stocks")
async def sector_stocks(
    code: str = Query("", max_length=40, description="板块代码(BKxxxx / hangye_*)"),
    name: str = Query("", max_length=40, description="板块名称(代码缺失时反查)"),
    limit: int = Query(100, ge=1, le=100, description="最多返回条数"),
):
    """板块成分股。拿不到成分股时返回空列表 + quality_score=0, 不伪造。"""
    if not code.strip() and not name.strip():
        raise HTTPException(400, "需要提供板块代码或名称")
    try:
        payload = await asyncio.to_thread(ds2.get_sector_stocks, code, name, limit)
        items = [
            SectorStockItem(
                code=_safe_str(it.get("code")),
                name=_safe_str(it.get("name")),
                price=opt_float(it.get("price")),
                change_pct=opt_float(it.get("change_pct")),
                amount=opt_float(it.get("amount")),
            )
            for it in payload.get("items") or []
        ]
        extra: dict = {"sector_code": payload.get("code") or code}
        quality = 100.0 if items else 0.0
        if not items:
            extra["unavailable_fields"] = ["constituents"]
        return {
            "data": items,
            "_meta": _build_meta(
                payload.get("source") or "none", quality_score=quality, extra=extra
            ),
        }
    except Exception as e:
        logger.warning(f"sector_stocks failed: {e}")
        return {
            "data": [],
            "_meta": _build_meta(
                "none", quality_score=0.0,
                extra={"unavailable_fields": ["constituents"]},
            ),
        }


class ResearchReportItem(BaseModel):
    title: str
    rating: str
    eps_predict: float
    org_name: str
    publish_date: str


class DragonTigerItem(BaseModel):
    code: str
    name: str
    price: float
    change_pct: float
    reason: str
    buy_amount: float
    sell_amount: float
    net_amount: float
    trade_date: str


class MarginTradingItem(BaseModel):
    code: str
    trade_date: str
    margin_buy: float
    margin_balance: float
    # 2026-11-17 单位校准:东财个股两融报表(RPTA_WEB_RZRQ_GGMX)只有融券卖出
    # **量(股)** RQMCL, 没有融券卖出**额**。旧实现把股数当金额返回, 前端还标着
    # 金额列, 差了一个股价倍数。现约定:
    #   short_sell        —— 金额(元), 上游不可得 → 恒 None, 前端显示「—」;
    #   short_sell_volume —— 数量(股), 缺失时 None, 不得用 0 冒充。
    short_sell: float | None = None
    short_sell_volume: float | None = None
    short_balance: float
    total_balance: float


class BlockTradeItem(BaseModel):
    code: str
    name: str
    trade_date: str
    price: float
    volume: float
    amount: float
    # 2026-11-17: 上游 PREMIUM_RATIO 是小数的溢价率(基准=当日收盘价),
    # data_source_v2 已统一换算成百分数; 字段缺失时 None(不填 0)。
    premium_pct: float | None = None
    buyer: str
    seller: str


class ShareholderItem(BaseModel):
    code: str
    end_date: str
    holder_num: int
    change_pct: float


class NewsItem(BaseModel):
    title: str
    content: str
    url: str
    source: str
    publish_time: str


class HotStockSignalItem(BaseModel):
    code: str
    name: str
    price: float
    change_pct: float
    volume: float
    reason: str
    limit_up_time: str
    open_times: int


class SectorRankingItem(BaseModel):
    code: str
    name: str
    change_pct: float
    price: float
    main_net_inflow: float
    main_inflow_pct: float
    super_large_net: float
    super_large_pct: float
    large_net: float
    large_pct: float
    medium_net: float
    medium_pct: float
    small_net: float
    small_pct: float


@router.get("/research_reports")
async def research_reports(
    code: str = Query("", description="股票代码（可选，为空时返回最新研报）"),
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(10, ge=1, le=50, description="每页条数"),
):
    cache_key = f"market:research_reports:{code}:{page}:{page_size}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("eastmoney", cached=True)}
    try:
        data = await asyncio.to_thread(ds2.get_research_reports, code, page=page, page_size=page_size)
        result = [ResearchReportItem(**item) for item in data]
        if not result:
            return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}
        cache.set(cache_key, result, ttl=300)
        return {"data": result, "_meta": _build_meta("eastmoney", cached=False)}
    except Exception as e:
        logger.warning(f"research_reports failed: {e}")
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


@router.get("/dragon_tiger")
async def dragon_tiger():
    cache_key = "market:dragon_tiger"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("eastmoney", cached=True)}
    try:
        data = await asyncio.to_thread(ds2.get_dragon_tiger)
        result = [DragonTigerItem(**item) for item in data]
        if not result:
            return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}
        cache.set(cache_key, result, ttl=300)
        return {"data": result, "_meta": _build_meta("eastmoney", cached=False)}
    except Exception as e:
        logger.warning(f"dragon_tiger failed: {e}")
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


@router.get("/margin")
async def margin(code: str = Depends(_code_or_422)):
    if not code:
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}
    cache_key = f"market:margin:{code}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("eastmoney", cached=True)}
    try:
        data = await asyncio.to_thread(ds2.get_margin_trading, code)
        if not data:
            return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}
        result = MarginTradingItem(**data)
        cache.set(cache_key, result.model_dump(), ttl=300)
        return {"data": result.model_dump(), "_meta": _build_meta("eastmoney", cached=False)}
    except Exception as e:
        logger.warning(f"margin failed: {e}")
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


@router.get("/block_trades")
async def block_trades(code: str = Depends(_code_or_422)):
    if not code:
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}
    cache_key = f"market:block_trades:{code}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("eastmoney", cached=True)}
    try:
        data = await asyncio.to_thread(ds2.get_block_trades, code)
        result = [BlockTradeItem(**item) for item in data]
        if not result:
            return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}
        cache.set(cache_key, result, ttl=300)
        return {"data": result, "_meta": _build_meta("eastmoney", cached=False)}
    except Exception as e:
        logger.warning(f"block_trades failed: {e}")
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


@router.get("/shareholder")
async def shareholder(code: str = Depends(_code_or_422)):
    if not code:
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}
    cache_key = f"market:shareholder:{code}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("eastmoney", cached=True)}
    try:
        data = await asyncio.to_thread(ds2.get_shareholder_count, code)
        if not data:
            return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}
        result = ShareholderItem(**data)
        cache.set(cache_key, result.model_dump(), ttl=300)
        return {"data": result.model_dump(), "_meta": _build_meta("eastmoney", cached=False)}
    except Exception as e:
        logger.warning(f"shareholder failed: {e}")
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


@router.get("/institution_holdings")
async def institution_holdings(code: str = Depends(_code_or_422)):
    """十大流通股东：国家队 / 机构 / 外资 / 产业资本拆分。"""
    cache_key = f"market:institution_holdings:{code}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("eastmoney", cached=True)}
    try:
        raw = await asyncio.to_thread(ds2.get_top10_free_holders, code)
        from src.analysis.institution_holdings import analyze_holders
        data = analyze_holders(raw)
        quality = 80.0 if data.get("available") else 0.0
        # S9-10: 失败/空结果(available=False)不得固化 30 分钟——瞬时上游故障
        # 会被缓存放大; 成功季报数据才值得长 TTL, 失败只缓存 60s 供防穿透。
        cache.set(cache_key, data, ttl=1800 if data.get("available") else 60)
        return {"data": data, "_meta": _build_meta("eastmoney", cached=False, quality_score=quality)}
    except Exception as e:
        logger.warning(f"institution_holdings failed: {e}")
        from src.analysis.institution_holdings import analyze_holders
        return {"data": analyze_holders({}), "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


@router.get("/news")
async def news(
    code: str = Query("", description="股票代码（可选，为空时返回全局新闻）"),
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(10, ge=1, le=50, description="每页条数"),
):
    cache_key = f"market:news:{code}:{page}:{page_size}"
    source_key = f"{cache_key}:source"
    cached = cache.get(cache_key)
    if cached is not None:
        return {
            "data": cached,
            "_meta": _build_meta(
                cache.get(source_key) or "eastmoney", cached=True,
                quality_score=_rows_quality(cached, base=100.0),
            ),
        }
    try:
        if not code:
            data = await asyncio.to_thread(ds2.get_global_news)
            result = [NewsItem(**item) for item in data]
            source = _meta_source("global_news")
        else:
            data = await asyncio.to_thread(ds2.get_stock_news, code, page=page, page_size=page_size)
            result = [NewsItem(**item) for item in data]
            source = _meta_source("news")
        cache.set(cache_key, result, ttl=120)
        cache.set(source_key, source, ttl=660)
        return {
            "data": result,
            "_meta": _build_meta(source, cached=False, quality_score=_rows_quality(result)),
        }
    except Exception as e:
        logger.warning(f"news failed: {e}")
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


@router.get("/global_news")
async def global_news():
    cache_key = "market:global_news"
    source_key = f"{cache_key}:source"
    cached = cache.get(cache_key)
    if cached is not None:
        return {
            "data": cached,
            "_meta": _build_meta(
                cache.get(source_key) or "eastmoney", cached=True,
                quality_score=_rows_quality(cached, base=100.0),
            ),
        }
    try:
        data = await asyncio.to_thread(ds2.get_global_news)
        result = [NewsItem(**item) for item in data]
        cache.set(cache_key, result, ttl=120)
        source = _meta_source("global_news")
        cache.set(source_key, source, ttl=660)
        return {
            "data": result,
            "_meta": _build_meta(source, cached=False, quality_score=_rows_quality(result)),
        }
    except Exception as e:
        logger.warning(f"global_news failed: {e}")
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


@router.get("/hot_stocks_signal")
async def hot_stocks_signal():
    cache_key = "market:hot_stocks_signal"
    cached = cache.get(cache_key)
    if cached is not None:
        return {
            "data": cached,
            "_meta": _build_meta("ths", cached=True, quality_score=_rows_quality(cached, base=100.0)),
        }
    try:
        data_source = "ths"
        data = await asyncio.to_thread(ds2.get_hot_stocks_ths)
        if data:
            result = [HotStockSignalItem(**item) for item in data]
        else:
            data = await asyncio.to_thread(ds2.get_hot_stocks_signal_fallback)
            data_source = "eastmoney"
            result = [HotStockSignalItem(**item) for item in data]
        cache.set(cache_key, result)
        return {
            "data": result,
            "_meta": _build_meta(data_source, cached=False, quality_score=_rows_quality(result)),
        }
    except Exception as e:
        logger.warning(f"hot_stocks_signal failed: {e}")
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


_SECTOR_RANKING_SOURCE_KEY = "market:sector_ranking:source"
# 新浪板块资金只给主力净流入/占比，没有超大/大/中/小单拆分
_SINA_MISSING_FLOW_FIELDS = (
    "super_large_net", "large_net", "medium_net", "small_net",
    "super_large_pct", "large_pct", "medium_pct", "small_pct",
)


def _sector_flow_extra(source: str, q: float | None, extra: dict) -> tuple[float | None, dict]:
    """板块资金 _meta 附加信息：来源为新浪时点明缺失的拆分子字段。"""
    if source == "sina":
        merged = dict(extra)
        unavailable = list(merged.get("unavailable_fields") or [])
        unavailable.extend(f for f in _SINA_MISSING_FLOW_FIELDS if f not in unavailable)
        merged["unavailable_fields"] = unavailable
        merged["source_note"] = "东财不可用，已切换新浪板块资金（仅主力净流入/占比）"
        extra = merged
    return q, extra


async def _fetch_sector_ranking() -> list:
    data = await asyncio.to_thread(ds2.get_sector_ranking)
    cache.set(_SECTOR_RANKING_SOURCE_KEY, _meta_source("sector_ranking"), ttl=660)
    return [SectorRankingItem(**item) for item in data]


@router.get("/sector_ranking")
async def sector_ranking():
    cache_key = "market:sector_ranking"
    cached, is_stale = cache.get_with_stale(cache_key, max_stale=600)
    if cached is not None:
        source = cache.get(_SECTOR_RANKING_SOURCE_KEY) or "eastmoney"
        q, extra = _flow_field_quality(cached, "main_net_inflow")
        q, extra = _sector_flow_extra(source, q, extra)
        if is_stale:
            _schedule_refresh(cache_key, _fetch_sector_ranking, "sector_ranking")
        return {"data": cached, "_meta": _build_meta(source, cached=True, quality_score=q, stale=is_stale, extra=extra)}
    try:
        result = await _fetch_sector_ranking()
        cache.set(cache_key, result)
        source = cache.get(_SECTOR_RANKING_SOURCE_KEY) or "eastmoney"
        q, extra = _flow_field_quality(result, "main_net_inflow")
        q, extra = _sector_flow_extra(source, q, extra)
        return {"data": result, "_meta": _build_meta(source, cached=False, quality_score=q, extra=extra)}
    except Exception as e:
        logger.warning(f"sector_ranking failed: {e}")
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


class HeatmapItem(BaseModel):
    """板块热力图条目(C-02 收尾 2026-11-17)。change_pct 可为 None: 缺失时
    color 显式降级为中性灰(与"持平"同色), change_pct 字段仍如实为 null,
    不冒充"0.00% 持平"。"""
    name: str
    change_pct: float | None = None
    color: str


class SearchResultItem(BaseModel):
    code: str
    name: str
    # 阶段二 R-03/R-08:行情缺失返回 null, 由前端显示“—”而非 0.00
    price: float | None = None
    change_pct: float | None = None


class MarketStatusResponse(BaseModel):
    is_open: bool
    session: str
    next_open_time: str
    current_time: str


class StockDetailResponse(BaseModel):
    code: str
    name: str
    quote: dict
    financial: dict
    capital_flow: dict
    kline_summary: dict


@router.get("/stock_anomaly")
async def stock_anomaly(window: int = Query(5, ge=1, le=30)):
    """个股异动监测（砸盘 / 拉高）。

    判定口径（可解释、可复现，勿改语义）：
    - 窗口 = 最近 `window` 分钟（默认 5），由本服务用**分钟序列自算**涨跌幅，
      不使用上游「涨速」字段直接判定（实测东财 f22 是 1 分钟窗口，见
      data_source_v2 模块注释），因此上游改口径不会静默改变判定结果。
    - 拉高 surge: 窗口涨幅 >= +3%；砸盘 dump: <= -3%。
    - 每条 item 的 basis 里带窗口起止分钟与具体涨幅，可逐条复核。

    降级口径（必须让用户看见，不能假装正常）：
    - screen_source='sina_changepercent' 表示涨速榜不可用、退化为「当日涨跌幅榜」
      选候选，覆盖度更差 → _meta.degraded=true + degraded_reason。
    - 分钟数据取不到的个股计入 unavailable，**不填 0、不猜**。
    - 空数组 ≠ 出错：items 为空且 scanned>unavailable 说明「查过、确实没有异动」；
      若 unavailable>=scanned（全部分钟序列取不到）则属于「无法判定」，
      `_meta` 会给出 quality=0 + degraded_reason，前端不得显示成「无异动」。
    """
    cache_key = f"market:stock_anomaly:{window}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached["items"],
                "_meta": _anomaly_meta(cached, cached_hit=True)}
    try:
        payload = await asyncio.to_thread(ds2.get_stock_anomalies, window)
    except Exception as e:
        # 编排层异常也要给出结构化降级，而不是 500（上游抖动是常态）
        logger.warning(f"stock_anomaly failed: {e}")
        return {"data": [], "_meta": _build_meta(
            "eastmoney", cached=False, quality_score=0.0,
            extra={"window_minutes": window, "degraded_reason": f"编排失败: {type(e).__name__}"})}
    # 缓存陈旧上限 = 路由 TTL 60s（ds2 内层 30s 仅在路由 miss 时命中，不叠加），
    # 客户端再 60s 轮询。对「近 window 分钟异动」是可接受的限速权衡，非实时推送。
    cache.set(cache_key, payload, 60)
    return {"data": payload["items"], "_meta": _anomaly_meta(payload, cached_hit=False)}


def _anomaly_meta(payload: dict, cached_hit: bool) -> dict:
    """异动端点的 _meta：把「口径 / 时间 / 覆盖度」显式化，便于前端与排查。"""
    items = payload.get("items") or []
    scanned = int(payload.get("scanned") or 0)
    unavailable = int(payload.get("unavailable") or 0)
    screen_source = str(payload.get("screen_source") or "")
    as_of = str(payload.get("as_of") or "")
    today = (datetime.now(timezone(timedelta(hours=8)))).strftime("%Y-%m-%d")
    # 语义边界：market_closed 实为「数据非今日」（as_of 日期≠今天），区分「上一
    # 交易日数据」与「今日数据」；不判断「今日 15:00 收盘后」——只要 as_of 是今天
    # 就为 False。命名沿用历史，勿据此推断当前是否休市（文案矛盾已由 eec6a6b 修）。
    market_closed = bool(as_of) and not as_of.startswith(today)
    if scanned == 0:
        quality = 0.0
        reason = "候选池为空（上游榜单不可用）"
    elif not items and unavailable >= scanned:
        # 候选池有票但分钟序列全取不到：这是「无法判定」，不是「没有异动」。
        # 若不单独降级，items=[] + scanned>0 会被前端渲染成「确实没有异动」。
        quality = 0.0
        reason = "分钟序列全部不可用（上游行情接口异常），本次无法判定异动"
    elif screen_source != "eastmoney_speed":
        quality = 60.0
        reason = "涨速榜不可用，候选池退化为「当日涨跌幅榜」，短时异动可能漏检"
    else:
        quality = 90.0 if items else 85.0
        reason = ""
    extra = {
        "window_minutes": payload.get("window_minutes"),
        "screen_source": screen_source,
        "minute_source": payload.get("kline_source"),
        "scanned": scanned,
        "unavailable": unavailable,
        "as_of": as_of,
        "market_closed": market_closed,
        "threshold_pct": {"surge": ds2.ANOMALY_SURGE_PCT, "dump": ds2.ANOMALY_DUMP_PCT},
    }
    if reason:
        extra["degraded_reason"] = reason
    return _build_meta(screen_source or "eastmoney", cached=cached_hit,
                       quality_score=quality, extra=extra)


@router.get("/heatmap")
async def market_heatmap():
    cache_key = "market:heatmap"
    source_key = f"{cache_key}:source"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta(cache.get(source_key) or "eastmoney", cached=True)}
    try:
        data = await asyncio.to_thread(ds2.get_sector_ranking)
        result: list[HeatmapItem] = []
        for item in data:
            # C-02 收尾(2026-11-17):缺失涨跌幅不给红/绿色阶(两者都暗示有真值),
            # 显式降级为中性灰; change_pct 字段仍如实为 null, 不冒充"0.00% 持平"。
            change_pct = opt_float(item.get("change_pct"))
            if change_pct is None:
                color = "rgb(128,128,128)"
            elif change_pct > 0:
                intensity = min(int(change_pct * 25.5), 255)
                color = f"rgb({intensity},0,0)"
            elif change_pct < 0:
                intensity = min(int(abs(change_pct) * 25.5), 255)
                color = f"rgb(0,{intensity},0)"
            else:
                color = "rgb(128,128,128)"
            result.append(HeatmapItem(
                name=_safe_str(item.get("name")),
                change_pct=change_pct,
                color=color,
            ))
        cache.set(cache_key, result)
        source = _meta_source("sector_ranking")
        cache.set(source_key, source, ttl=660)
        return {"data": result, "_meta": _build_meta(source, cached=False)}
    except Exception:
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


@router.get("/search")
async def stock_search(q: str = Query(..., min_length=1, max_length=50, description="搜索关键词（股票代码或名称）")):
    cache_key = f"market:search:{q}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("eastmoney", cached=True)}
    try:
        data = await asyncio.to_thread(ds2.search_stock, q)
        result: list[SearchResultItem] = []
        for item in data:
            raw_price = item.get("price")
            raw_change = item.get("change_pct")
            result.append(SearchResultItem(
                code=_safe_str(item.get("code")),
                name=_safe_str(item.get("name")),
                price=_safe_float(raw_price) if raw_price not in (None, "") else None,
                change_pct=_safe_float(raw_change) if raw_change not in (None, "") else None,
            ))
        # 只缓存非空结果：空结果可能是上游临时抖动，缓存 10 分钟会让
        # "恢复后仍显示没有结果"，与数据真实性要求冲突。
        if result:
            cache.set(cache_key, result, ttl=600)
        return {"data": result, "_meta": _build_meta("eastmoney", cached=False)}
    except ds2.DataSourceUnavailable as e:
        # 阶段四 U1/W1：数据源全部不可达时不能伪装成"未找到匹配的股票"，
        # 必须让前端能区分"故障"与"确实没有结果"。
        logger.warning(f"stock_search unavailable: {e}")
        raise HTTPException(
            status_code=503,
            detail={"code": "SEARCH_SOURCE_UNAVAILABLE", "message": "行情数据源暂不可用，请稍后重试"},
        )
    except Exception:
        return {"data": [], "_meta": _build_meta("eastmoney", cached=False, quality_score=0.0)}


@router.get("/status")
async def market_status():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime.now(tz)
    current_time = now.strftime("%Y-%m-%d %H:%M:%S")
    weekday = now.weekday()
    time_val = now.hour * 100 + now.minute

    is_open = False
    session = "closed"

    if weekday < 5:
        if 930 <= time_val <= 1130:
            is_open = True
            session = "morning"
        elif 1300 <= time_val <= 1500:
            is_open = True
            session = "afternoon"
        elif 1130 < time_val < 1300:
            session = "lunch_break"
        else:
            session = "closed"
    else:
        session = "weekend"

    next_open_time = ""
    if is_open:
        next_open_time = ""
    elif session == "lunch_break":
        next_open_time = now.replace(hour=13, minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
    elif session == "closed" and weekday < 5:
        if time_val < 930:
            next_open_time = now.replace(hour=9, minute=30, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
        else:
            from datetime import timedelta as _td
            days_ahead = 1
            next_day = now + _td(days=days_ahead)
            while next_day.weekday() >= 5:
                next_day += _td(days=1)
            next_open_time = next_day.replace(hour=9, minute=30, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
    else:
        from datetime import timedelta as _td
        days_ahead = (7 - weekday) % 7
        if days_ahead == 0:
            days_ahead = 7
        next_day = now + _td(days=days_ahead)
        next_open_time = next_day.replace(hour=9, minute=30, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")

    result = MarketStatusResponse(
        is_open=is_open,
        session=session,
        next_open_time=next_open_time,
        current_time=current_time,
    )
    return {"data": result.model_dump(), "_meta": _build_meta("local", cached=False, quality_score=100.0)}


# 个股详情的数据维度。
# 前三个是**同步契约**（本次响应必须尽力拿到），kline_summary 是**异步补充**：
# 详情主接口只等它 1 秒，超时后由 /api/market/stock_kline_summary 补齐。
# 因此完整度只按前三个算，否则每个详情页都会显示"完整度 75%"，而用户实际
# 只差一块正在后台加载的区间统计——那是误导，不是透明。
_DETAIL_CORE_KEYS = ("quote", "financial", "capital_flow")
_DETAIL_LAZY_KEYS = ("kline_summary",)


def _detail_completeness(payload_data: dict) -> tuple[dict, float]:
    """返回 (各维度是否有数据, 核心维度完整度百分比)。

    P1 修复(2026-11-07)：原响应只有一个 quality_score，
    且空数据时仍可能显示 100，用户无法判断"页面上一堆 —"是为什么。
    """
    sections = {
        key: bool(payload_data.get(key))
        for key in _DETAIL_CORE_KEYS + _DETAIL_LAZY_KEYS
    }
    present = sum(1 for key in _DETAIL_CORE_KEYS if sections[key])
    return sections, round(present / len(_DETAIL_CORE_KEYS) * 100, 1)


@router.get("/stock_detail")
async def stock_detail(code: str = Depends(_code_strict)):
    # 缓存键加 v2：旧键里存的是裸 data（无质量分），新键存"数据 + 评分依据"，
    # 换版本可避免读到旧结构后把质量分算成 0。
    cache_key = f"market:stock_detail:v2:{code}"
    cached = cache.get(cache_key)
    if cached is not None and isinstance(cached, dict) and "data" in cached:
        # P1 修复(2026-11-07)：原实现命中缓存时用 _build_meta(cached=True) 重建 meta，
        # quality_score 缺省 100 → "第一次 30 分、刷新一下变 100 分"。
        # 现在只缓存**事实**（数据 + 评分依据），meta 每次按同一口径重建，
        # 时间戳与 cached 标记都保持真实。
        return {
            "data": cached["data"],
            "_meta": _build_meta(
                "mixed",
                cached=True,
                quality_score=cached.get("quality_score", 0.0),
                extra={
                    "sections": cached.get("sections") or {},
                    "completeness": cached.get("completeness", 0.0),
                },
            ),
        }
    try:
        data = await asyncio.to_thread(ds2.get_stock_detail, code)
        result = StockDetailResponse(
            code=_safe_str(data.get("code")),
            name=_safe_str(data.get("name")),
            quote=data.get("quote", {}),
            financial=data.get("financial", {}),
            capital_flow=data.get("capital_flow", {}),
            kline_summary=data.get("kline_summary", {}),
        )
        payload_data = result.model_dump()
        # 质量分口径（2026-11-07 U6 重定义）：
        #   quality = min(行情字段合理性, 核心维度完整度)
        # 不再复用 validate_analysis_data：它按"四维全有"打分，而详情接口的
        # K 线是异步补拉项，硬算进去会让每个详情页都固定扣 10 分（90 分），
        # 与页面实际内容不符。现在分数只反映"这次给你的数据有多全、多可信"。
        validator = get_data_validator()
        quote = data.get("quote") or {}
        quote_score = validator.validate_quote(quote).quality_score if quote else 0.0
        sections, completeness = _detail_completeness(payload_data)
        quality = min(quote_score, completeness)
        cache.set(
            cache_key,
            {
                "data": payload_data,
                "quality_score": quality,
                "sections": sections,
                "completeness": completeness,
            },
            ttl=120,
        )
        return {
            "data": payload_data,
            "_meta": _build_meta(
                "mixed",
                cached=False,
                quality_score=quality,
                extra={"sections": sections, "completeness": completeness},
            ),
        }
    except Exception:
        empty = StockDetailResponse(code=code, name="", quote={}, financial={}, capital_flow={}, kline_summary={}).model_dump()
        sections, completeness = _detail_completeness(empty)
        return {
            "data": empty,
            "_meta": _build_meta(
                "mixed",
                cached=False,
                quality_score=0.0,
                extra={
                    "sections": sections,
                    "completeness": completeness,
                    "unavailable_reason": "未获取到该标的详情数据",
                },
            ),
        }


@router.get("/stock_kline_summary")
async def stock_kline_summary(code: str = Depends(_code_strict)):
    """个股区间摘要（最新收盘 / 30日高低 / 均量），供详情面板异步补拉。

    背景（2026-11-07 U6）：个股详情主接口只等 K 线 1.2s，超时返回空区间；
    前端先渲染价格与估值，再调本接口把"近期区间"补齐，
    用户不必为了看一个现价而等 mootdx 逐个服务器重试（实测 4.7s）。

    空结果不写缓存：与搜索接口同一条原则——上游恢复后不能还回旧空值。
    """
    cache_key = f"market:stock_kline_summary:{code}"
    cached = cache.get(cache_key)
    if cached:
        # 只缓存数据本身，meta 每次重建：否则重启后从文件缓存读回的
        # 信封会带着"cached:false"和旧时间戳，前端看到的时间是假的。
        return {"data": cached, "_meta": _build_meta("mixed", cached=True, quality_score=100.0)}
    try:
        data = await asyncio.to_thread(ds2.get_kline_summary, code, 30)
    except Exception as e:
        logger.warning(f"stock_kline_summary failed: {e}")
        data = {}
    if data:
        cache.set(cache_key, data, ttl=300)
    extra = None if data else {"unavailable_reason": "未获取到该标的近期 K 线区间数据"}
    return {
        "data": data or {},
        "_meta": _build_meta("mixed", cached=False, quality_score=100.0 if data else 0.0, extra=extra),
    }


class MarketWideStatsResponse(BaseModel):
    # 上游不可达时为 None(前端渲染「—/数据缺失」), 不再用 0 冒充"确实为 0"
    margin_balance: float | None = None
    # 两融日报的归属交易日: 深交所晚一天发布, 沪深对齐后的日期可能不是"今天"
    margin_trade_date: str | None = None
    block_trades_count: int | None = None
    avg_shareholder_change_pct: float | None = None


class NorthboundFlowItem(BaseModel):
    date: str = ""
    total_net_inflow: float | None = None
    # A-01(2026-11-17):拆不出来时必须是 None(前端渲染「—」),不能用 0.0 冒充
    # "沪股通净流入 0 元"。
    sh_net_inflow: float | None = None
    sz_net_inflow: float | None = None
    # False 表示只有合计、没有沪深拆分明细(上游净额字段已停更时的恢复路径)
    sh_sz_split_available: bool = False


@router.get("/northbound")
async def northbound():
    cache_key = "market:northbound"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("eastmoney", cached=True)}
    # P1 修复(2026-08-01):整个函数体包裹,防止数据源异常导致 500
    try:
        data = await asyncio.to_thread(ds2.get_northbound_flow_realtime)
        if not data:
            return {
                "data": NorthboundFlowItem(sh_sz_split_available=False).model_dump(),
                "_meta": _build_meta(
                    "eastmoney", cached=False, quality_score=0.0,
                    extra={"unavailable_reason": ds2.NORTHBOUND_NET_NOTE},
                ),
            }
        split_ok = data.get("sh_sz_split_available", True) is not False
        raw_total = data.get("total_net_inflow")
        result = NorthboundFlowItem(
            date=_safe_str(data.get("date", "")),
            total_net_inflow=_safe_float(raw_total) if raw_total is not None else None,
            # 只有合计、没有沪深拆分时必须给 None:0.0 会被读成"净流入恰为 0"
            sh_net_inflow=(
                _safe_float(data.get("sh_net_inflow", 0))
                if split_ok and data.get("sh_net_inflow") is not None else None
            ),
            sz_net_inflow=(
                _safe_float(data.get("sz_net_inflow", 0))
                if split_ok and data.get("sz_net_inflow") is not None else None
            ),
            sh_sz_split_available=bool(split_ok),
        )
        cache.set(cache_key, result.model_dump())
        return {"data": result.model_dump(), "_meta": _build_meta("eastmoney", cached=False)}
    except Exception as e:
        logger.warning(f"northbound failed: {e}")
        return {
            "data": NorthboundFlowItem(sh_sz_split_available=False).model_dump(),
            "_meta": _build_meta(
                "eastmoney", cached=False, quality_score=0.0,
                extra={"unavailable_reason": ds2.NORTHBOUND_NET_NOTE},
            ),
        }


def _sentiment_quality(data: dict | None, cached: bool) -> tuple[float, dict]:
    """市场情绪质量分（A-10，2026-11-30）。

    根因：`market_sentiment()` 无论数据如何都 `_build_meta("mixed", ...)` →
    缓存 100 / 新鲜 80。走指数代理（`basis=index_proxy`，涨跌家数全 None）时
    仍 `degraded=false`，用户把"指数推断的情绪"当成"全市场涨跌统计"；
    同类降级的 margin 却报 0 分 —— 同一种"数据没拿到"在不同端点口径不一致。

    口径：
    - counts 可用且 basis=="counts" → 100(cached)/95(fresh)
    - 指数代理 / 部分样本 / 家数不可用 → 55（<70 → degraded）
    - 其余（空 payload / 无结论）→ 0
    """
    data = data or {}
    basis = str(data.get("basis") or "unavailable")
    counts_basis = str(data.get("counts_basis") or "unavailable")
    counts_available = data.get("counts_available") is True
    extra = {
        "sentiment_basis": basis,
        "counts_basis": counts_basis,
        "counts_available": counts_available,
    }
    label = str(data.get("sentiment") or "--")
    if counts_available and basis == "counts":
        return (100.0 if cached else 95.0), extra
    if basis in {"index_proxy", "partial_sample"}:
        return 55.0, extra
    if not counts_available and label not in {"--", "", "None"}:
        # 家数不可用但至少拿到了情绪标签（例如只有指数结论）：降级，绝不能给 80/100
        return 55.0, extra
    return 0.0, extra


@router.get("/market_sentiment")
async def market_sentiment():
    cache_key = "market:market_sentiment"
    cached = cache.get(cache_key)
    if cached is not None:
        quality, extra = _sentiment_quality(cached, cached=True)
        return {
            "data": cached,
            "_meta": _build_meta("mixed", cached=True, quality_score=quality, extra=extra),
        }
    data = await asyncio.to_thread(ds2.get_market_sentiment)
    cache.set(cache_key, data)
    quality, extra = _sentiment_quality(data, cached=False)
    return {
        "data": data,
        "_meta": _build_meta("mixed", cached=False, quality_score=quality, extra=extra),
    }


@router.get("/market_wide_stats")
async def market_wide_stats():
    cache_key = "market:market_wide_stats"
    cached = cache.get(cache_key)
    if cached is not None:
        q = 80.0 if any(v is not None for v in cached.values()) else 0.0
        return {"data": cached, "_meta": _build_meta("mixed", cached=True, quality_score=q)}
    data = await asyncio.to_thread(ds2.get_market_wide_stats)
    result = MarketWideStatsResponse(
        margin_balance=opt_float(data.get("margin_balance")),
        margin_trade_date=_safe_str(data.get("margin_trade_date") or "") or None,
        block_trades_count=(int(v) if (v := opt_float(data.get("block_trades_count"))) is not None else None),
        avg_shareholder_change_pct=opt_float(data.get("avg_shareholder_change_pct")),
    )
    payload = result.model_dump()
    cache.set(cache_key, payload, ttl=300)
    q = 80.0 if any(v is not None for v in payload.values()) else 0.0
    return {"data": payload, "_meta": _build_meta("mixed", cached=False, quality_score=q)}


# ===== P1-3: 大盘研判增强 =====

def _thermometer_meta(payload: dict, cached: bool) -> dict:
    """A-08(2026-11-17):按可用维度数给质量分, 不再恒定 80。

    旧实现 `_build_meta("aggregator", cached=False)` 对"四维全缺、score 恰好 50"
    的 payload 也报 80 分 → `degraded=False`, 前端把"没数据"当"中性行情"。
    """
    quality, extra = _thermometer_quality(payload, cached)
    return _build_meta("aggregator", cached=cached, quality_score=quality, extra=extra)


def _thermometer_quality(payload: dict, cached: bool) -> tuple[float, dict]:
    dq = (payload or {}).get("data_quality") or {}
    try:
        dims = int(dq.get("available_dims") or 0)
    except (TypeError, ValueError):
        dims = 0
    total = int(dq.get("total_dims") or 4)
    if dims == 0:
        return 0.0, {
            "degraded_reason": f"四维数据全部缺失(0/{total}), 温度计不给结论",
            "available_dims": 0,
        }
    if dims <= 2:
        return 40.0, {
            "degraded_reason": f"仅 {dims}/{total} 维数据可用, 结论可靠性低",
            "available_dims": dims,
        }
    if dims < total:
        # 3/4 维可用: 保留默认分, 但仍要标出缺哪一维
        return (100.0 if cached else _DEFAULT_QUALITY), {
            "degraded_reason": f"{dims}/{total} 维数据可用",
            "available_dims": dims,
        }
    return (100.0 if cached else _DEFAULT_QUALITY), {"available_dims": dims}


@router.get("/thermometer")
async def market_thermometer():
    """大盘温度计(0-100) - 综合指数趋势/板块轮动/资金流向/市场情绪"""
    cache_key = "market:thermometer"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _thermometer_meta(cached, cached=True)}
    from src.analysis.market_assessment import get_market_thermometer
    data = await get_market_thermometer()
    cache.set(cache_key, data, ttl=60)
    return {"data": data, "_meta": _thermometer_meta(data, cached=False)}


@router.get("/capital-flow")
async def capital_flow_overview():
    """资金流向总览(北向资金 + 板块主力净流入Top5)"""
    cache_key = "market:capital_flow"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("aggregator", cached=True)}
    from src.analysis.market_assessment import get_capital_flow_overview
    data = await get_capital_flow_overview()
    cache.set(cache_key, data, ttl=60)
    return {"data": data, "_meta": _build_meta("aggregator", cached=False)}


@router.get("/assessment")
async def market_assessment():
    """大盘综合研判(温度计 + 资金流向 + 板块轮动信号)"""
    cache_key = "market:assessment"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"data": cached, "_meta": _build_meta("aggregator", cached=True)}
    from src.analysis.market_assessment import get_market_assessment
    data = await get_market_assessment()
    cache.set(cache_key, data, ttl=60)
    return {"data": data, "_meta": _build_meta("aggregator", cached=False)}


@router.get("/data-quality/{stock_code}")
async def check_data_quality(stock_code: str):
    """检查指定股票的数据质量

    P0 修复(2026-07-29):原代码 4 个数据源调用串行同步执行,阻塞事件循环
    - 改为 asyncio.gather + asyncio.to_thread 并行执行,总耗时从 4× 降为 1×
    - 异常隔离:任一数据源失败不影响其他维度
    """
    from src.core.data_source_v2 import get_realtime_quote_tencent, get_kline_mootdx, get_capital_flow_detail, get_financial_snapshot

    async def _safe_fetch(name: str, fn, *args, **kwargs):
        try:
            return name, await asyncio.to_thread(fn, *args, **kwargs)
        except Exception as e:
            logger.warning(f"fetch {name} for data_quality failed: {e}")
            return name, None

    # P0:并行抓取 4 个数据源(原串行 ~8s,并行后 ~2s)
    results = await asyncio.gather(
        _safe_fetch("quote", get_realtime_quote_tencent, [stock_code]),
        _safe_fetch("kline", get_kline_mootdx, stock_code, period="daily", count=30),
        _safe_fetch("capital_flow", get_capital_flow_detail, stock_code),
        _safe_fetch("financial", get_financial_snapshot, stock_code),
    )

    data: dict = {}
    for name, value in results:
        if value is None:
            continue
        if name == "quote" and value:
            data["quote"] = value[0]
        elif name == "kline" and value:
            data["kline_daily"] = value
        elif name == "capital_flow" and value:
            data["capital_flow"] = value
        elif name == "financial" and value:
            data["financial"] = value

    validator = get_data_validator()
    result = validator.validate_analysis_data(data)

    return {
        "stock_code": stock_code,
        "quality_score": result.quality_score,
        "is_valid": result.is_valid,
        "warnings": result.warnings,
        "criticals": result.criticals,
        "issues_count": len(result.issues),
        # INFO 级问题不会进 warnings/criticals, 但同样影响质量分;
        # 明细透出以便前端解释"扣分扣在哪", 不让 issues_count 凭空多出来。
        "issues": [
            {
                "level": getattr(issue.level, "value", str(issue.level)),
                "field": issue.field_name,
                "message": issue.message,
                "suggestion": issue.suggestion,
            }
            for issue in result.issues
        ],
        "data_dimensions": {
            "quote": bool(data.get("quote")),
            "kline": bool(data.get("kline_daily")),
            "capital_flow": bool(data.get("capital_flow")),
            "financial": bool(data.get("financial")),
        },
    }
