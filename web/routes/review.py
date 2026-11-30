"""短线复盘 / 出手三问路由

- GET  /api/review/board          复盘看板
- GET  /api/review/sentiment      近 N 日情绪周期
- GET  /api/review/first_board    首板分析
- POST /api/review/three_question 出手三问闸门(只读校验,不涉及资金)
"""
import asyncio
import re
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from loguru import logger
from pydantic import BaseModel, Field

from src.analysis.market_review import analyze_first_boards, build_review_board, get_sentiment_cycle
from src.analysis.trade_journal import append_entry, journal_report
from src.core.cache import DataCache
from src.strategies.three_question_gate import check_three_questions
from src.utils.auth import require_admin
from web.rate_limiter import limiter

router = APIRouter()
cache = DataCache(default_ttl=300)

_CODE_RE = re.compile(r"^\d{6}$")

# P0(2026-11-30)：复盘看板聚合的硬 deadline。
# 冷启动首个请求要并行拉 5 个涨停/炸板/跌停池(akshare 单次可达数十秒)，
# 此前 `await asyncio.to_thread(build_review_board)` 无 deadline，前端 30s 必然 abort，
# 用户看到"网络错误"而全部池的缓存首轮就白跑；第二轮(缓存已焐热)才 1.2s。
# 20s 是有依据的选择：前端预算 40s，20s 聚合 + 2s 兜底后仍留足网络/渲染余量；
# 且 20s 内通常已拿到 3~4 个池，剩余池由后台线程继续跑并写缓存。
_BOARD_DEADLINE_S = 20.0
# 外层 wait_for 的兜底余量（秒）。独立成常量便于单测压小后快速验证 503 分支；
# 默认 2s 同样是"线程退出 + 序列化"的余量。
_BOARD_WAIT_PADDING_S = 2.0
# 部分就绪的板只缓存很短：缓存久了会让 10s 自动刷新永远拿到同一份 partial
_BOARD_PARTIAL_TTL_S = 10


