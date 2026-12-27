"""2026-12-27 线上上游漂移自愈回归测试（LLM 模型改名/限流、东财 502 备用探针）。

全部离线：用 monkeypatch 替换 requests.post/get 与 _EM_SESSION.get，不打真实网络。
"""
from __future__ import annotations

import os
from unittest.mock import MagicMock

import pytest
import requests

import src.core.llm_router as llm_mod
from src.core import data_source_v2 as ds2
from src.core.llm_router import LLMProvider, LLMRouter, LLMResponse, ProviderType

_LLM_ENV_VARS = [
    "TTAPI_API_KEY", "AGNES_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "OLLAMA_BASE_URL",
    "ZHIPU_API_KEY", "ZHIPU_API_KEYS", "SILICONFLOW_API_KEY", "SILICONFLOW_API_KEYS",
    "SPARK_API_KEY", "SPARK_API_KEYS", "DASHSCOPE_API_KEY", "DASHSCOPE_API_KEYS",
    "QIANFAN_API_KEY", "QIANFAN_API_KEYS", "GROQ_API_KEY", "GROQ_API_KEYS",
    "CEREBRAS_API_KEY", "CEREBRAS_API_KEYS", "OPENROUTER_API_KEY", "OPENROUTER_API_KEYS",
    "DEEPSEEK_API_KEY", "DEEPSEEK_API_KEYS", "CF_ACCOUNT_ID", "CF_API_TOKEN",
    "LY77625_API_KEY", "LY77625_BASE_URL", "LY77625_MODEL", "ZHIPU_MODEL_FALLBACK",
]


@pytest.fixture(autouse=True)
def _clean_llm_env(monkeypatch):
    for key in _LLM_ENV_VARS:
        monkeypatch.delenv(key, raising=False)


def _error_response(status_code: int, url: str = "https://example.com") -> MagicMock:
    """requests.post 默认不抛异常；返回带 status_code 的响应对象，由 raise_for_status 抛错。"""
    resp = MagicMock()
    resp.status_code = status_code
    resp.url = url
    resp.raise_for_status.side_effect = requests.HTTPError(f"{status_code} Client Error")
    return resp


def _ok_response(payload: dict) -> MagicMock:
    m = MagicMock()
    m.status_code = 200
    m.json.return_value = payload
    return m


class TestZhipu429ModelFallback:
    def test_429_switches_to_fallback_model_and_caches(self, monkeypatch):
        router = LLMRouter()
        provider = LLMProvider(
            name="zhipu_glm", provider_type=ProviderType.OPENAI,
            base_url="https://open.bigmodel.cn/api/paas/v4", api_key="k",
            model="glm-4.7-flash", priority=-1,
        )
        calls = []

        def fake_post(url, headers=None, json=None, timeout=None):
            calls.append(json["model"])
            if json["model"] == "glm-4.7-flash":
                return _error_response(429, url)
            return _ok_response({"choices": [{"message": {"content": "pong"}}]})

        monkeypatch.setattr(llm_mod.requests, "post", fake_post)
        res = router._call_provider(provider, [{"role": "user", "content": "ping"}])
        assert res.content == "pong"
        assert res.model == "glm-4.5-flash"
        assert calls == ["glm-4.7-flash", "glm-4.5-flash"]
        # 后续调用直接用缓存模型，不再吃一次 429
        res2 = router._call_provider(provider, [{"role": "user", "content": "ping2"}])
        assert res2.model == "glm-4.5-flash"
        assert calls == ["glm-4.7-flash", "glm-4.5-flash", "glm-4.5-flash"]


class TestGemini404ModelDiscovery:
    def test_404_discovers_same_family_model_and_caches(self, monkeypatch):
        router = LLMRouter()
        provider = LLMProvider(
            name="ly77625", provider_type=ProviderType.GEMINI,
            base_url="https://ly.77625.xyz/v1beta", api_key="k",
            model="gemini-3.8-flash", priority=95,
        )
        calls = []

        def fake_post(url, json=None, timeout=None, headers=None):
            calls.append(url)
            if "models/gemini-3.8-flash:" in url:
                return _error_response(404, url)
            return _ok_response({"candidates": [{"content": {"parts": [{"text": "pong"}]}}]})

        def fake_get(url, timeout=None, headers=None):
            assert url.endswith("/models")
            return _ok_response({"models": [
                {"name": "models/0z-deepseek-v4.1-flash"},
                {"name": "models/抗截断-gemini-3.8-flash"},
            ]})

        monkeypatch.setattr(llm_mod.requests, "post", fake_post)
        monkeypatch.setattr(llm_mod.requests, "get", fake_get)
        res = router._call_provider(provider, [{"role": "user", "content": "ping"}])
        assert res.content == "pong"
        assert res.model == "抗截断-gemini-3.8-flash"
        assert len(calls) == 2
        assert "抗截断-gemini-3.8-flash" in calls[1]
        # 后续调用直接使用发现到的模型
        res2 = router._call_provider(provider, [{"role": "user", "content": "ping2"}])
        assert res2.model == "抗截断-gemini-3.8-flash"
        assert len(calls) == 3

    def test_404_discovery_failure_reraises_original_404(self, monkeypatch):
        router = LLMRouter()
        provider = LLMProvider(
            name="ly77625", provider_type=ProviderType.GEMINI,
            base_url="https://ly.77625.xyz/v1beta", api_key="k",
            model="missing-model", priority=95,
        )
        monkeypatch.setattr(
            llm_mod.requests, "post",
            lambda *a, **kw: _error_response(404, "https://x"),
        )
        monkeypatch.setattr(
            llm_mod.requests, "get",
            lambda *a, **kw: (_ for _ in ()).throw(requests.ConnectionError("down")),
        )
        with pytest.raises(requests.HTTPError):
            router._call_provider(provider, [{"role": "user", "content": "ping"}])


class TestEastMoneyUlistFallback:
    def test_fallback_helper_validates_f2(self, monkeypatch):
        monkeypatch.setattr(
            ds2._EM_SESSION, "get",
            lambda *a, **kw: _ok_response({"data": {"diff": [{"f12": "000001", "f2": 3557.74}]}}),
        )
        assert ds2._probe_em_ulist_fallback() is True
        monkeypatch.setattr(
            ds2._EM_SESSION, "get",
            lambda *a, **kw: _ok_response({"data": {"diff": [{"f12": "000001", "f2": 0.0}]}}),
        )
        assert ds2._probe_em_ulist_fallback() is False

    def test_health_probe_falls_back_when_stock_get_502(self, monkeypatch):
        # 主端点返回非 200 的响应对象（不是异常）
        def fake_get_resp(url, **kwargs):
            if "ulist.np/get" in url:
                return _ok_response({"data": {"diff": [{"f12": "000001", "f2": 3557.74}]}})
            r = MagicMock()
            r.status_code = 502
            return r

        monkeypatch.setattr(ds2._EM_SESSION, "get", fake_get_resp)
        out = ds2.probe_eastmoney_available(timeout=3)
        assert out["ok"] is True
        assert out["error"] is None
