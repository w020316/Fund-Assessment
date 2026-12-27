"""P1(2026-11-30) /api/health 真实数据源探测。

背景（线上缺陷）：
- `checks.data_source` / `akshare` 只反映 `import akshare` 是否成功；
- 三个扫描端点在 503 SCAN_DATA_UNAVAILABLE 时 health 仍报 `akshare:true`
  —— 健康页与真实取数能力脱节。

本增量：
- `_probe_data_sources()` 并行探测东财（生产会话 push2 stock/get）与腾讯（qt.gtimg.cn），
  各 2s 超时、总守卫 3s、60s TTL 缓存；
- `/api/health` 增加 `data_sources` 与 `runtime_sources`（运行期断源摘要）；
- `degraded` 与三态 `state` 对齐（Q-11）：`state != "up"` 即为 true，
  `status` 仍恒 "ok" 仅表示进程存活；
- `checks` 键仍严格等于 {"data_source","ai"}（有既有契约测试锁定）。

2026-11-30 线上复验补正（本文件重点护栏）：
东财探针原先自己裸发 `requests.get('.../api/qt/ulist.np/get')`，没有生产会话的
Chrome UA + Referer，被上游按 HTTP 502 拒绝 —— 把"其实可用"的东财误报成不可用。
现在探针**委托** `src.core.data_source_v2.probe_eastmoney_available()`，与生产
`_check_em_available()` 共用 `_EM_SESSION` / `/api/qt/stock/get?fields=f12,f43`。
因此测试也改为按真实网络边界打桩：
- 东财：替换 `data_source_v2.probe_eastmoney_available`（或 `_EM_SESSION.get`）；
- 腾讯：替换 `requests.get`。
全程不发真实网络。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

_EM_URL_KEY = "eastmoney"
_EM_PROD_URL = "https://push2.eastmoney.com/api/qt/stock/get"


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self) -> dict:
        return self._payload


# 东财生产端的真实形态：/api/qt/stock/get?secid=1.000001&fields=f12,f43
_EM_PROD_PAYLOAD = {"rc": 0, "data": {"f12": "000001", "f43": 3210.55}}


def _fake_em_probe(eastmoney_ok: bool):
    """替换 data_source_v2.probe_eastmoney_available 的返回（不打网络）。"""

    def _probe(timeout: float = 2.0) -> dict:
        if not eastmoney_ok:
            return {"ok": False, "latency_ms": 2, "error": "ConnectionError"}
        return {"ok": True, "latency_ms": 5, "error": None}

    return _probe


def _fake_tencent_get(tencent_ok: bool):
    """只承接腾讯请求的 requests.get 替身；东财不该再走裸 requests.get。"""

    def _get(url: str, **kwargs):
        assert _EM_URL_KEY not in url, (
            "东财探针不得再使用裸 requests.get —— 缺生产会话 UA/Referer 会被上游 502 拒绝"
        )
        if not tencent_ok:
            return _FakeResponse(text="forbidden")
        return _FakeResponse(text='v_sh000001="1~上证指数~000001~3200.00~3210.00~3190.00";')

    return _get


def _install_upstreams(monkeypatch, eastmoney_ok: bool, tencent_ok: bool) -> None:
    """同时钉住两条上游的网络边界（东财=生产会话函数，腾讯=requests.get）。"""
    from src.core import data_source_v2

    monkeypatch.setattr(data_source_v2, "probe_eastmoney_available", _fake_em_probe(eastmoney_ok))
    monkeypatch.setattr("requests.get", _fake_tencent_get(tencent_ok))


@pytest.fixture
def client():
    from web.api import app
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_probe_cache(monkeypatch):
    """探测结果 60s TTL 与运行期断源记录都是模块级状态，用例间必须清零。

    Q-11 后 degraded 与 state 严格对齐，若其它用例残留 data_health 断源记录，
    本文件的 `degraded is False` 断言会被跨文件污染，故一并 reset。
    """
    from src.core import data_health
    from web import api
    data_health.reset()
    monkeypatch.setattr(api, "_probe_payload", None)
    monkeypatch.setattr(api, "_probe_at", 0.0)
    yield
    data_health.reset()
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
    _install_upstreams(monkeypatch, True, True)

    body = client.get("/api/health").json()

    assert body["data_sources"]["status"] == "ok"
    assert body["data_sources"]["sources"]["eastmoney"]["ok"] is True
    assert body["data_sources"]["sources"]["eastmoney"]["error"] is None
    assert body["data_sources"]["sources"]["tencent"]["ok"] is True
    assert body["data_sources"]["cached"] is False
    assert body["degraded"] is False
    # 契约：checks 键仍严格等于两项
    assert set(body["checks"].keys()) == {"data_source", "ai"}


def test_one_upstream_down_is_partial_and_degraded(monkeypatch, client):
    """单路挂：data_sources.status=partial，state=degraded，degraded 与之对齐（Q-11）。"""
    _ready(monkeypatch)
    _install_upstreams(monkeypatch, True, False)

    body = client.get("/api/health").json()

    assert body["data_sources"]["status"] == "partial"
    assert body["data_sources"]["sources"]["tencent"]["ok"] is False
    assert body["state"] == "degraded"
    assert body["degraded"] is True
    assert body["status"] == "ok"


def test_eastmoney_down_alone_still_partial(monkeypatch, client):
    """反向单路：只有东财挂时同样是 partial，state/degraded 同步降级。"""
    _ready(monkeypatch)
    _install_upstreams(monkeypatch, False, True)

    body = client.get("/api/health").json()

    assert body["data_sources"]["status"] == "partial"
    assert body["data_sources"]["sources"]["eastmoney"]["ok"] is False
    assert body["data_sources"]["sources"]["eastmoney"]["error"] == "ConnectionError"
    assert body["state"] == "degraded"
    assert body["degraded"] is True


def test_both_upstreams_down_marks_degraded(monkeypatch, client):
    _ready(monkeypatch)
    _install_upstreams(monkeypatch, False, False)

    body = client.get("/api/health").json()

    assert body["data_sources"]["status"] == "unavailable"
    assert body["degraded"] is True
    assert body["status"] == "ok"  # 存活探针恒 200/ok（Render 依赖）


def test_probe_result_is_cached_within_ttl(monkeypatch, client):
    _ready(monkeypatch)
    _install_upstreams(monkeypatch, True, True)

    first = client.get("/api/health").json()["data_sources"]
    second = client.get("/api/health").json()["data_sources"]

    assert first["cached"] is False
    assert second["cached"] is True
    assert second["probed_at"] == first["probed_at"]


def test_runtime_sources_summary_shape(monkeypatch, client):
    _ready(monkeypatch)
    _install_upstreams(monkeypatch, True, True)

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
    from src.core import data_source_v2
    from web import api

    def _boom(*args, **kwargs):
        raise ValueError("network exploded")

    monkeypatch.setattr(data_source_v2._EM_SESSION, "get", _boom)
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
# 东财探针"必须走生产会话/生产端点"（本轮线上 502 缺陷的直接护栏）
# ──────────────────────────────────────────────


def test_health_eastmoney_probe_uses_production_session(monkeypatch, client):
    """health 的东财探针必须复用生产的 `_EM_SESSION` 与生产端点。

    这是本轮线上缺陷（裸 requests.get → 上游 502 → 东财被误报不可用）的回归护栏：
    断言被调用的是 `/api/qt/stock/get` 且参数为 `secid=1.000001&fields=f12,f43`。
    """
    _ready(monkeypatch)
    from src.core import data_source_v2

    calls: list[tuple[str, dict]] = []

    def _session_get(url, **kwargs):
        calls.append((url, kwargs))
        return _FakeResponse(payload=_EM_PROD_PAYLOAD)

    monkeypatch.setattr(data_source_v2._EM_SESSION, "get", _session_get)
    # 腾讯仍走 requests.get；若东财还偷偷用裸 requests.get，这个替身会直接断言失败
    monkeypatch.setattr("requests.get", _fake_tencent_get(True))

    body = client.get("/api/health").json()

    assert body["data_sources"]["sources"]["eastmoney"]["ok"] is True
    assert len(calls) == 1, f"东财探针请求次数异常: {calls}"
    url, kwargs = calls[0]
    assert url == _EM_PROD_URL, f"东财探针端点必须与生产一致，实际 {url}"
    assert kwargs["params"] == {"secid": "1.000001", "fields": "f12,f43"}
    assert kwargs["timeout"] == 2.0, "探针超时必须是 health 契约里的 2s"


def test_eastmoney_probe_does_not_touch_production_availability_cache(monkeypatch):
    """探针只读网络，不写 `_EM_AVAILABLE` / `_EM_LAST_CHECK`。

    写缓存会让 health 采样"顺手"改写生产降级状态（health 每 60s 一次，
    与 em_get 的限流预约无关，一旦互相影响就是两个子系统耦合的隐患）。
    """
    from src.core import data_source_v2

    monkeypatch.setattr(data_source_v2, "_EM_AVAILABLE", False)
    monkeypatch.setattr(data_source_v2, "_EM_LAST_CHECK", 123.0)
    monkeypatch.setattr(
        data_source_v2._EM_SESSION,
        "get",
        lambda url, **kwargs: _FakeResponse(payload=_EM_PROD_PAYLOAD),
    )

    result = data_source_v2.probe_eastmoney_available(timeout=2.0)

    assert result["ok"] is True
    assert result["error"] is None
    assert isinstance(result["latency_ms"], int)
    assert data_source_v2._EM_AVAILABLE is False, "probe 不得写 _EM_AVAILABLE"
    assert data_source_v2._EM_LAST_CHECK == 123.0, "probe 不得写 _EM_LAST_CHECK"


def test_probe_eastmoney_available_reports_http_error(monkeypatch):
    """线上缺陷原样复现：上游按 502 拒绝时报 `HTTP 502`，而不是抛异常。"""
    from src.core import data_source_v2

    monkeypatch.setattr(
        data_source_v2._EM_SESSION,
        "get",
        lambda url, **kwargs: _FakeResponse(status_code=502),
    )

    result = data_source_v2.probe_eastmoney_available(timeout=2.0)

    assert result["ok"] is False
    assert result["error"] == "HTTP 502"
    assert isinstance(result["latency_ms"], int)


def test_probe_eastmoney_available_reports_empty_data(monkeypatch):
    """200 + `data:{}`（只带 f12 时上游的真实返回）必须判失败。"""
    from src.core import data_source_v2

    monkeypatch.setattr(
        data_source_v2._EM_SESSION,
        "get",
        lambda url, **kwargs: _FakeResponse(payload={"rc": 0, "data": {}}),
    )

    result = data_source_v2.probe_eastmoney_available(timeout=2.0)

    assert result["ok"] is False
    assert result["error"] == "empty data"


def test_probe_eastmoney_available_swallows_network_errors(monkeypatch):
    """网络异常只折算成 error 类型名，绝不向上抛。"""
    from src.core import data_source_v2

    def _boom(*args, **kwargs):
        raise ConnectionError("tunnel down")

    monkeypatch.setattr(data_source_v2._EM_SESSION, "get", _boom)

    result = data_source_v2.probe_eastmoney_available(timeout=0.5)

    assert result["ok"] is False
    assert result["error"] == "ConnectionError"
    assert isinstance(result["latency_ms"], int)
    assert set(result.keys()) == {"ok", "latency_ms", "error"}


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
    _install_upstreams(monkeypatch, True, True)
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
    from src.core import data_source_v2

    def _boom(*args, **kwargs):
        raise OSError("no net")

    # 连网络栈都拿不到（模拟依赖缺失/网络栈异常）：两条上游同时炸
    monkeypatch.setattr(data_source_v2._EM_SESSION, "get", _boom)
    monkeypatch.setattr("requests.get", _boom)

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
