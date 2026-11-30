"""P1(2026-11-30) 市场情绪质量分口径。

背景（线上缺陷）：
- `market_sentiment()` 无论数据如何都 `_build_meta("mixed", ...)` → 缓存 100 / 新鲜 80；
- 走指数代理（`basis=index_proxy`，涨跌家数全 None）时仍 `degraded=false`，
  用户把"指数推断"当"全市场涨跌统计"；而同类降级的 margin 却报 0 分 ——
  同一种"数据没拿到"在不同端点口径不一致。

本增量：`_sentiment_quality(data, cached)` 统一给分：
- counts 可用且 basis=="counts" → 100(cached)/95(fresh)
- index_proxy / partial_sample / 家数不可用 → 55（<70 → degraded）
- 剩余（空 payload / 无结论）→ 0
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from web.routes import market

_COUNTS_PAYLOAD = {
    "rise_count": 3000,
    "fall_count": 1200,
    "flat_count": 300,
    "sentiment": "偏多",
    "ratio": 0.67,
    "basis": "counts",
    "counts_basis": "counts",
    "counts_available": True,
}

_INDEX_PROXY_PAYLOAD = {
    "rise_count": None,
    "fall_count": None,
    "flat_count": None,
    "sentiment": "偏空",
    "ratio": 0.35,
    "basis": "index_proxy",
    "counts_basis": "unavailable",
    "counts_available": False,
}

_UNAVAILABLE_PAYLOAD = {
    "rise_count": None,
    "fall_count": None,
    "flat_count": None,
    "sentiment": "--",
    "ratio": 0.5,
    "basis": "unavailable",
    "counts_basis": "unavailable",
    "counts_available": False,
}


@pytest.fixture(autouse=True)
def _clear_market_cache():
    market.cache.clear()
    yield
    market.cache.clear()


@pytest.fixture
def client():
    from web.api import app
    return TestClient(app)


def test_counts_basis_gets_high_score_and_not_degraded(monkeypatch, client):
    monkeypatch.setattr(market.ds2, "get_market_sentiment", lambda: dict(_COUNTS_PAYLOAD))

    fresh = client.get("/api/market/market_sentiment").json()["_meta"]
    assert fresh["quality_score"] == 95.0
    assert fresh["degraded"] is False
    assert fresh["sentiment_basis"] == "counts"
    assert fresh["counts_basis"] == "counts"
    assert fresh["counts_available"] is True

    # 缓存命中：counts 可用才允许 100
    cached_meta = client.get("/api/market/market_sentiment").json()["_meta"]
    assert cached_meta["cached"] is True
    assert cached_meta["quality_score"] == 100.0
    assert cached_meta["degraded"] is False


def test_index_proxy_is_degraded_with_55(monkeypatch, client):
    monkeypatch.setattr(market.ds2, "get_market_sentiment", lambda: dict(_INDEX_PROXY_PAYLOAD))

    meta = client.get("/api/market/market_sentiment").json()["_meta"]

    assert meta["quality_score"] == 55.0
    assert meta["degraded"] is True
    assert meta["sentiment_basis"] == "index_proxy"
    assert meta["counts_available"] is False


def test_unavailable_payload_scores_zero(monkeypatch, client):
    monkeypatch.setattr(market.ds2, "get_market_sentiment", lambda: dict(_UNAVAILABLE_PAYLOAD))

    meta = client.get("/api/market/market_sentiment").json()["_meta"]

    assert meta["quality_score"] == 0.0
    assert meta["degraded"] is True
    assert meta["sentiment_basis"] == "unavailable"


def test_empty_payload_does_not_inherit_default_score(monkeypatch, client):
    """空 dict 曾走默认 80/100 —— 现在必须 0 分 + degraded。"""
    monkeypatch.setattr(market.ds2, "get_market_sentiment", lambda: {})

    meta = client.get("/api/market/market_sentiment").json()["_meta"]

    assert meta["quality_score"] == 0.0
    assert meta["degraded"] is True


@pytest.mark.parametrize(
    ("payload", "cached", "expected"),
    [
        (_COUNTS_PAYLOAD, True, 100.0),
        (_COUNTS_PAYLOAD, False, 95.0),
        (_INDEX_PROXY_PAYLOAD, True, 55.0),
        (_INDEX_PROXY_PAYLOAD, False, 55.0),
        (_UNAVAILABLE_PAYLOAD, True, 0.0),
        (_UNAVAILABLE_PAYLOAD, False, 0.0),
        ({}, True, 0.0),
    ],
)
def test_sentiment_quality_matrix(payload, cached, expected):
    """缓存与新鲜两条路径都必须走同一口径（禁止空数据沿用 80/100）。"""
    quality, extra = market._sentiment_quality(payload, cached=cached)
    assert quality == expected
    assert set(extra.keys()) == {"sentiment_basis", "counts_basis", "counts_available"}


# ──────────────────────────────────────────────
# 跨端点口径一致性：market_sentiment vs market_wide_stats
# ──────────────────────────────────────────────
# 线上问题的一半是"同一个'没拿到'在两个端点给出互相矛盾的分数"：
# 一个 0 分、一个 100 分，用户/前端无从判断到底是不是降级。
# 这里锁住"同时不可用 → 两个都 0 + degraded"、"同时可用 → 两个都不 degraded"。
def test_backend_never_scores_missing_data_both_zero_and_hundred(monkeypatch, client):
    """同一时刻两边都拿不到数据：不允许一边 0 分一边 100 分。"""
    monkeypatch.setattr(market.ds2, "get_market_sentiment", lambda: {})
    monkeypatch.setattr(market.ds2, "get_market_wide_stats", lambda: {})

    sentiment_meta = client.get("/api/market/market_sentiment").json()["_meta"]
    market.cache.clear()  # 隔离缓存，确保 wide_stats 走新鲜路径
    wide_meta = client.get("/api/market/market_wide_stats").json()["_meta"]

    scores = (sentiment_meta["quality_score"], wide_meta["quality_score"])
    assert scores == (0.0, 0.0), f"同一种「没拿到」口径矛盾: {scores}"
    assert sentiment_meta["degraded"] is True
    assert wide_meta["degraded"] is True


def test_both_available_are_both_not_degraded(monkeypatch, client):
    """两边都有数据时都不算降级（避免过度报警让 degraded 失去意义）。"""
    monkeypatch.setattr(market.ds2, "get_market_sentiment", lambda: dict(_COUNTS_PAYLOAD))
    monkeypatch.setattr(
        market.ds2, "get_market_wide_stats",
        lambda: {
            "margin_balance": 1.82e12,
            "margin_trade_date": "2026-11-28",
            "block_trades_count": 42,
            "avg_shareholder_change_pct": -0.3,
        },
    )

    sentiment_meta = client.get("/api/market/market_sentiment").json()["_meta"]
    market.cache.clear()
    wide_meta = client.get("/api/market/market_wide_stats").json()["_meta"]

    assert sentiment_meta["degraded"] is False
    assert wide_meta["degraded"] is False
    assert sentiment_meta["quality_score"] >= 70
    assert wide_meta["quality_score"] >= 70

