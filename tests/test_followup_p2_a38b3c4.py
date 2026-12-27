"""a38b3c4 回归后剩余 P2 / 配置一致性修复的契约测试（2026-12-27）。

覆盖：
- Q-11：/api/health 的 status/liveness/degraded/state 口径一致（后端调用见
  test_health_three_state.py，此处钉住前端单一真源 _healthStateOf）；
- Q-14：复盘页分阶段进度容器与 5 段并行状态渲染；
- Q-26：健康页与 LLM 路由卡片区分「已配置（未实探）」与「已实探可用」；
- 配置一致性：settings.app.version 与部署 commit 的语义分离。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "web/static/index.html"
EXTRA_TOOLS = ROOT / "web/static/js/extra-tools.js"
SETTINGS_YAML = ROOT / "config/settings.yaml"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_q14_review_staged_progress_dom_and_stages():
    src = _read(INDEX)
    assert 'id="reviewProgress"' in src, "复盘页必须有分阶段进度容器"
    assert 'role="status"' in src and 'aria-live="polite"' in src
    for label in ("盘面总览", "情绪周期", "首板梯队", "交易日志", "大盘研判"):
        assert label in src
    assert "_renderReviewProgress" in src and "_stopReviewProgress" in src
    # 并行发出，不增加 2~4s 总耗时；完成后逐段刷新状态
    assert "await Promise.all(stages.map(" in src
    assert "setInterval(() => this._renderReviewProgress" in src


def test_q26_health_page_does_not_call_configured_providers_available():
    src = _read(INDEX)
    assert "ai_availability_basis" in src
    assert "ai_verified_providers" in src
    assert "已配置 Provider（尚未实探，连通性未验证）" in src
    assert "已实探可用 Provider" in src


def test_q26_llm_route_card_distinguishes_probe_from_config():
    src = _read(EXTRA_TOOLS)
    assert "verified_available_providers" in src
    assert "已配置 Provider（未实探，连通性未验证）" in src
    assert "已实探可用 Provider" in src


def test_q11_frontend_uses_state_as_single_source_of_truth():
    src = _read(INDEX)
    block = src[src.index("function _healthStateOf(data)"):src.index("function _applyConnState(data)")]
    assert "if (data.state === 'up' || data.state === 'degraded' || data.state === 'down') return data.state;" in block


def test_settings_version_semantic_vs_deploy_commit():
    src = _read(SETTINGS_YAML)
    assert 'version: "1.0"' in src
    assert "语义化应用版本（非部署 commit）" in src