def _meta(cached: bool = False, quality: float | None = None, extra: dict | None = None) -> dict:
    meta = {
        "data_source": "akshare+tencent",
        "cached": cached,
        "quality_score": quality if quality is not None else (100.0 if cached else 80.0),
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    # 与 market.py 的 _build_meta 同一口径：<70 即 degraded，前端据此显示"数据降级"。
    meta["degraded"] = meta["quality_score"] < 70
    if extra:
        meta.update(extra)
    return meta


def _board_quality(data_quality: str | None) -> float:
    """按 data_quality 给质量分（禁止 cached=True 自动 100）。

    缓存命中路径同样走这里：一份 partial 的板被缓存后依然是 partial，
    给它 100 分会让前端把"聚合中"读成"完整盘面"。
    """
    if data_quality == "normal":
        return 90.0
    if data_quality == "partial":
        # < 70 → degraded=true，前端据此显示"数据降级"
        return 60.0
    return 0.0


def _board_meta(data: dict, cached: bool) -> dict:
    data_quality = (data or {}).get("data_quality")
    return _meta(
        cached=cached,
        quality=(
            _board_quality(data_quality)
            if data_quality is not None
            else (90.0 if (data or {}).get("available") else 0.0)
        ),
        extra={
            "data_quality": data_quality,
            "missing_sections": list((data or {}).get("missing_sections") or []),
            "warming": bool((data or {}).get("warming")),
            "partial": bool((data or {}).get("partial")),
        },
    )


@router.get("/board")
async def review_board(
    date: str | None = Query(None, pattern=r"^\d{8}$"),
    refresh: bool = Query(False, description="跳过缓存,强制刷新"),
):
    """短线复盘看板(盘面 + 涨停结构 + 情绪温度 + 次日判断)

    聚合有 20s 硬 deadline：到点返回已就绪部分（partial=true + missing_sections），
    一个池都没赶上时才 503（结构化 detail，前端可据此 10s 后重试）。
    """
    key = f"review:board:{date or 'today'}"
    if refresh:
        cache.delete(key)
    cached = cache.get(key)
    if cached is not None:
        return {"data": cached, "_meta": _board_meta(cached, cached=True)}
    try:
        data = await asyncio.wait_for(
            asyncio.to_thread(build_review_board, date, deadline_s=_BOARD_DEADLINE_S),
            timeout=_BOARD_DEADLINE_S + _BOARD_WAIT_PADDING_S,
        )
    except asyncio.TimeoutError:
        # 兜底（正常情况下 build_review_board 自己会按时返回）：后台线程仍在跑，
        # 它写缓存后下一次请求即可命中，因此这里给 retryable + retry_after_s。
        logger.warning(f"review board 聚合超过 {_BOARD_DEADLINE_S}s 兜底时限")
        raise HTTPException(
            status_code=503,
            detail={
                "code": "REVIEW_BOARD_TIMEOUT",
                "message": f"复盘聚合超时({int(_BOARD_DEADLINE_S)}s),数据仍在后台加载,请稍后刷新",
                "retryable": True,
                "retry_after_s": 10,
            },
        ) from None
    if not data.get("available") and data.get("partial"):
        # 超时且一个池都没赶上：不缓存空结果（否则"冷启动没赶上"会被钉成 5 分钟空板），
        # 结构化 503 让前端 10s 后重试——那时后台线程已把缓存焐热。
        raise HTTPException(
            status_code=503,
            detail={
                "code": "REVIEW_BOARD_TIMEOUT",
                "message": f"复盘聚合超时({int(_BOARD_DEADLINE_S)}s),数据仍在后台加载,请稍后刷新",
                "retryable": True,
                "retry_after_s": 10,
            },
        )
    ttl = _BOARD_PARTIAL_TTL_S if data.get("partial") else (300 if date is None else 1800)
    cache.set(key, data, ttl=ttl)
    return {"data": data, "_meta": _board_meta(data, cached=False)}


@router.get("/sentiment")
async def review_sentiment(
    days: int = Query(5, ge=2, le=10),
    refresh: bool = Query(False, description="跳过缓存,强制刷新"),
):
    """近 N 个交易日情绪周期"""
    key = f"review:sentiment:{days}"
    if refresh:
        cache.delete(key)
    cached = cache.get(key)
    if cached is not None:
        return {"data": cached, "_meta": _meta(cached=True)}
    data = await asyncio.to_thread(get_sentiment_cycle, days)
    cache.set(key, data, ttl=300)
    return {"data": data, "_meta": _meta(cached=False)}


@router.get("/first_board")
async def review_first_board(
    date: str | None = Query(None, pattern=r"^\d{8}$"),
    top: int = Query(20, ge=1, le=100),
    refresh: bool = Query(False, description="跳过缓存,强制刷新"),
):
    """当日首板分析"""
    key = f"review:first_board:{date or 'today'}:{top}"
    if refresh:
        cache.delete(key)
    cached = cache.get(key)
    if cached is not None:
        return {"data": cached, "_meta": _meta(cached=True)}
    data = await asyncio.to_thread(analyze_first_boards, date, top=top)
    cache.set(key, data, ttl=300 if date is None else 1800)
    return {"data": data, "_meta": _meta(cached=False)}


class ThreeQuestionRequest(BaseModel):
    stock_code: str = Field(..., min_length=6, max_length=6)
    mode: str = Field("auto", pattern="^(auto|manual)$")
    sector: str = ""
    stock_name: str = ""
    prev_close: float | None = None
    break_close: float | None = None
    auction_price: float | None = None
    sector_change_pct: float | None = None
    sector_limit_up_count: int | None = None
    is_sector_leader: bool | None = None


@router.post("/three_question")
@limiter.limit("20/minute")
async def three_question(request: Request, req: ThreeQuestionRequest) -> dict[str, Any]:
    """出手三问:身份 / 断板 / 竞价,全部通过才返回可出手结论"""
    code = req.stock_code.strip()
    if not _CODE_RE.match(code):
        raise HTTPException(status_code=400, detail="股票代码需为 6 位数字")
    try:
        data = await asyncio.to_thread(
            check_three_questions,
            code,
            mode=req.mode,
            sector=req.sector.strip(),
            stock_name=req.stock_name.strip(),
            prev_close=req.prev_close,
            break_close=req.break_close,
            auction_price=req.auction_price,
            sector_change_pct=req.sector_change_pct,
            sector_limit_up_count=req.sector_limit_up_count,
            is_sector_leader=req.is_sector_leader,
        )
    except Exception as e:
        logger.exception(f"three_question {code} failed")
        raise HTTPException(status_code=503, detail=f"三问校验失败:{type(e).__name__}") from e
    return {"data": data, "_meta": _meta(cached=False)}


class JournalEntryRequest(BaseModel):
    action: str = Field(..., pattern="^(buy|sell|abandon|watch)$")
    stock_code: str = Field(..., min_length=6, max_length=6)
    stock_name: str = ""
    price: float | None = None
    quantity: float | None = None
    gate_passed: bool | None = None
    gate_mode: str = ""
    gate_missing: list[str] = Field(default_factory=list)
    gate_failed: list[str] = Field(default_factory=list)
    note: str = ""
    emotion: str = ""
    trade_date: str = ""


@router.post("/journal", dependencies=[Depends(require_admin)])
@limiter.limit("20/minute")
async def add_journal_entry(request: Request, req: JournalEntryRequest) -> dict[str, Any]:
    """记录一条交易日志(买入/卖出/放弃/观察),写入 data/trade_journal.jsonl"""
    try:
        entry = await asyncio.to_thread(append_entry, req.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"data": entry, "_meta": _meta(cached=False)}


@router.get("/journal", dependencies=[Depends(require_admin)])
async def get_journal(limit: int = Query(200, ge=1, le=500)) -> dict[str, Any]:
    """交易日志 + 纪律归因统计"""
    report = await asyncio.to_thread(journal_report, None, limit)
    return {"data": report, "_meta": _meta(cached=False)}
