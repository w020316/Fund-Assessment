"""P2(2026-11-30) K 线接口不再静默忽略错误参数。

背景（线上缺陷）：
- `GET /api/market/stock_kline?code=600519&count=120` 正常；
- 但调用方传 `limit=3`（当时并不存在的参数名）既不报错也不生效 ——
  FastAPI 默认忽略未知 query，前端以为拿到了 3 条，实际是 120 条。

本增量（只收口 K 线 / 缠论 / 信号三个端点，不全站铺开以免打断既有客户端）：
- `period` 加 `pattern="^(daily|weekly|monthly)$"`；
- `count` / `limit` 双参数：都没传→120；只传一个→用它；都传且不等→400 PARAM_CONFLICT；
- 未知查询参数 → 400 UNKNOWN_QUERY_PARAM（附 allowed 白名单）；
- `_meta` extra 带 count（实际条数）与 limit_alias_used。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from web.routes import market

_KLINE_ROWS = [
    {"date": f"2026-11-{i:02d}", "open": 10.0, "high": 11.0, "low": 9.5,
     "close": 10.5, "volume": 1000.0, "amount": 10000.0}
    for i in range(1, 6)
]


@pytest.fixture(autouse=True)
def _clear_kline_cache():
    """只删本次用到的 key，避免 clear() 把其它模块的缓存文件一起清掉。"""
    for key in (
        "market:stock_kline:600519:daily:120",
        "market:stock_kline:600519:daily:3",
        "market:chanlun:600519:daily:180",
    ):
        market.cache.delete(key)
    yield
    for key in (
        "market:stock_kline:600519:daily:120",
        "market:stock_kline:600519:daily:3",
        "market:chanlun:600519:daily:180",
    ):
        market.cache.delete(key)


@pytest.fixture
def client():
    from web.api import app
    return TestClient(app)


def test_limit_alias_is_honoured(monkeypatch, client):
    """limit 是 count 的兼容别名：必须真的生效，且在 _meta 里标注。"""
    seen: dict = {}

    def _fake_kline(code, period="daily", count=120):
        seen["count"] = count
        return list(_KLINE_ROWS[:3])

    monkeypatch.setattr(market.ds2, "get_kline_mootdx", _fake_kline)

    body = client.get("/api/market/stock_kline?code=600519&limit=3").json()

    assert seen["count"] == 3, "limit 别名没生效 → 调用方拿到的条数与预期不符"
    assert body["_meta"]["limit_alias_used"] is True
    assert body["_meta"]["count"] == 3
    assert len(body["data"]) == 3


def test_default_count_is_120_when_neither_given(monkeypatch, client):
    seen: dict = {}

    def _fake_kline(code, period="daily", count=120):
        seen["count"] = count
        return []

    monkeypatch.setattr(market.ds2, "get_kline_mootdx", _fake_kline)

    body = client.get("/api/market/stock_kline?code=600519").json()

    assert seen["count"] == 120
    assert body["_meta"]["limit_alias_used"] is False


def test_equal_count_and_limit_are_accepted(monkeypatch, client):
    seen: dict = {}

    def _fake_kline(code, period="daily", count=120):
        seen["count"] = count
        return []

    monkeypatch.setattr(market.ds2, "get_kline_mootdx", _fake_kline)

    resp = client.get("/api/market/stock_kline?code=600519&count=120&limit=120")

    assert resp.status_code == 200
    assert seen["count"] == 120
    assert resp.json()["_meta"]["limit_alias_used"] is False


def test_count_limit_conflict_returns_400(client):
    resp = client.get("/api/market/stock_kline?code=600519&count=120&limit=3")

    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert detail["code"] == "PARAM_CONFLICT"
    assert detail["retryable"] is False
    assert "count=120" in detail["message"] and "limit=3" in detail["message"]


def test_unknown_query_param_returns_400(client):
    resp = client.get("/api/market/stock_kline?code=600519&foo=1")

    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert detail["code"] == "UNKNOWN_QUERY_PARAM"
    assert "foo" in detail["message"]
    assert "code" in detail["allowed"] and "limit" in detail["allowed"]


def test_invalid_period_returns_422(client):
    resp = client.get("/api/market/stock_kline?code=600519&period=hourly")
    assert resp.status_code == 422


def test_whitelisted_cache_buster_is_accepted(monkeypatch, client):
    """`_t=1` 是前端常用 cache-buster，不能因为严格校验被打断。"""
    monkeypatch.setattr(market.ds2, "get_kline_mootdx", lambda code, period="daily", count=120: [])

    resp = client.get("/api/market/stock_kline?code=600519&_t=1")

    assert resp.status_code == 200


def test_chanlun_also_rejects_unknown_params(client):
    resp = client.get("/api/market/chanlun?code=600519&bogus=2")

    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "UNKNOWN_QUERY_PARAM"


def test_signals_also_rejects_unknown_params(client):
    # 依赖在取数之前执行，所以不会触发真实 mootdx 请求
    resp = client.get("/api/market/signals?code=600519&nope=1")

    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "UNKNOWN_QUERY_PARAM"


# ──────────────────────────────────────────────
# 回归护栏：收紧参数校验不得打断既有前端调用
# ──────────────────────────────────────────────
# 前端既有调用形如 `?code=&period=&count=&_t=<时间戳>`（`_t` 是 cache-buster）。
# 严格白名单一旦漏掉某个既有参数，线上就会整片 400 —— 这比"静默忽略"更糟。
@pytest.mark.parametrize("endpoint", ["/api/market/chanlun", "/api/market/signals"])
def test_existing_frontend_call_shape_is_not_rejected(monkeypatch, client, endpoint):
    monkeypatch.setattr(
        market.ds2, "get_kline_mootdx",
        lambda code, period="daily", count=180: [],
    )
    resp = client.get(endpoint, params={
        "code": "600519", "period": "daily", "count": "180", "_t": "1764500000",
    })

    assert resp.status_code == 200, f"{endpoint} 把既有前端调用判成 400: {resp.text[:200]}"


@pytest.mark.parametrize("alias", ["_t", "refresh", "token", "_"])
def test_cache_buster_aliases_are_whitelisted(monkeypatch, client, alias):
    """`_t` / `refresh` / `token` / `_` 都是已知前端参数，必须在白名单内。"""
    monkeypatch.setattr(
        market.ds2, "get_kline_mootdx", lambda code, period="daily", count=180: []
    )

    resp = client.get("/api/market/stock_kline", params={"code": "600519", alias: "1"})

    assert resp.status_code == 200, f"{alias} 被误判为未知参数: {resp.text[:200]}"


def test_count_only_still_works_like_before(monkeypatch, client):
    """`?count=5` 行为不变：alias=false，且传给数据源的就是 5。"""
    seen: dict = {}

    def _fake(code, period="daily", count=120):
        seen["count"] = count
        return list(_KLINE_ROWS[:5])

    monkeypatch.setattr(market.ds2, "get_kline_mootdx", _fake)

    body = client.get("/api/market/stock_kline?code=600519&count=5").json()

    assert seen["count"] == 5
    assert body["_meta"]["limit_alias_used"] is False
    assert len(body["data"]) <= 5


def test_limit_returns_at_most_three_rows(monkeypatch, client):
    """`?limit=3` 必须真的只回 ≤3 条（缺陷原状：静默返回 120 条）。"""
    monkeypatch.setattr(
        market.ds2, "get_kline_mootdx",
        lambda code, period="daily", count=120: list(_KLINE_ROWS[:3]),
    )

    body = client.get("/api/market/stock_kline?code=600519&limit=3").json()

    assert len(body["data"]) <= 3
    # _meta.count 必须等于**实际**条数，不能回显请求参数
    assert body["_meta"]["count"] == len(body["data"])

