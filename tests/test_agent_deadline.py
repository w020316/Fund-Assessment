"""P0(2026-11-30) AI 分析 25s 硬 deadline。

背景（线上缺陷）：
- `analyze_stock(mode="deep")` → `_call_llm(task_tier="deep")`，deep 档预算 60s；
- 前置 12 路并行取数 + `search_news()`（15s）都不计入预算；
- 前端 /api/agent/* 只给 30s → 实测 31.5s，用户约一半概率被前端 abort，
  后端仍在跑并继续烧免费额度。

本增量：
- `_call_llm(..., total_timeout=)` 透传给 router.chat；
- `_gather_stock_data(stock_code, deadline=<剩余秒数>)` 透传给 `_parallel_fetch`；
- analyze/quick/multi 增加 `deadline`（**单调时钟绝对时刻**）：剩余 < 3s 不硬调 LLM，
  直接返回 degraded + ANALYZE_TIMEOUT，由路由转 503；
- agent 路由用专用有界池 `_ai_pool` + wait_for(25+2) → 504 ANALYZE_TIMEOUT。

测试全部 monkeypatch，不打网络/不打 LLM。
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.core import ai_service


class _Validator:
    """替代真实 DataValidator：不读网络，固定给健康分。"""

    def validate_analysis_data(self, data):  # noqa: D102 - 测试桩
        return SimpleNamespace(criticals=[], quality_score=90)


def _ok_result(code: str = "600519") -> dict:
    return {"stock_code": code, "action": "HOLD", "confidence": 0.5}


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    from web.routes import agent
    agent._ai_cache.clear()
    agent._decision_history.clear()
    yield
    agent._ai_cache.clear()
    agent._decision_history.clear()


@pytest.fixture
def client():
    from web.api import app
    return TestClient(app)


def _patch_ai(monkeypatch, captured: dict) -> None:
    def _fake_gather(code: str, deadline: float | None = None) -> dict:
        captured["gather_deadline"] = deadline
        return {"quote": {"code": code, "price": 10.0}}

    def _fake_llm(messages, **kwargs) -> str:
        captured["llm_called"] = True
        captured["total_timeout"] = kwargs.get("total_timeout")
        captured["task_tier"] = kwargs.get("task_tier")
        return "{}"

    monkeypatch.setattr(ai_service, "_gather_stock_data", _fake_gather)
    monkeypatch.setattr(ai_service, "search_news", lambda q: [])
    monkeypatch.setattr(ai_service, "_build_analysis_prompt", lambda *a, **k: "prompt")
    monkeypatch.setattr(ai_service, "_call_llm", _fake_llm)
    monkeypatch.setattr(
        ai_service, "_parse_analysis_response",
        lambda text, code: _ok_result(code),
    )
    monkeypatch.setattr(ai_service, "_attach_data_quality", lambda result, data: result)
    monkeypatch.setattr(ai_service, "get_data_validator", lambda: _Validator())


def test_analyze_stock_passes_remaining_budget_to_llm(monkeypatch):
    """剩余预算必须传进 _call_llm(total_timeout=...)，且不超过 25s。"""
    captured: dict = {}
    _patch_ai(monkeypatch, captured)

    deadline = time.monotonic() + 25.0
    result = ai_service.analyze_stock("600519", "deep", deadline=deadline)

    assert result["action"] == "HOLD"
    assert captured["llm_called"] is True
    # 数据聚合拿到的是"剩余秒数"（≤25，>0）
    assert captured["gather_deadline"] is not None
    assert 20.0 <= captured["gather_deadline"] <= 25.0
    # LLM 预算 = 剩余 - 1s 保留值，必须 ≤25 且 >0
    assert captured["total_timeout"] is not None
    assert 20.0 <= captured["total_timeout"] <= 25.0
    assert captured["task_tier"] == "deep"


def test_quick_analysis_honours_deadline(monkeypatch):
    captured: dict = {}
    _patch_ai(monkeypatch, captured)

    ai_service.quick_analysis("600519", deadline=time.monotonic() + 10.0)

    assert captured["total_timeout"] is not None
    assert 5.0 <= captured["total_timeout"] <= 10.0
    assert captured["task_tier"] == "standard"


def test_without_deadline_behaviour_unchanged(monkeypatch):
    """不传 deadline 时：预算参数为 None（沿用档位默认），零回归。"""
    captured: dict = {}
    _patch_ai(monkeypatch, captured)

    ai_service.analyze_stock("600519", "deep")

    assert captured["gather_deadline"] is None
    assert captured["total_timeout"] is None


def test_insufficient_budget_skips_llm_and_marks_timeout(monkeypatch):
    """剩余 < 3s 不得硬调 LLM，直接返回 degraded + ANALYZE_TIMEOUT。"""
    captured: dict = {}
    _patch_ai(monkeypatch, captured)

    result = ai_service.analyze_stock("600519", "deep", deadline=time.monotonic() + 2.0)

    assert captured.get("llm_called") is not True
    assert result["degraded"] is True
    assert result["error_code"] == "ANALYZE_TIMEOUT"
    assert result["degraded_reason"] == "分析预算不足(数据聚合耗时过长)"


def test_analyze_route_returns_504_with_retryable(monkeypatch, client):
    """外层 wait_for 兜底 → 504 ANALYZE_TIMEOUT + retryable=true。"""
    from web.routes import agent

    monkeypatch.setattr(agent, "_AI_DEADLINE_S", 0.1)
    monkeypatch.setattr(agent, "_AI_WAIT_PADDING_S", 0.2)

    def _slow(stock_code: str, mode: str = "deep", *, deadline: float | None = None):
        time.sleep(1.0)
        return _ok_result(stock_code)

    monkeypatch.setattr(agent, "analyze_stock", _slow)

    resp = client.post("/api/agent/analyze", json={"stock_code": "600519"})
    assert resp.status_code == 504
    detail = resp.json()["detail"]
    assert detail["code"] == "ANALYZE_TIMEOUT"
    assert detail["retryable"] is True
    assert detail["deadline_s"] == 0.1


def test_cache_hit_does_not_enter_thread_pool(monkeypatch, client):
    """缓存命中路径先查缓存再进池：同一请求第二次不应再调用分析函数。"""
    from web.routes import agent

    calls = {"n": 0}

    def _fast(stock_code: str, mode: str = "deep", *, deadline: float | None = None):
        calls["n"] += 1
        return _ok_result(stock_code)

    monkeypatch.setattr(agent, "analyze_stock", _fast)

    first = client.post("/api/agent/analyze", json={"stock_code": "600519"})
    second = client.post("/api/agent/analyze", json={"stock_code": "600519"})

    assert first.status_code == 200
    assert second.status_code == 200
    assert calls["n"] == 1


def test_degraded_timeout_result_turns_into_structured_503(monkeypatch, client):
    """ai_service 返回 ANALYZE_TIMEOUT 兜底 → 路由 503（不是 200 + 置信度 0）。"""
    from web.routes import agent

    def _degraded(stock_code: str, mode: str = "deep", *, deadline: float | None = None):
        return {
            "stock_code": stock_code,
            "action": "HOLD",
            "confidence": 0.0,
            "degraded": True,
            "error_code": "ANALYZE_TIMEOUT",
            "degraded_reason": "分析预算不足(数据聚合耗时过长)",
        }

    monkeypatch.setattr(agent, "analyze_stock", _degraded)

    resp = client.post("/api/agent/analyze", json={"stock_code": "600519"})
    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["code"] == "ANALYZE_TIMEOUT"
    assert detail["retryable"] is True


# ──────────────────────────────────────────────
# 专用有界池：绝不允许回退到默认 executor
# ──────────────────────────────────────────────
class _RecordingPool(ThreadPoolExecutor):
    """真实线程池 + 提交计数，用来证明请求确实走了 `_ai_pool`。"""

    def __init__(self) -> None:
        super().__init__(max_workers=1, thread_name_prefix="agent-test")
        self.calls = 0

    def submit(self, fn, *args, **kwargs):  # noqa: D102 - 测试桩
        self.calls += 1
        return super().submit(fn, *args, **kwargs)


def test_ai_pool_is_bounded_and_named():
    """`_ai_pool` 必须是有界、带前缀的专用池（默认 executor 被挂起任务占满会拖慢全站）。"""
    from web.routes import agent

    assert isinstance(agent._ai_pool, ThreadPoolExecutor)
    assert agent._ai_pool._max_workers == agent._AI_POOL_SIZE
    assert agent._AI_POOL_SIZE <= 4, "专用池必须有界，否则失去隔离意义"
    assert agent._ai_pool._thread_name_prefix == "agent"


def test_ai_deadline_constants_match_contract():
    """25s 硬 deadline + 2s 兜底是契约数值（前端 40s 预算据此推导）。"""
    from web.routes import agent

    assert agent._AI_DEADLINE_S == 25.0
    assert agent._AI_WAIT_PADDING_S == 2.0


def test_short_remaining_budget_never_calls_llm_via_route(monkeypatch, client):
    """路由 + ai_service 全链路：预算被聚合吃光时必须是 503「数据聚合耗时过长」，

    不能落到「所有 Provider 调用失败」分支 —— 后者会让用户误以为该重试模型供应商。
    """
    from web.routes import agent

    captured: dict = {}
    _patch_ai(monkeypatch, captured)
    # 聚合耗时 ≈ 整个预算：deadline 只剩 2s，小于 _LLM_MIN_REMAINING_S
    monkeypatch.setattr(
        ai_service, "_gather_stock_data",
        lambda code, deadline=None: {"quote": {"code": code, "price": 10.0}},
    )
    monkeypatch.setattr(agent, "_AI_DEADLINE_S", 2.0)
    monkeypatch.setattr(agent, "_AI_WAIT_PADDING_S", 5.0)

    resp = client.post("/api/agent/analyze", json={"stock_code": "600519"})

    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["code"] == "ANALYZE_TIMEOUT"
    assert "数据聚合耗时过长" in detail["message"], detail["message"]
    assert "Provider" not in detail["message"], "落到了「所有 Provider 调用失败」的错误分支"
    assert captured.get("llm_called") is not True, "预算不足却仍然调了 LLM"



def test_agent_endpoints_run_inside_ai_pool(monkeypatch, client):
    """真实请求必须提交到 `_ai_pool`，而不是循环的默认 executor。"""
    from web.routes import agent

    pool = _RecordingPool()
    monkeypatch.setattr(agent, "_ai_pool", pool)
    monkeypatch.setattr(
        agent, "analyze_stock",
        lambda code, mode="deep", *, deadline=None: _ok_result(code),
    )

    resp = client.post("/api/agent/analyze", json={"stock_code": "600519"})

    assert resp.status_code == 200
    assert pool.calls == 1, "请求没走专用 _ai_pool（可能被改回默认 executor）"


def test_no_run_in_executor_uses_default_executor():
    """静态护栏：web/routes/agent.py 里每个 run_in_executor 的 executor 实参都必须是 _ai_pool。

    `loop.run_in_executor(None, fn)` 等价于用默认 executor —— 本项目曾因默认池
    被挂起任务占满而拖慢全站，这里用 AST 守住，防止有人"顺手"改回去。
    """
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "web/routes/agent.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run_in_executor"
    ]
    assert calls, "agent.py 里应存在 run_in_executor 调用（否则本护栏失效）"
    for node in calls:
        assert node.args, f"第 {node.lineno} 行 run_in_executor 缺少 executor 实参"
        first = node.args[0]
        assert isinstance(first, ast.Name) and first.id == "_ai_pool", (
            f"第 {node.lineno} 行 run_in_executor 没用专用 _ai_pool: {ast.dump(first)[:80]}"
        )

