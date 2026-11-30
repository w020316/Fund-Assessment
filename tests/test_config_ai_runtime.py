"""P1(2026-11-30) 配置页展示"实际生效 AI 路由"。

背景（线上缺陷）：
- `GET /api/config/settings` 直接返回 config/settings.yaml 的模板值
  （`provider: openai` / `model: gpt-4o` / `base_url: ""`）；
- 实际调用由 `src/core/llm_router.py` 的 Provider 链决定（线上 agnes/zhipu_glm）。
- 用户在配置页看到的模型与实际调用的模型完全不一致。

本增量：响应增加只读顶层 `ai_runtime`（不落盘、不含任何 key / base_url）：
`sources` 取 `health_check()` + `routing_health()`，字段白名单拷贝。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


class _FakeRouter:
    """模拟 LLMRouter：health_check 故意带敏感字段，验证它们不会泄露。"""

    def health_check(self) -> dict:
        return {
            "agnes": {
                "available": True,
                "model": "agnes-3.0-flash",
                "base_url": "https://api.example.com/v1?key=SECRET_BASE_URL",
                "priority": 1,
                "fail_count": 0,
                "circuit_open": False,
                "rpm": 30,
                "has_multi_keys": False,
                "provider_type": "openai",
                "protocol": "openai",
                "free_tier": True,
                "same_upstream_as": None,
                "api_key": "sk-SECRET_KEY",
            },
            "zhipu_glm": {
                "available": True,
                "model": "glm-4.6",
                "base_url": "https://open.bigmodel.cn/api/paas/v4",
                "priority": 2,
                "fail_count": 0,
                "circuit_open": False,
                "rpm": 30,
                "has_multi_keys": False,
                "provider_type": "openai",
                "protocol": "openai",
                "free_tier": True,
                "same_upstream_as": None,
            },
        }

    def routing_health(self) -> dict:
        return {
            "enabled": True,
            "tiers": {
                "deep": ["zhipu_glm", "agnes"],
                "standard": ["zhipu_glm", "agnes"],
                "light": ["zhipu_glm", "agnes"],
            },
            "routes": {"deep": [{"provider": "zhipu_glm", "model": "glm-4.6"}]},
            "budgets_seconds": {"deep": 60.0, "standard": 25.0, "light": 15.0},
            "last_routing": {"tier": "deep", "provider": "agnes"},
        }


@pytest.fixture
def client():
    from web.api import app
    return TestClient(app)


@pytest.fixture(autouse=True)
def _dev_mode(monkeypatch):
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    yield


@pytest.fixture
def _configured(monkeypatch):
    from web.routes import config as config_route

    monkeypatch.setattr(
        "src.core.llm_router.get_llm_router", lambda: _FakeRouter()
    )
    monkeypatch.setattr(
        config_route, "_load_yaml",
        lambda filename: {
            "app": {"name": "QuantFlow"},
            "ai": {"provider": "openai", "model": "gpt-4o", "base_url": ""},
            "tushare": {"token": "abcdefgh12345678"},
        },
    )
    return config_route


def test_ai_runtime_exposes_router_facts(client, _configured):
    resp = client.get("/api/config/settings")
    assert resp.status_code == 200
    body = resp.json()

    runtime = body["ai_runtime"]
    assert runtime["source"] == "llm_router"
    assert runtime["tiers"]["deep"] == ["zhipu_glm", "agnes"]
    assert runtime["budgets_seconds"]["deep"] == 60.0
    assert set(runtime["available_providers"]) == {"agnes", "zhipu_glm"}
    assert {p["name"] for p in runtime["providers"]} == {"agnes", "zhipu_glm"}
    assert "模板默认值" in runtime["note"]


def test_ai_runtime_has_no_secret_fields(client, _configured):
    resp = client.get("/api/config/settings")
    raw = resp.text

    assert "SECRET_BASE_URL" not in raw
    assert "SECRET_KEY" not in raw
    assert "api_key" not in resp.json()["ai_runtime"]
    # health_check 里的 base_url 也不得透出
    for provider in resp.json()["ai_runtime"]["providers"]:
        assert set(provider.keys()) == {"name", "model", "priority", "available", "protocol", "rpm"}
        assert "base_url" not in provider


def test_settings_shape_unchanged(client, _configured):
    """settings 原有结构与敏感字段掩码行为不变（只增不改）。"""
    body = client.get("/api/config/settings").json()

    assert body["settings"]["ai"]["provider"] == "openai"
    assert body["settings"]["ai"]["model"] == "gpt-4o"
    # 既有掩码行为仍在
    assert body["settings"]["tushare"]["token"] == "********"


def test_ai_runtime_is_none_when_router_unavailable(client, monkeypatch):
    """路由器异常时 ai_runtime 为 None（前端静默不渲染），绝不 500。"""
    from web.routes import config as config_route

    def _boom():
        raise RuntimeError("router exploded")

    monkeypatch.setattr("src.core.llm_router.get_llm_router", _boom)
    monkeypatch.setattr(config_route, "_load_yaml", lambda filename: {"app": {"name": "x"}})

    resp = client.get("/api/config/settings")

    assert resp.status_code == 200
    assert resp.json()["ai_runtime"] is None


def test_put_settings_does_not_write_ai_runtime(client, _configured, monkeypatch):
    """PUT 只回写 settings 字段，ai_runtime 不参与落盘。"""
    saved: dict = {}
    from web.routes import config as config_route

    monkeypatch.setattr(
        config_route, "_load_yaml",
        lambda filename: {"app": {"name": "QuantFlow"}},
    )
    monkeypatch.setattr(
        config_route, "_save_yaml", lambda filename, data: saved.update(data)
    )

    resp = client.put(
        "/api/config/settings",
        json={"settings": {"trade_mode": "paper"}},
    )

    assert resp.status_code == 200
    assert saved.get("trade_mode") == "paper"
    assert "ai_runtime" not in saved
