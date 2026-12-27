"""P1-05(2026-12-27): /api/health 三态口径 state / degraded_reasons。

线上缺陷：`/api/health` 恒报 status=ok / degraded=false，即使 data_sources.status=partial
且 runtime_sources 有 3 个 down；同一时刻 `/api/data/health` 报 overall=down，前端顶栏仍是绿点。

契约：
- 旧字段语义不变（status 恒 "ok"、degraded 仅核心能力全挂时为 True），存量测试仍绿；
- 新增 state ∈ {up, degraded, down} 与 degraded_reasons 列表承载真实状态：
  · 核心数据源依赖缺失 / 数据源全挂 → down
  · 数据源 partial 或运行期有 down/degraded 源 → degraded
  · 其余 → up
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
        assert body["degraded"] is False
    finally:
        data_health.reset()


def test_partial_source_is_degraded_not_up(monkeypatch, client):
    """单路数据源挂：旧字段 degraded 仍 False（不噪音化），但 state 必须是 degraded。"""
    from src.core import data_health

    _ready(monkeypatch)
    _install_upstreams(monkeypatch, False, True)
    data_health.reset()
    try:
        body = client.get("/api/health").json()
        assert body["degraded"] is False  # 旧契约保持
        assert body["state"] == "degraded"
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
        assert body["status"] == "ok"  # 探活仍 200/ok（Render 依赖）
    finally:
        data_health.reset()
