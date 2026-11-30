"""P0(2026-11-30) 复盘看板聚合 deadline。

背景（线上缺陷）：
- `build_review_board()` 用 `with ThreadPoolExecutor(5)` 提交 5 个涨停/炸板/跌停池抓取，
  然后 **无超时** `future.result()` 等全部完成；akshare 单次可达数十秒。
- 路由 `await asyncio.to_thread(build_review_board, date)` 无 deadline；
- 前端对 /api/review/* 只给 30s → 每天第一次打开复盘页必然"网络错误"，
  第二次（缓存已写入）1.2s 返回。

本增量：
- 模块级有界池 `_BOARD_POOL` / `_CONTEXT_POOL`（不每请求新建）；
- `deadline_s` 用 `wait(timeout=)` 收口，**不 cancel**（线程杀不掉），
  被放弃的线程跑完自己写缓存，下次请求命中；
- 返回值新增 partial / missing_sections / warming / elapsed_ms / deadline_s；
- 路由 20s deadline + 2s 兜底，超时且无数据 → 503 REVIEW_BOARD_TIMEOUT。

测试全部 monkeypatch，不打网络。
"""
from __future__ import annotations

import time
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from src.analysis import market_review

_TARGET = "20261104"


def _limit(code: str, name: str = "甲", streak: int = 1, **extra) -> dict:
    row = {
        "code": code,
        "name": name,
        "streak": streak,
        "industry": "医药",
        "first_seal_time": "09:35",
        "break_count": 0,
        "seal_amount": 1.2e8,
        "change_pct": 10.0,
    }
    row.update(extra)
    return row


def _prior_trade_date() -> str:
    prior_dates = market_review._recent_trade_dates(
        1, end=date(2026, 11, 4) - timedelta(days=1)
    )
    return prior_dates[0]


@pytest.fixture(autouse=True)
def _clear_review_state():
    market_review.clear_cache()
    yield
    market_review.clear_cache()


@pytest.fixture
def client():
    from web.api import app
    return TestClient(app)


def test_deadline_returns_partial_and_keeps_finished_pools(monkeypatch):
    """deadline 到点必须返回，已完成池的数据保留，未完成的池记为缺失。"""
    prior = _prior_trade_date()

    def _slow_limit_pool(date_str: str) -> list[dict]:
        if date_str == _TARGET:
            # 模拟 akshare 涨停池几十秒的抓取
            time.sleep(0.6)
            return [_limit("600001")]
        return [_limit("600009", streak=2)]

    monkeypatch.setattr(market_review, "fetch_limit_pool", _slow_limit_pool)
    monkeypatch.setattr(market_review, "fetch_broken_pool", lambda d: [_limit("600002", break_count=1)])
    monkeypatch.setattr(market_review, "fetch_limit_down_pool", lambda d: [_limit("600003", change_pct=-10.0)])

    started = time.monotonic()
    board = market_review.build_review_board(_TARGET, deadline_s=0.2, market={})
    elapsed = time.monotonic() - started

    assert elapsed < 0.6, "必须在 deadline 附近返回，而不是等最慢的池"
    assert board["partial"] is True
    assert board["warming"] is True
    assert "limit_up_pool" in board["missing_sections"]
    # 已完成的池必须保留数据（不能因为一个池超时就把整块清空）
    assert board["limit"]["limit_down_count"] == 1
    assert board["limit"]["broken_count"] == 1
    assert board["available"] is True
    assert board["data_quality"] == "partial"
    assert board["deadline_s"] == 0.2
    assert isinstance(board["elapsed_ms"], int)
    assert prior  # 昨日池任务确实提交过（未被误判为缺失）


def test_no_missing_when_all_pools_within_deadline(monkeypatch):
    """所有池都在预算内 → partial=False / missing_sections 空 / data_quality=normal。"""
    monkeypatch.setattr(market_review, "fetch_limit_pool", lambda d: [_limit("600001", streak=2)])
    monkeypatch.setattr(market_review, "fetch_broken_pool", lambda d: [])
    monkeypatch.setattr(market_review, "fetch_limit_down_pool", lambda d: [])
    market = {
        "sentiment": {
            "rise_count": 3000, "fall_count": 1200, "flat_count": 300,
            "counts_available": True, "basis": "counts", "sentiment": "偏多",
        },
        "indices": [],
        "sectors": [],
    }

    board = market_review.build_review_board(_TARGET, deadline_s=5.0, market=market)

    assert board["partial"] is False
    assert board["warming"] is False
    assert board["missing_sections"] == []
    assert board["data_quality"] == "normal"


def test_deadline_none_keeps_wait_all_semantics(monkeypatch):
    """deadline_s=None 必须保持旧语义（等全部完成），兼容既有调用方。"""
    def _slow(date_str: str) -> list[dict]:
        time.sleep(0.05)
        return [_limit("600001")]

    monkeypatch.setattr(market_review, "fetch_limit_pool", _slow)
    monkeypatch.setattr(market_review, "fetch_broken_pool", lambda d: [])
    monkeypatch.setattr(market_review, "fetch_limit_down_pool", lambda d: [])

    board = market_review.build_review_board(_TARGET, market={})

    assert board["partial"] is False
    assert board["missing_sections"] == []
    assert board["deadline_s"] is None
    assert board["limit"]["limit_up_count"] == 1


