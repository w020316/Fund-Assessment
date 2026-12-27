from typing import Annotated, Any, Literal

import asyncio
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from loguru import logger
from pydantic import BaseModel, Field

from src.core import data_source_v2 as ds2
from src.core.validation import validate_returns
from src.utils.auth import require_admin
from web.rate_limiter import limiter

router = APIRouter()

# R-03(2026-11-05): 回测逐票拉取历史行情, 无上限时会长时间挂起(实测 >150s)。
# R-06(2026-11-05): 根因是候选池用 ak.stock_zh_a_spot_em()(59 页/约 70s)且逐票
# 重复拉全市场快照;修复后实测 12~15s 可完成。上限从 45s 收紧到 30s:
# 正常路径有充足余量,异常路径也更早给出可读失败(不靠"拉长时间"掩盖问题)。
BACKTEST_TIMEOUT_SECONDS = 30

# 阶段五 R1:回测同时只允许一个任务。
# 单次回测已用 4 个因子线程 + 20s 预算;并发再来几次会同时打满上游与 512MB 实例,
# 表现为"所有请求都超时"。这里用非阻塞锁快速拒绝,而不是排队(排队只会更糟)。
# D-04(2026-11-17):JSON 出口的数值消毒。回测/优化返回的是浮点比率(IR/Sharpe/
# 年化/回撤), 一旦上游给出 inf/nan, Starlette 的 `JSONResponse(allow_nan=False)`
# 会抛 ValueError → 500;更隐蔽的是 nan 参与排序恒 False, 同一份数据两次请求
# 可能得到不同排名。这里统一把非有限浮点换成 None(前端本就按「—」渲染 null),
# 与第五轮在 dashboard.py 建立的消毒纪律保持同一套规矩。
def _sanitize_floats(value: Any) -> Any:
    """递归把 inf/nan 换成 None;dict/list/tuple 逐层处理, 其余原样返回。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        return {key: _sanitize_floats(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_floats(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _rank_key(item: dict[str, Any]) -> tuple[bool, float]:
    """排名键: IR 缺失/非有限 → 稳定排在末尾;其余按 IR 降序。"""
    best = item.get("best") or {}
    ir = _sanitize_floats(best.get("information_ratio"))
    if ir is None:
        return (True, 0.0)
    return (False, -float(ir))


_BACKTEST_GUARD = threading.Lock()


def _single_backtest_guard():
    if not _BACKTEST_GUARD.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="上一次回测仍在进行,请稍后再试")
    try:
        yield
    finally:
        _BACKTEST_GUARD.release()


# 策略自进化 B6(设计文档 §2): 公开别名——锁唯一真源仍是 _BACKTEST_GUARD,
# evolution 等新重型任务复用同一把锁(进化与回测互斥), 禁止另开新锁。
single_backtest_guard = _single_backtest_guard


_HAS_STRATEGIES = False
try:
    from src.strategies.a_stock_analyst import AStockAnalyst
    from src.strategies.bspro_quant import BSProQuant
    from src.strategies.cb_t0_sniper import CBT0Sniper
    from src.strategies.limit_up import LimitUpAnalyzer
    from src.strategies.trading_quant import TradingQuant
    _HAS_STRATEGIES = True
except ImportError as e:
    logger.warning(f"import strategy modules failed: {e}")


class AnalyzeRequest(BaseModel):
    stock_code: str
    strategy_type: str = "comprehensive"


class AnalyzeResponse(BaseModel):
    stock_code: str
    strategy_type: str
    result: dict[str, Any]


class NewHighItem(BaseModel):
    stock_code: str
    stock_name: str
    change_pct: float
    volume: float
    amount: float


class LimitUpItem(BaseModel):
    stock_code: str
    stock_name: str
    level: str
    reason: str
    seal_time: str
    open_count: int
    seal_volume: float
    quality_score: float


class CBItem(BaseModel):
    cb_code: str
    cb_name: str
    stock_code: str
    stock_name: str
    cb_price: float
    stock_price: float
    conversion_price: float
    conversion_value: float
    premium_rate: float
    is_limit_up: bool
    volume_ratio: float
    turnover_rate: float


class BacktestRequest(BaseModel):
    strategy: str = "bspro_quant"
    stock_code: str = ""
    start_date: str = ""
    end_date: str = ""


class BacktestResponse(BaseModel):
    strategy: str
    stock_code: str
    total_return: float
    annualized_return: float
    max_drawdown: float
    sharpe_ratio: float
    win_rate: float
    trades: int
    warning: str = "假设性回测：因子为当前快照，存在未来函数偏差，且未扣交易成本"
    partial: bool = False
    unavailable_reason: str | None = None


class StrategyInfo(BaseModel):
    name: str
    display_name: str
    description: str
    enabled: bool


class FactorResearchRequest(BaseModel):
    csv_data: str = Field(..., min_length=1, max_length=2_000_000)
    window: int = Field(20, ge=2, le=120, strict=True)
    horizon: int = Field(20, ge=1, le=120, strict=True)
    groups: int = Field(5, ge=2, le=10, strict=True)
    min_listing_days: int = Field(120, ge=0, le=1000, strict=True)
    min_average_amount: float = Field(5_000_000, ge=0, le=1e12, allow_inf_nan=False)
    direction: Literal[-1, 1] = 1
    train_ratio: float = Field(0.7, ge=0.5, le=0.9, allow_inf_nan=False)


class ValidateRequest(BaseModel):
    returns: list[float] = Field(..., min_length=1, max_length=5000)
    train_size: int = Field(60, ge=5, le=1000)
    test_size: int = Field(20, ge=5, le=500)
    step: int | None = Field(None, ge=1, le=500)
    runs: int = Field(1000, ge=100, le=5000)


def _fallback_analysis(stock_code: str, strategy_type: str, error_msg: str = "") -> dict[str, Any]:
    """策略不可用时的降级响应(显式空值,不冒充真实评分)"""
    return {
        "stock_code": stock_code,
        "strategy_type": strategy_type,
        "scores": {
            "technical": 0.0,
            "capital": 0.0,
            "fundamental": 0.0,
            "news": 0.0,
            "sentiment": 0.0,
        },
        "total_score": 0.0,
        "signal": "N/A",
        "recommendation": f"策略模块不可用{(':' + error_msg) if error_msg else ''},请检查依赖",
        "available": False,
    }


def _lightweight_analysis(stock_code: str, strategy_type: str) -> dict[str, Any]:
    """策略模块未启用时,用基础数据源做轻量分析(不冒充完整策略)"""
    try:
        quote = ds2.get_realtime_quote_tencent([stock_code])
        financial = ds2.get_financial_snapshot(stock_code)
        kline = ds2.get_kline_mootdx(stock_code, count=30)
        flow = ds2.get_capital_flow_detail(stock_code)

        tech_score = 50.0
        if kline and len(kline) >= 5:
            recent = kline[-5:]
            closes = [d.get("close", 0) for d in recent]
            if closes[0] > 0:
                trend = (closes[-1] - closes[0]) / closes[0] * 100
                tech_score = max(10, min(90, 50 + trend * 5))

        fund_score = 50.0
        if financial:
            roe = financial.get("roe", 0)
            pe = financial.get("pe_ttm", 0)
            if pe > 0:
                fund_score = max(10, min(90, 50 + roe * 2 - (pe - 20) * 0.5))

        capital_score = 50.0
        if flow:
            main_pct = flow.get("main_inflow_pct", 0)
            capital_score = max(10, min(90, 50 + main_pct * 3))

        news_score = 50.0
        sentiment_score = 50.0

        if quote:
            change_pct = quote[0].get("change_pct", 0)
            sentiment_score = max(10, min(90, 50 + change_pct * 3))

        scores = {
            "technical": round(tech_score, 1),
            "capital": round(capital_score, 1),
            "fundamental": round(fund_score, 1),
            "news": round(news_score, 1),
            "sentiment": round(sentiment_score, 1),
        }
        total = sum(scores.values()) / len(scores)

        if total >= 70:
            signal = "BUY"
        elif total >= 55:
            signal = "WATCH"
        elif total >= 40:
            signal = "HOLD"
        else:
            signal = "SELL"

        name = quote[0].get("name", stock_code) if quote else stock_code
        price = quote[0].get("price", 0) if quote else 0

        return {
            "stock_code": stock_code,
            "strategy_type": strategy_type,
            "scores": scores,
            "total_score": round(total, 1),
            "signal": signal,
            "recommendation": f"{name}({stock_code}) 当前价{price},综合评分{total:.1f},信号:{signal}",
            "available": True,
            "source": "lightweight",
        }
    except Exception as e:
        logger.warning(f"_lightweight_analysis {stock_code} failed: {e}")
        return _fallback_analysis(stock_code, strategy_type)


def _normalize_analysis(result: dict) -> dict:
    if "scores" in result and isinstance(result.get("scores"), dict):
        return result
    scores = {}
    signal = "HOLD"
    recommendation = ""
    total = result.get("composite_score", 50)
    fund = result.get("fundamental", {})
    tech = result.get("technical", {})
    ind = result.get("industry", {})
    scores["fundamental"] = fund.get("score", 50) if isinstance(fund, dict) else 50
    scores["technical"] = tech.get("score", 50) if isinstance(tech, dict) else 50
    scores["capital"] = ind.get("score", 50) if isinstance(ind, dict) else 50
    scores["news"] = 50.0
    scores["sentiment"] = 50.0
    if total >= 70:
        signal = "BUY"
    elif total >= 55:
        signal = "WATCH"
    elif total < 40:
        signal = "SELL"
    parts = []
    if isinstance(fund, dict) and fund.get("roe"):
        parts.append(f"ROE={fund['roe']:.1f}%")
    if isinstance(tech, dict) and tech.get("trend"):
        parts.append(f"趋势={tech['trend']}")
    recommendation = f"综合评分{total:.1f}，信号：{signal}" + (f"，{','.join(parts)}" if parts else "")
    return {
        "stock_code": result.get("stock_code", ""),
        "strategy_type": result.get("strategy_type", ""),
        "scores": scores,
        "total_score": total,
        "signal": signal,
        "recommendation": recommendation,
    }


@router.post("/analyze", response_model=AnalyzeResponse, dependencies=[Depends(require_admin)])
async def analyze(req: AnalyzeRequest):
    if not _HAS_STRATEGIES:
        # 策略模块未启用时,用基础数据源做轻量分析(不冒充完整策略)
        return AnalyzeResponse(
            stock_code=req.stock_code,
            strategy_type=req.strategy_type,
            result=_lightweight_analysis(req.stock_code, req.strategy_type),
        )
    try:
        match req.strategy_type:
            case "comprehensive":
                analyst = AStockAnalyst()
                # P1 修复(2026-07-30):同步重型方法包裹到线程池,避免阻塞事件循环
                result = await asyncio.to_thread(analyst.comprehensive_analysis, req.stock_code)
            case "trading_quant":
                quant = TradingQuant()
                result = await asyncio.to_thread(quant.stock_analysis, req.stock_code)
            case "bspro_quant":
                quant = BSProQuant()
                result = await asyncio.to_thread(quant.compute_factors, req.stock_code)
            case _:
                analyst = AStockAnalyst()
                result = await asyncio.to_thread(analyst.comprehensive_analysis, req.stock_code)
        return AnalyzeResponse(
            stock_code=req.stock_code,
            strategy_type=req.strategy_type,
            result=_normalize_analysis(result),
        )
    except Exception:
        # P2 修复(2026-07-30):补 logger.exception 保留完整堆栈,便于排查
        logger.exception(f"analyze {req.stock_code} ({req.strategy_type}) failed")
        return AnalyzeResponse(
            stock_code=req.stock_code,
            strategy_type=req.strategy_type,
            result=_fallback_analysis(req.stock_code, req.strategy_type),
        )


def _is_trading_day(now=None) -> bool:
    """是否为 A 股交易日（当前口径：仅排除周末；法定节假日由上游数据自然缺省兜底）。

    2026-12-27 P2-04：休市日（周末）扫描类端点不再让用户反复重试「请稍后重试」，
    而是返回可区分的 non_trading_day + next_open_time，前端据此提示休市与下一开盘时间。
    单测在 conftest 中强制为 True，避免测试结果依赖运行当天的星期。
    """
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo
    now = now or _dt.now(ZoneInfo("Asia/Shanghai"))
    return now.weekday() < 5


def _non_trading_day_detail(operation: str) -> dict[str, Any]:
    """休市日扫描的 503 detail（错误码仍沿用 SCAN_DATA_UNAVAILABLE，保持既有契约）。"""
    from datetime import datetime as _dt
    from datetime import timedelta as _td
    from zoneinfo import ZoneInfo
    now = _dt.now(ZoneInfo("Asia/Shanghai"))
    days_ahead = (7 - now.weekday()) % 7 or 7  # 周末 → 下一个周一
    next_open = (now + _td(days=days_ahead)).replace(hour=9, minute=30, second=0, microsecond=0)
    return {
        "code": "SCAN_DATA_UNAVAILABLE",
        "non_trading_day": True,
        "message": (
            f"今日休市（周末），{operation}暂无当日数据；"
            f"下一交易日 {next_open:%Y-%m-%d %H:%M} 开盘后再试。"
        ),
        "retryable": True,
        "next_open_time": next_open.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _holiday_snapshot(key: str, operation: str, response: Response) -> list:
    """休市日（M-03，2026-12-27）：有最近交易日快照就回放（带 stale 头），没有才 503。

    快照只来自真实成功扫描（见 src/core/scan_snapshot.py），前端据
    X-Scan-Snapshot-Stale / X-Scan-Snapshot-Date 显式标注「最近交易日快照」。
    """
    from src.core import scan_snapshot

    snap = scan_snapshot.load(key)
    if snap and snap.get("data"):
        response.headers["X-Scan-Snapshot-Date"] = str(snap.get("trade_date") or "")
        response.headers["X-Scan-Snapshot-Stale"] = "1"
        logger.info(
            f"{operation} 休市日回放快照 trade_date={snap.get('trade_date')} count={snap.get('count')}"
        )
        return snap["data"]
    raise HTTPException(status_code=503, detail=_non_trading_day_detail(operation))


def _save_scan_snapshot(key: str, items) -> None:
    """成功扫描后落盘最近快照（空结果不覆盖）。"""
    from src.core import scan_snapshot

    try:
        if isinstance(items, list) and items:
            scan_snapshot.save(key, items)
    except Exception:  # noqa: BLE001 — 快照是增强能力，失败不影响主链路
        logger.debug("scan snapshot save failed", exc_info=True)


def _scan_unavailable(operation: str) -> HTTPException:
    """阶段二 R-13(2026-11-06):扫描失败必须显式 503, 不能返回 [] 冒充“今天没有机会”。"""
    return HTTPException(
        status_code=503,
        detail={
            "code": "SCAN_DATA_UNAVAILABLE",
            "message": f"{operation}数据源暂不可用,请稍后重试。",
            "retryable": True,
        },
    )


# akshare 的东财接口不设超时, 网络半挂起时会一直阻塞线程。
# 全流程探测实测 scan_limit_up 超过 60s 未返回, 前端与 Render Free 30s 都会先超时,
# 因此给扫描加上限: 超时即按"数据源不可用"返回 503, 而不是无限等待。
_SCAN_TIMEOUT_S = 15.0

# ── 扫描端点:并发规模钉死 + 半开熔断(E-01, 2026-11-17)─────────────────────
# 现实约束(写在这里, 免得后人以为这段能"杀掉挂起的任务"):
#   1. `asyncio.wait_for` 只能取消 **await**, 无法 kill 已在运行的线程;
#   2. akshare 的东财接口自己不设 socket 超时, 超时后线程仍会跑到 TCP 层放弃,
#      期间继续占着上游连接与内存;
#   3. 默认 executor 的线程数 = min(32, cpu+4)。一旦这些线程被挂起的扫描任务占满,
#      **全站所有 `asyncio.to_thread` 都会排队**(行情、复盘、持仓一起变慢) ——
#      这正是"加了 15s 超时反而制造雪崩"的机制。
# 所以这里能做、也只做两件事:
#   A. 把扫描放进**独立的 2 线程池**(`_scan_pool`), 爆炸半径限制在 2 个线程,
#      默认 executor 不再被扫描任务污染;
#   B. 半开熔断: 任一扫描超时后 60s 内直接 503(cooldown), **不再起新任务**,
#      避免把已经半挂的上游彻底打死; 冷却到期后自动放行一次重试(半开)。
_SCAN_POOL_SIZE = 2
_scan_pool = ThreadPoolExecutor(max_workers=_SCAN_POOL_SIZE, thread_name_prefix="scan")
_SCAN_COOLDOWN_S = 60.0
_scan_last_timeout: float = 0.0
# A-05(2026-11-17):进程内单飞。扫描端点没有参数, 同一时刻重复点击/多人同时点
# 会各自起一次全市场抓取(akshare 东财 59 页), 把上游和 2 线程池一起拖住。
# 有同类扫描在飞时直接拒绝, 而不是排队 —— 排队只会让等待时间线性增长。
_scan_inflight: set[str] = set()


def _scan_cooldown_remaining() -> float:
    """距扫描冷却结束还剩多少秒;0 表示未处于冷却期。"""
    if not _scan_last_timeout:
        return 0.0
    left = _SCAN_COOLDOWN_S - (time.monotonic() - _scan_last_timeout)
    return left if left > 0 else 0.0


def _scan_cooldown_unavailable(operation: str, remaining: float) -> HTTPException:
    """冷却期语义必须与"上游失败"可区分:前端据此提示"稍后再试"而不是"数据源坏了"。"""
    return HTTPException(
        status_code=503,
        detail={
            "code": "SCAN_DATA_UNAVAILABLE",
            "message": f"{operation}刚发生过超时,冷却中({remaining:.0f}s 后可重试)。",
            "retryable": True,
            "cooldown": True,
            "retry_after_s": round(remaining, 1),
        },
    )


def _scan_busy_unavailable(operation: str) -> HTTPException:
    """同类扫描已在飞:快速拒绝, 不再起第二个上游抓取。"""
    return HTTPException(
        status_code=503,
        detail={
            "code": "SCAN_IN_PROGRESS",
            "message": f"{operation}正在执行中,请稍后查看结果。",
            "retryable": True,
            "busy": True,
        },
    )


async def _run_scan(operation: str, fn, key: str | None = None):
    """在专用 2 线程池里跑同步扫描函数;单飞 + 冷却,避免堆叠上游抓取。

    参数:
        operation: 中文操作名,用于日志与错误文案。
        fn: 同步扫描函数(akshare / 策略对象方法)。
        key: 单飞键;缺省用 operation。不同操作互不阻塞。
    """
    global _scan_last_timeout
    # 2026-12-27 P2-04：休市日直接给「休市 + 下一开盘时间」，不启动上游抓取、不进入冷却
    if not _is_trading_day():
        logger.info(f"{operation} 休市日跳过上游调用")
        raise HTTPException(status_code=503, detail=_non_trading_day_detail(operation))
    remaining = _scan_cooldown_remaining()
    if remaining > 0:
        logger.info(f"{operation} 冷却中, 跳过上游调用(剩余 {remaining:.1f}s)")
        raise _scan_cooldown_unavailable(operation, remaining)
    flight_key = key or operation
    if flight_key in _scan_inflight:
        logger.info(f"{operation} 已有同参数请求在飞, 直接拒绝")
        raise _scan_busy_unavailable(operation)
    _scan_inflight.add(flight_key)
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_scan_pool, fn), timeout=_SCAN_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        # 注意: 这里的线程仍在跑(wait_for 只是不再等它)。冷却期的作用是
        # 不让新的挂起任务继续堆积, 而不是"取消"已经跑起来的那个。
        _scan_last_timeout = time.monotonic()
        logger.warning(f"{operation} timeout({_SCAN_TIMEOUT_S}s), 进入 {_SCAN_COOLDOWN_S:.0f}s 冷却")
        raise _scan_unavailable(operation)
    finally:
        _scan_inflight.discard(flight_key)


# A-05(2026-11-17):扫描是匿名面核心功能(runScan() 直接匿名调用),加 require_admin
# 会让匿名用户点扫描直接 401 —— 这是产品回归。改为只限流: 6 次/分钟/桶,
# 配合 _run_scan 的进程内单飞, 单人刷也起不了第二个上游抓取。
@router.get("/scan/new_high", response_model=list[NewHighItem])
@limiter.limit("6/minute")
async def scan_new_high(request: Request, response: Response):
    if not _is_trading_day():
        return _holiday_snapshot("new_high", "新高扫描", response)
    if not _HAS_STRATEGIES:
        top = []
        source_failed = False
        try:
            # P1 修复(2026-07-30):ds2 同步调用包裹到线程池
            top = await asyncio.to_thread(ds2.get_stock_ranking_em, sort_field="f3", sort_order=0, count=30)
        except Exception as e:
            source_failed = True
            logger.warning(f"get_stock_ranking_em failed: {e}")
        if not top:
            try:
                top = await asyncio.to_thread(ds2._get_stock_ranking_sina, "f3", 0, 30)
            except Exception as e:
                source_failed = True
                logger.warning(f"get_stock_ranking_sina failed: {e}")
        if not top and source_failed:
            raise _scan_unavailable("新高扫描")
        items: list[NewHighItem] = []
        for s in top:
            # M-04: 排名数值字段缺失时为 None(退市/停牌股);None 既不能比较大小,
            # 也不该被当成"涨幅 ≥3% 的新高" —— 直接跳过。
            pct = s.get("change_pct")
            if not isinstance(pct, (int, float)) or pct < 3:
                continue
            items.append(NewHighItem(
                stock_code=s.get("code", ""),
                stock_name=s.get("name", ""),
                change_pct=pct,
                # 量额是次要字段, 缺失沿用 0(它们不参与"是不是新高"的判断)
                volume=s.get("volume") or 0.0,
                amount=s.get("amount") or 0.0,
            ))
        _save_scan_snapshot("new_high", [i.model_dump() for i in items])
        return items
    try:
        import akshare as ak
        items: list[NewHighItem] = []
        # P1 修复(2026-07-30):akshare 同步调用包裹到线程池
        df = await _run_scan("新高扫描", ak.stock_zh_a_spot_em)
        if df is not None and not df.empty:
            df["涨跌幅"] = df["涨跌幅"].astype(float)
            df["成交额"] = df["成交额"].astype(float)
            high_df = df[df["涨跌幅"] > 5].sort_values("涨跌幅", ascending=False).head(20)
            for _, row in high_df.iterrows():
                items.append(NewHighItem(
                    stock_code=str(row.get("代码", "")),
                    stock_name=str(row.get("名称", "")),
                    change_pct=float(row.get("涨跌幅", 0)),
                    volume=float(row.get("成交量", 0)),
                    amount=float(row.get("成交额", 0)),
                ))
        _save_scan_snapshot("new_high", [i.model_dump() for i in items])
        return items
    except HTTPException:
        # E-01: _run_scan 抛的是有明确语义的 503(超时/冷却),不能被下面的通用
        # 兜底改写成"数据源不可用",否则 cooldown 标记会丢,前端无法区分"稍后再试"。
        raise
    except Exception:
        # P2 修复(2026-07-30):补日志; R-13:显式 503 而非 return []
        logger.exception("scan_new_high akshare path failed")
        raise _scan_unavailable("新高扫描")


@router.get("/scan/limit_up", response_model=list[LimitUpItem])
@limiter.limit("6/minute")
async def scan_limit_up(request: Request, response: Response):
    if not _is_trading_day():
        return _holiday_snapshot("limit_up", "涨停扫描", response)
    if not _HAS_STRATEGIES:
        return []
    try:
        analyzer = LimitUpAnalyzer()
        # P1 修复(2026-07-30):同步方法包裹到线程池
        results = await _run_scan("涨停扫描", analyzer.scan_limit_up)
        items = [LimitUpItem(
            stock_code=r.stock_code, stock_name=r.stock_name, level=r.level.value,
            reason=r.reason.value, seal_time=r.seal_time, open_count=r.open_count,
            seal_volume=r.seal_volume, quality_score=r.quality_score,
        ) for r in results]
        _save_scan_snapshot("limit_up", [i.model_dump() for i in items])
        return items
    except HTTPException:
        # E-01: 保留 _run_scan 的超时/冷却语义(见 scan_new_high 同名处理)
        raise
    except Exception:
        # P2 修复(2026-07-30):补日志; R-13:显式 503 而非 return []
        logger.exception("scan_limit_up failed")
        raise _scan_unavailable("涨停扫描")


@router.get("/scan/cb", response_model=list[CBItem])
@limiter.limit("6/minute")
async def scan_cb(request: Request, response: Response):
    if not _is_trading_day():
        return _holiday_snapshot("cb", "可转债扫描", response)
    if not _HAS_STRATEGIES:
        return []
    try:
        sniper = CBT0Sniper()
        # P1 修复(2026-07-30):同步方法包裹到线程池
        results = await _run_scan("可转债扫描", sniper.scan_cb_opportunities)
        items = [CBItem(
            cb_code=r.cb_code, cb_name=r.cb_name, stock_code=r.stock_code,
            stock_name=r.stock_name, cb_price=r.cb_price, stock_price=r.stock_price,
            conversion_price=r.conversion_price, conversion_value=r.conversion_value,
            premium_rate=r.premium_rate, is_limit_up=r.is_limit_up,
            volume_ratio=r.volume_ratio, turnover_rate=r.turnover_rate,
        ) for r in results]
        _save_scan_snapshot("cb", [i.model_dump() for i in items])
        return items
    except HTTPException:
        # E-01: 保留 _run_scan 的超时/冷却语义(见 scan_new_high 同名处理)
        raise
    except Exception:
        # P2 修复(2026-07-30):补日志; R-13:显式 503 而非 return []
        logger.exception("scan_cb failed")
        raise _scan_unavailable("可转债扫描")


@router.post("/backtest", response_model=BacktestResponse,
             dependencies=[Depends(require_admin), Depends(_single_backtest_guard)])
async def backtest(req: BacktestRequest):
    if not _HAS_STRATEGIES:
        raise HTTPException(status_code=503, detail="策略模块不可用，未执行回测")
    try:
        quant = BSProQuant()
        factor_combo = {"pe": -0.2, "roe_change": 0.3, "return_3m": 0.3, "sharpe": 0.2}
        # P1 修复(2026-07-30):
        # (1) 同步方法包裹到线程池
        # (2) 原代码异常时静默返回全零,用户无法区分"回测结果恰好全零"与"回测彻底失败",
        #     可能据此做出错误投资决策。改为抛 HTTPException 503 明确告知失败。
        # R-03(2026-11-05): 该回测逐票拉取历史行情, 外部数据源抖动时可无限挂起
        # (实测本机 >150s 无响应), 前端入口因此不可用 → 增加 45s 上限并明确报超时。
        result = await asyncio.wait_for(
            asyncio.to_thread(quant.backtest_strategy, factor_combo=factor_combo, period=60),
            timeout=BACKTEST_TIMEOUT_SECONDS,
        )
        # R-06:候选池取不到时上游明确失败,不返回全零冒充"回测完成"
        if result.get("error") == "DATA_SOURCE_UNAVAILABLE":
            raise HTTPException(status_code=503, detail=result.get("error_message") or "行情数据源暂不可用")
        no_trades_reason = (
            "无有效回测交易（上游历史 K 线可能不可用或区间内未触发信号）"
            if int(result.get("trades") or 0) == 0 and result.get("partial", False)
            else None
        )
        return BacktestResponse(
            strategy=req.strategy, stock_code=req.stock_code,
            total_return=result["total_return"],
            annualized_return=result["annualized_return"],
            max_drawdown=result["max_drawdown"],
            sharpe_ratio=result["sharpe_ratio"],
            win_rate=result["win_rate"],
            trades=result["trades"],
            warning=result.get("warning") or BacktestResponse.model_fields["warning"].default,
            partial=result.get("partial", False),
            unavailable_reason=no_trades_reason,
        )
    except asyncio.TimeoutError:
        logger.warning(f"backtest {req.strategy} 超时({BACKTEST_TIMEOUT_SECONDS}s)")
        raise HTTPException(
            status_code=503,
            detail=f"回测超时({BACKTEST_TIMEOUT_SECONDS}s), 行情数据源暂不可用, 请稍后重试",
        )
    except HTTPException:
        # R-06:内部抛出的是有明确语义的 503(如候选池不可用),不要被下面的
        # 通用兜底改写成"回测执行失败",否则真实原因丢失。
        raise
    except Exception:
        logger.exception(f"backtest {req.strategy} failed")
        raise HTTPException(status_code=503, detail="回测执行失败，请稍后重试")


@router.post("/factor-research", dependencies=[Depends(require_admin), Depends(_single_backtest_guard)])
@limiter.limit("3/minute")
async def factor_research(request: Request, req: FactorResearchRequest) -> dict[str, Any]:
    from src.core.factor_research import research_alpha144

    # F-2(2026-11-12): 与 backtest/optimize 对齐补超时保护。输入虽有界(2MB/面板
    # 10 万格)最坏耗时秒级, 但单飞锁会被占住, 兜底防止异常环境下的无限挂起。
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(research_alpha144, **req.model_dump()),
            timeout=BACKTEST_TIMEOUT_SECONDS * 2,
        )
    except asyncio.TimeoutError:
        logger.warning("factor_research 超时")
        raise HTTPException(
            status_code=503, detail="因子检验超时，请缩小 CSV 日期范围或股票池后重试"
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"data": result}


class OptimizeMaCrossRequest(BaseModel):
    stock_code: str = Field(..., min_length=1, max_length=12)
    start_date: str = Field("", max_length=10, description="YYYY-MM-DD,空则默认近一年")
    end_date: str = Field("", max_length=10, description="YYYY-MM-DD,空则默认今天")
    # 立项 2 收口(2026-11-12): 自定义窗口范围,空则用引擎默认(3-11 × 10-40:5)。
    # 向量化快路径实测 77x,支撑高密度网格;上限防滥用(单维 60 值/总组合 2000)。
    short_windows: list[Annotated[int, Field(ge=2, le=120)]] = Field(default_factory=list, max_length=60)
    long_windows: list[Annotated[int, Field(ge=2, le=120)]] = Field(default_factory=list, max_length=60)


_MAX_GRID_COMBOS = 2000


@router.post("/optimize-ma-cross", dependencies=[Depends(require_admin), Depends(_single_backtest_guard)])
@limiter.limit("3/minute")
async def optimize_ma_cross(request: Request, req: OptimizeMaCrossRequest) -> dict[str, Any]:
    """MA 金叉策略参数网格优化(视频链路 STEP 15)。

    K线单次取数,对每组 (MA_short, MA_long) 复用同一份数据模拟,
    网格按信息比率降序,前端据此画热力图。与回测共用单飞锁。
    自定义窗口范围(立项 2 收口): 组合总数上限 2000,超限 422。
    """
    from datetime import date as _date, timedelta as _timedelta

    from src.core.backtest import BacktestEngine

    stock_code = req.stock_code.strip()
    # F-4(2026-11-12): 六位数字 A 股代码服务端校验, 莫让非法代码走完上游取数
    # 才以"网格为空"的笼统提示失败, 用户无从知道错在输入。
    if len(stock_code) != 6 or not stock_code.isdigit():
        raise HTTPException(status_code=422, detail="股票代码必须是 6 位数字的 A 股代码")
    try:
        end = _date.fromisoformat(req.end_date.strip()) if req.end_date.strip() else _date.today()
        start = _date.fromisoformat(req.start_date.strip()) if req.start_date.strip() else _date.today() - _timedelta(days=365)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日期格式应为 YYYY-MM-DD") from exc
    if start >= end:
        raise HTTPException(status_code=422, detail="start_date 必须早于 end_date")

    shorts = sorted(set(req.short_windows)) if req.short_windows else None
    longs = sorted(set(req.long_windows)) if req.long_windows else None
    if shorts or longs:
        valid_pairs = sum(
            1 for s in (shorts or range(3, 12)) for lw in (longs or range(10, 41, 5)) if s < lw
        )
        if valid_pairs == 0:
            raise HTTPException(status_code=422, detail="网格为空：MA_short 必须小于 MA_long 才有有效组合")
        if valid_pairs > _MAX_GRID_COMBOS:
            raise HTTPException(
                status_code=422,
                detail=f"网格组合数 {valid_pairs} 超过上限 {_MAX_GRID_COMBOS}，请缩小窗口范围或增大步长",
            )

    engine = BacktestEngine()
    try:
        kwargs: dict[str, Any] = {}
        if shorts or longs:
            kwargs["short_windows"] = shorts
            kwargs["long_windows"] = longs
        result = await asyncio.wait_for(
            asyncio.to_thread(engine.optimize_ma_cross, stock_code, start.isoformat(), end.isoformat(), **kwargs),
            timeout=BACKTEST_TIMEOUT_SECONDS * 2,
        )
    except asyncio.TimeoutError:
        logger.warning(f"optimize_ma_cross {stock_code} 超时")
        raise HTTPException(status_code=503, detail="参数优化超时，请缩小日期范围后重试")
    except Exception as e:
        logger.exception(f"optimize_ma_cross {stock_code} 执行失败: {e}")
        raise HTTPException(status_code=503, detail="参数优化执行失败，请稍后重试")
    clean = _sanitize_floats(result)
    resp_body: dict[str, Any] = {
        # D-04: 网格与最优组合里的 inf/nan 一律换成 null, 否则 JSON 序列化即 500
        "data": clean,
        "warning": "量化策略存在失效可能，历史回测不代表未来收益；网格最优点通常是过拟合幸存者，实盘请先小资金验证。",
    }
    if not clean.get("grid"):
        resp_body["_meta"] = {
            "degraded": True,
            "unavailable_reason": clean.get("unavailable_reason") or "未取得该区间的有效历史 K 线或无有效参数组合",
        }
    return resp_body


class CompareMaCrossRequest(BaseModel):
    # 多标的对比(范围裁决后量化本体首项): 每只股票独立跑默认网格取最优,
    # 上限 5 只 —— 单飞锁整段持有, 数量越大锁占用越久(逐票拉 K 线是主要耗时)。
    stock_codes: list[Annotated[str, Field(min_length=6, max_length=6)]] = Field(
        ..., min_length=2, max_length=5,
    )
    start_date: str = Field("", max_length=10, description="YYYY-MM-DD,空则默认近一年")
    end_date: str = Field("", max_length=10, description="YYYY-MM-DD,空则默认今天")


@router.post("/compare-ma-cross", dependencies=[Depends(require_admin), Depends(_single_backtest_guard)])
@limiter.limit("2/minute")
async def compare_ma_cross(request: Request, req: CompareMaCrossRequest) -> dict[str, Any]:
    """多标的 MA 金叉策略横向对比。

    每只股票独立跑默认网格(向量化 63 组合)取各自最优组合, 按信息比率
    降序排名。单只失败不拖垮整体, 在该条目中带 error 字段。与回测/优化
    共用单飞锁。各股票的"网格最优"存在幸存者偏差, 仅用于横向相对观察。
    """
    from datetime import date as _date, timedelta as _timedelta

    from src.core.backtest import BacktestEngine

    codes: list[str] = []
    for raw in req.stock_codes:
        code = raw.strip()
        if len(code) != 6 or not code.isdigit():
            raise HTTPException(status_code=422, detail=f"股票代码 {code!r} 必须是 6 位数字的 A 股代码")
        if code not in codes:
            codes.append(code)
    if len(codes) < 2:
        raise HTTPException(status_code=422, detail="去重后至少需要 2 只不同的股票代码")
    try:
        end = _date.fromisoformat(req.end_date.strip()) if req.end_date.strip() else _date.today()
        start = _date.fromisoformat(req.start_date.strip()) if req.start_date.strip() else _date.today() - _timedelta(days=365)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日期格式应为 YYYY-MM-DD") from exc
    if start >= end:
        raise HTTPException(status_code=422, detail="start_date 必须早于 end_date")

    def _run_all() -> list[dict[str, Any]]:
        engine = BacktestEngine()
        entries: list[dict[str, Any]] = []
        for code in codes:
            try:
                res = engine.optimize_ma_cross(code, start.isoformat(), end.isoformat())
                # D-04: 每个字段先消毒, 再进排序与响应体
                entries.append({"stock_code": code, **_sanitize_floats(res)})
            except Exception as e:
                logger.warning(f"compare_ma_cross {code} 执行失败: {e}")
                entries.append({"stock_code": code, "grid": [], "best": None, "error": "该股票数据获取或回测失败"})
        return entries

    try:
        # 与 optimize-ma-cross 单票 2×30s 预算对齐, 整体按票数放大
        entries = await asyncio.wait_for(asyncio.to_thread(_run_all), timeout=BACKTEST_TIMEOUT_SECONDS * 2 * len(codes))
    except asyncio.TimeoutError:
        logger.warning(f"compare_ma_cross {codes} 超时")
        raise HTTPException(status_code=503, detail="对比超时，请减少股票数量或缩小日期范围后重试")
    except Exception as e:
        logger.exception(f"compare_ma_cross {codes} 执行失败: {e}")
        raise HTTPException(status_code=503, detail="对比执行失败，请稍后重试")

    # D-04: 用显式排名键(缺失排末尾 + IR 降序), nan/inf 已在上一行被换成 None;
    # Python 的 sort 是稳定排序, 同 IR 的标的两次请求顺序完全一致。
    entries.sort(key=_rank_key)
    resp_body: dict[str, Any] = {
        "data": {"results": entries, "start_date": start.isoformat(), "end_date": end.isoformat()},
        "warning": "各标的取的是各自网格最优组合（幸存者偏差），横向排名仅反映同一区间内策略表现的相对差异；历史回测不代表未来收益。",
    }
    if not any(entry.get("best") for entry in entries):
        resp_body["_meta"] = {
            "degraded": True,
            "unavailable_reason": "全部标的均未取得有效历史 K 线或无有效参数组合",
        }
    return resp_body


@router.post("/validate", dependencies=[Depends(require_admin)])
@limiter.limit("20/minute")
async def validate_backtest(request: Request, req: ValidateRequest) -> dict[str, Any]:
    """回测结果验证:滚动样本外 + 蒙特卡洛

    输入为逐期收益率序列(如日收益,小数形式),不会触发任何交易或写操作。

    2026-11-05 R-13: 与 /analyze、/backtest 对齐挂 require_admin。
    该端点是纯计算密集 POST(自带 runs/step 可放大计算量), 仅靠 20/min 限流
    不足以防止被当作免费算力; 鉴权只在配置了 ADMIN_TOKEN 时生效, 本地 dev 仍放行。
    """
    result = await asyncio.to_thread(
        validate_returns,
        req.returns,
        train_size=req.train_size,
        test_size=req.test_size,
        step=req.step,
        runs=req.runs,
    )
    return {"data": result}


@router.get("/list", response_model=list[StrategyInfo])
async def strategy_list():
    return [
        StrategyInfo(name="comprehensive", display_name="综合分析", description="基本面+技术面+行业面综合评分", enabled=True),
        StrategyInfo(name="trading_quant", display_name="量化交易", description="多维度量化评分与信号", enabled=True),
        StrategyInfo(name="bspro_quant", display_name="因子量化", description="多因子模型与因子选股", enabled=True),
        StrategyInfo(name="limit_up", display_name="涨停板", description="涨停板扫描与晋级预测", enabled=True),
        StrategyInfo(name="cb_t0", display_name="可转债T+0", description="可转债日内T+0狙击", enabled=True),
        StrategyInfo(name="new_high", display_name="创业板新高", description="创业板新高突破扫描", enabled=True),
    ]
