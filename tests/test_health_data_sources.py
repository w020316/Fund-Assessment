"""P1(2026-11-30) /api/health 真实数据源探测。

背景（线上缺陷）：
- `checks.data_source` / `akshare` 只反映 `import akshare` 是否成功；
- 三个扫描端点在 503 SCAN_DATA_UNAVAILABLE 时 health 仍报 `akshare:true`
  —— 健康页与真实取数能力脱节。

本增量：
- `_probe_data_sources()` 并行探测东财（push2 ulist）与腾讯（qt.gtimg.cn），
  各 2s 超时、总守卫 3s、60s TTL 缓存；
- `/api/health` 增加 `data_sources` 与 `runtime_sources`（运行期断源摘要）；
- `degraded` 只在"两个核心上游全挂"时为 true（单路抖动不噪音化整站）；
- `checks` 键仍严格等于 {"data_source","ai"}（有既有契约测试锁定）。

测试只 monkeypatch requests.get，不发真实网络。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

_EM_URL_KEY = "eastmoney"
_TX_URL_KEY = "gtimg"


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self) -> dict:
        return self._payload


def _fake_get(eastmoney_ok: bool, tencent_ok: bool):
    def _get(url: str, **kwargs):
        if _EM_URL_KEY in url:
            if not eastmoney_ok:
                raise RuntimeError("eastmoney unreachable")
            return _FakeResponse(payload={"data": {"diff": [{"f2": 3200.0, "f3": 0.5}]}})
        # 腾讯
        if not tencent_ok:
            return _FakeResponse(text="forbidden")
        return _FakeResponse(text='v_sh000001="1~上证指数~000001~3200.00~3210.00~3190.00";')

    return _get


@pytest.fixture
def client():
    from web.api import app
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_probe_cache(monkeypatch):
    """探测结果 60s TTL 是模块级状态，用例间必须清零，否则互相污染。"""
    from web import api
    monkeypatch.setattr(api, "_probe_payload", None)
    monkeypatch.setattr(api, "_probe_at", 0.0)
    yield
    monkeypatch.setattr(api, "_probe_payload", None)
    monkeypatch.setattr(api, "_probe_at", 0.0)


def _ready(monkeypatch) -> None:
    """把"进程侧能力"置为就绪，避免环境变量差异影响 degraded 断言的定位。

    这里必须同时钉住 AI 侧：`has_ai` 依赖 key/Provider，测试环境不确定；
    本文件只验证"数据源探测"对 degraded 的影响。
    """
    from web import api

    monkeypatch.setattr(api, "_HAS_AKSHARE", True)
    monkeypatch.setattr(api, "_HAS_CORE", True)
    monkeypatch.setattr(
        "src.core.ai_service._check_api_keys",
        lambda: {"ttapi": True, "agnes": True, "tavily": True, "tinyfish": True},
    )


def test_both_upstreams_ok(monkeypatch, client):
    _ready(monkeypatch)
    monkeypatch.setattr("requests.get", _fake_get(True, True))

    body = client.get("/api/health").json()

    assert body["data_sources"]["status"] == "ok"
    assert body["data_sources"]["sources"]["eastmoney"]["ok"] is True
    assert body["data_sources"]["sources"]["tencent"]["ok"] is True
    assert body["data_sources"]["cached"] is False
    assert body["degraded"] is False
    # 契约：checks 键仍严格等于两项
    assert set(body["checks"].keys()) == {"data_source", "ai"}


def test_one_upstream_down_is_partial_not_degraded(monkeypatch, client):
    _ready(monkeypatch)
    monkeypatch.setattr("requests.get", _fake_get(True, False))

    body = client.get("/api/health").json()

    assert body["data_sources"]["status"] == "partial"
    assert body["data_sources"]["sources"]["tencent"]["ok"] is False
    # 单路挂只在 data_sources 体现，不把整站标成 degraded（避免抖动噪音）
    assert body["degraded"] is False


def test_both_upstreams_down_marks_degraded(monkeypatch, client):
    _ready(monkeypatch)
    monkeypatch.setattr("requests.get", _fake_get(False, False))

    body = client.get("/api/health").json()

    assert body["data_sources"]["status"] == "unavailable"
    assert body["degraded"] is True
    assert body["status"] == "ok"  # 存活探针恒 200/ok（Render 依赖）


def test_probe_result_is_cached_within_ttl(monkeypatch, client):
    _ready(monkeypatch)
    monkeypatch.setattr("requests.get", _fake_get(True, True))

    first = client.get("/api/health").json()["data_sources"]
    second = client.get("/api/health").json()["data_sources"]

    assert first["cached"] is False
    assert second["cached"] is True
    assert second["probed_at"] == first["probed_at"]


def test_runtime_sources_summary_shape(monkeypatch, client):
    _ready(monkeypatch)
    monkeypatch.setattr("requests.get", _fake_get(True, True))

    from src.core import data_health

    data_health.reset()
    try:
        data_health.record_failure("index_realtime", "boom")
        body = client.get("/api/health").json()
        runtime = body["runtime_sources"]
        assert set(runtime.keys()) == {"tracked", "down", "degraded", "unknown"}
        assert isinstance(runtime["tracked"], int)
        assert isinstance(runtime["down"], list)
        assert "index_realtime" in runtime["down"]
    finally:
        data_health.reset()


def test_probe_swallows_exceptions_and_reports_error(monkeypatch):
    """探针自身的异常绝不能冒泡成 500，只记 error 字段。"""
    from web import api

    def _boom(*args, **kwargs):
        raise ValueError("network exploded")

    monkeypatch.setattr("requests.get", _boom)
    payload = api._probe_data_sources()

    assert payload["status"] == "unavailable"
    assert payload["sources"]["eastmoney"]["error"] == "ValueError"
    assert payload["sources"]["tencent"]["error"] == "ValueError"


def test_tencent_probe_requires_payload_segments(monkeypatch):
    """腾讯探针判据：必须含 v_sh000001 且 `~` 分段 ≥ 6，否则判失败。"""
    from web import api

    monkeypatch.setattr(
        "requests.get",
        lambda url, **kwargs: _FakeResponse(text='v_sh000001="1~上证";'),
    )
    assert api._probe_tencent()["ok"] is False

    monkeypatch.setattr(
        "requests.get",
        lambda url, **kwargs: _FakeResponse(text='v_sh000001="1~2~3~4~5~6";'),
    )
    assert api._probe_tencent()["ok"] is True


# ──────────────────────────────────────────────
# 契约护栏：探活参数 / 不泄露密钥 / 探测异常不致 500
# ──────────────────────────────────────────────
_SENTINEL_KEY = "sk-QA-SENTINEL-DO-NOT-LEAK-1234567890"


def test_probe_budget_constants_match_contract():
    """/api/health 是高频探活入口：60s 缓存、各 2s 超时、总守卫 3s 都是硬约束。

    放宽任何一项都会让健康检查本身变成新的故障点（每次请求打两次上游）。
    """
    from web import api

    assert api._PROBE_TTL_S == 60.0, "探测结果必须缓存 60s"
    assert api._PROBE_TIMEOUT_S == 2.0, "单个上游探测超时必须 2s"
    assert api._PROBE_TOTAL_GUARD_S == 3.0, "总守卫必须 3s"


def test_health_never_leaks_api_key(monkeypatch, client):
    """响应只能有 key 的**布尔状态**，绝不能回显 key 本身。

    用一次性哨兵值当 API key：只要它出现在响应文本里就是泄露。
    """
    _ready(monkeypatch)
    monkeypatch.setattr("requests.get", _fake_get(True, True))
    for env in ("TTA_API_KEY", "TTAPI_API_KEY", "TAVILY_API_KEY", "TINYFISH_API_KEY", "AGNES_API_KEY"):
        monkeypatch.setenv(env, _SENTINEL_KEY)

    resp = client.get("/api/health")

    assert resp.status_code == 200
    assert _SENTINEL_KEY not in resp.text, "/api/health 把 API key 回显给客户端了"
    body = resp.json()
    # key 状态只以布尔出现
    assert set(body["checks"].keys()) == {"data_source", "ai"}
    assert all(isinstance(v, bool) for v in body["checks"].values())


def test_health_returns_200_when_probe_framework_blows_up(monkeypatch, client):
    """探活框架自身异常也必须降级为 data_sources 失败，而不是 500。"""
    _ready(monkeypatch)
    # 连 requests 模块都拿不到（模拟依赖缺失/网络栈异常）
    monkeypatch.setattr("requests.get", lambda *a, **k: (_ for _ in ()).throw(OSError("no net")))

    resp = client.get("/api/health")

    assert resp.status_code == 200, "探活失败被冒泡成 500 —— 健康检查自己成了故障点"
    body = resp.json()
    assert body["data_sources"]["status"] == "unavailable"
    # 结构必须齐全，前端才能渲染（不能因为异常就少字段）
    for name in ("eastmoney", "tencent"):
        info = body["data_sources"]["sources"][name]
        assert set(info.keys()) == {"ok", "latency_ms", "error"}
        assert info["ok"] is False
        assert isinstance(info["error"], str) and info["error"]
    assert "probed_at" in body["data_sources"]
    assert set(body["runtime_sources"].keys()) == {"tracked", "down", "degraded", "unknown"}