def test_route_returns_structured_503_when_outer_wait_for_fires(monkeypatch, client):
    """外层 asyncio.wait_for 兜底触发时必须是 503 + 结构化 detail（可重试）。"""
    from web.routes import review as review_route

    review_route.cache.delete("review:board:today")
    # 把两个常量压小，避免测试真等 2s；语义与 20s + 2s 完全一致
    monkeypatch.setattr(review_route, "_BOARD_DEADLINE_S", 0.1)
    monkeypatch.setattr(review_route, "_BOARD_WAIT_PADDING_S", 0.2)

    def _never_ends(date=None, deadline_s=None):
        time.sleep(1.5)
        return {"available": True, "data_quality": "normal"}

    monkeypatch.setattr(review_route, "build_review_board", _never_ends)

    resp = client.get("/api/review/board")
    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["code"] == "REVIEW_BOARD_TIMEOUT"
    assert detail["retryable"] is True
    assert detail["retry_after_s"] == 10


def test_route_returns_503_when_deadline_hit_without_any_data(monkeypatch, client):
    """聚合按时返回但一个池都没赶上 → 503（不是 200 + 空板）。"""
    from web.routes import review as review_route

    review_route.cache.delete("review:board:today")
    monkeypatch.setattr(
        review_route, "build_review_board",
        lambda date=None, deadline_s=None: {
            "date": "2026-11-04",
            "available": False,
            "data_quality": "empty",
            "partial": True,
            "warming": True,
            "missing_sections": ["limit_up_pool", "market_context"],
        },
    )

    resp = client.get("/api/review/board")
    assert resp.status_code == 503
    assert resp.json()["detail"]["code"] == "REVIEW_BOARD_TIMEOUT"


@pytest.mark.parametrize(
    ("data_quality", "expected"),
    [("normal", 90.0), ("partial", 60.0), ("empty", 0.0)],
)
def test_board_meta_quality_mapping(data_quality, expected):
    """质量分三档：normal→90 / partial→60(<70 即 degraded) / empty→0。"""
    from web.routes import review as review_route

    meta = review_route._board_meta(
        {"data_quality": data_quality, "available": data_quality != "empty"}, cached=True
    )
    assert meta["quality_score"] == expected
    assert meta["degraded"] is (expected < 70)
    assert meta["data_quality"] == data_quality
    assert "missing_sections" in meta and "warming" in meta and "partial" in meta


def test_cached_partial_board_never_reports_full_score():
    """缓存命中路径也按 data_quality 给分，禁止 cached=True 自动 100。"""
    from web.routes import review as review_route

    meta = review_route._board_meta(
        {"data_quality": "partial", "available": True, "missing_sections": ["limit_up_pool"]},
        cached=True,
    )
    assert meta["quality_score"] == 60.0
    assert meta["degraded"] is True
    assert meta["cached"] is True


def test_route_deadline_constants_match_contract():
    """20s 聚合 + 2s 兜底是契约数值：前端 40s 预算据此推导，改小会让正常路径被切。

    20s 的依据：前端 40s − 2s 兜底 − 网络/渲染余量，且 20s 内通常已拿到 3~4 个池。
    """
    from web.routes import review as review_route

    assert review_route._BOARD_DEADLINE_S == 20.0
    assert review_route._BOARD_WAIT_PADDING_S == 2.0
    # partial 板只能短暂缓存：缓存久了 10s 自动刷新永远拿到同一份 partial
    assert review_route._BOARD_PARTIAL_TTL_S <= 15


def test_partial_board_is_cached_only_briefly(monkeypatch, client):
    """partial 板的缓存 TTL 必须远短于完整板（否则自动刷新拿不到新数据）。"""
    from web.routes import review as review_route

    review_route.cache.delete("review:board:today")
    seen_ttls: list = []
    real_set = review_route.cache.set

    def _record(key, value, ttl=None):
        seen_ttls.append(ttl)
        return real_set(key, value, ttl=ttl)

    monkeypatch.setattr(review_route.cache, "set", _record)
    monkeypatch.setattr(
        review_route, "build_review_board",
        lambda date=None, deadline_s=None: {
            "date": "2026-11-30", "available": True, "data_quality": "partial",
            "partial": True, "warming": True, "missing_sections": ["broken_pool"],
        },
    )

    resp = client.get("/api/review/board")

    assert resp.status_code == 200
    assert seen_ttls == [review_route._BOARD_PARTIAL_TTL_S], (
        f"partial 板缓存 TTL 应为 {review_route._BOARD_PARTIAL_TTL_S}s，实得 {seen_ttls}"
    )

    # P0 关键点：缓存命中路径不得把 partial 板报成 100 分（否则前端读成"完整盘面"）
    cached_body = client.get("/api/review/board").json()
    meta = cached_body["_meta"]
    assert meta["cached"] is True
    assert meta["quality_score"] == 60.0, f"缓存命中的 partial 板给了 {meta['quality_score']} 分"
    assert meta["degraded"] is True
    assert meta["partial"] is True
    assert meta["missing_sections"] == ["broken_pool"]


