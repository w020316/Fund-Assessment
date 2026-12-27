"""P1-05(2026-12-27): /api/health 三态口径 state / degraded_reasons。

线上缺陷：`/api/health` 恒报 status=ok / degraded=false，即使 data_sources.status=partial
且 runtime_sources 有 3 个 down；同一时刻 `/api/data/health` 报 overall=down，前端顶栏仍是绿点。

契约：
- status / liveness 恒 "ok" 仅表示进程存活（Render 探活依赖）；
- state ∈ {up, degraded, down} 与 degraded_reasons 承载真实健康状态：
  · 核心数据源依赖缺失 / 数据源全挂 → down
  · 数据源 partial 或运行期有 down/degraded 源 → degraded
  · 其余 → up
- Q-11(2026-12-27)：degraded 与 state 严格对齐（state != "up" 即 True），
  杜绝 status="ok" / degraded=false / state="degraded" 三字段自相矛盾。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.test_health_data_sources import _install_upstreams, _ready


@pytest.fixture
def client():
    from web.api import app
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_probe_cache(monkeypatch):
    from web import api
    monkeypatch.setattr(api, "_probe_payload", None)
    monkeypatch.setattr(api, "_probe_at", 0.0)
    yield
    monkeypatch.setattr(api, "_probe_payload", None)
    monkeypatch.setattr(api, "_probe_at", 0.0)


def test_all_up_is_state_up(monkeypatch, client):
    from src.core import data_health

    _ready(monkeypatch)
    _install_upstreams(monkeypatch, True, True)
    data_health.reset()
    try:
        body = client.get("/api/health").json()
        assert body["state"] == "up"
        assert body["degraded_reasons"] == []
        assert body["status"] == "ok"
        assert body["liveness"] == "ok"
        assert body["degraded"] is False
    finally:
        data_health.reset()


def test_partial_source_is_degraded_not_up(monkeypatch, client):
    """单路数据源挂：state=degraded，degraded 同步为 True（口径统一），status 仍 ok。"""
    from src.core import data_health

    _ready(monkeypatch)
    _install_upstreams(monkeypatch, False, True)
    data_health.reset()
    try:
        body = client.get("/api/health").json()
        assert body["state"] == "degraded"
        assert body["degraded"] is True  # Q-11：与 state 严格一致
        assert body["status"] == "ok"
        assert body["degraded"] == (body["state"] != "up")
        assert any("核心行情源部分不可用" in r for r in body["degraded_reasons"])
    finally:
        data_health.reset()


def test_runtime_down_sources_make_state_degraded(monkeypatch, client):
    from src.core import data_health

    _ready(monkeypatch)
    _install_upstreams(monkeypatch, True, True)
    data_health.reset()
    try:
        data_health.record_failure("ddx_em", "boom")
        body = client.get("/api/health").json()
        assert body["state"] == "degraded"
        assert body["degraded"] is True
        assert any("运行期断源" in r and "ddx_em" in r for r in body["degraded_reasons"])
    finally:
        data_health.reset()


def test_both_upstreams_down_is_state_down(monkeypatch, client):
    from src.core import data_health

    _ready(monkeypatch)
    _install_upstreams(monkeypatch, False, False)
    data_health.reset()
    try:
        body = client.get("/api/health").json()
        assert body["state"] == "down"
        assert body["degraded"] is True
        assert body["status"] == "ok"  # 探活仍 200/ok（Render 依赖）
    finally:
        data_health.reset()
