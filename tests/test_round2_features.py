"""2026-12-27 第二轮补齐回归：P2/P3/C 剩余体验项 + 缺失功能入口 + 后端 M-01/M-03/M-05。

静态契约 + node 执行超时映射；动态行为由 .tmp/verify_audit_fixes.py 做本地浏览器复验。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "web/static"
INDEX = STATIC / "index.html"
EXTRA = STATIC / "js/extra-tools.js"
PRED = STATIC / "js/prediction.js"
VER = STATIC / "js/version-modal.js"
SNAV = STATIC / "js/standalone-nav.js"
THEME = STATIC / "css/theme.css"
STANDALONE = ["factor-research.html", "ma-optimizer.html", "stock-compare.html"]

NODE = shutil.which("node")


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


# ───────────────────── P2-05 超时分档与重试 ─────────────────────


@pytest.mark.skipif(NODE is None, reason="需要 node")
def test_slow_endpoints_have_dedicated_timeouts():
    html = _read(INDEX)
    start = html.index("const API_TIMEOUT_MS = (url) => {")
    brace = html.index("{", start)
    depth = 0
    for i in range(brace, len(html)):
        if html[i] == "{":
            depth += 1
        elif html[i] == "}":
            depth -= 1
            if depth == 0:
                src = html[start:i + 1] + ";"
                break
    urls = [
        "/api/market/heatmap",
        "/api/market/search?q=000001",
        "/api/market/status",
        "/api/market/ddx_streak",
        "/api/market/research_reports",
        "/api/market/northbound",
        "/api/prediction/accuracy/weekly",
    ]
    script = src + "\nconsole.log(JSON.stringify(" + json.dumps(urls) + ".map(API_TIMEOUT_MS)));"
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout.strip())
    assert got == [30000, 25000, 20000, 25000, 25000, 20000, 25000], got


def test_api_retries_get_on_timeout_but_not_post():
    html = _read(INDEX)
    block = html[html.index("async function api(url, options={}) {"):]
    block = block[:block.index("\nfunction hideApiErrorIfSame")]
    assert "if (timedOut && isGet && !options._retried && !options.noRetry)" in block
    assert "_timeoutMs: Math.round(API_TIMEOUT_MS(url) * 1.5)" in block
    assert "冷启动" in html  # 超时文案区分冷启动


# ───────────────────── P2-06 / C-12 日志分区 ─────────────────────


def test_journal_has_inline_token_gate_and_partition_label():
    html = _read(INDEX)
    assert "tokenGateHTML('交易日志（服务端）'" in html
    assert "服务端存储 · 需管理员 Token（与本页上方「复盘笔记」仅存本机互不影响）" in html
    # loadJournal 在无令牌时不再发请求
    block = html[html.index("async loadJournal() {"):]
    block = block[:block.index("const resp = await api('/api/review/journal?limit=100');")]
    assert "localStorage.getItem('admin_token')" in block


# ───────────────────── P3-02 版本弹窗 ─────────────────────


def test_version_modal_marks_seen_on_close_and_supports_skip():
    js = _read(VER)
    assert "SKIP_KEY = 'qf_skip_version'" in js
    open_block = js[js.index("async function open()"):js.index("async function autoCheck()")]
    assert "markSeen(" not in open_block, "打开弹窗时不得立即置已读（P3-02）"
    assert "readSkip() === version" in js
    assert "versionSkipBtn" in js
    assert "aria-modal" in _read(INDEX)


def test_custom_confirm_has_dialog_semantics():
    html = _read(INDEX)
    block = html[html.index("function customConfirm(title, message) {"):]
    block = block[:block.index("function debounceFundSearch")]
    assert "setAttribute('role', 'dialog')" in block
    assert "setAttribute('aria-modal', 'true')" in block


# ───────────────────── P3-03 主题与字号 ─────────────────────


def test_theme_and_fontsize_settings():
    html = _read(INDEX)
    assert "/static/css/theme.css" in html
    assert 'id="themeSelect"' in html and 'id="fontSizeSelect"' in html
    assert "function applyAppearance(theme, fontSize, persist)" in html
    assert "localStorage.getItem('qf_theme')" in html
    css = _read(THEME)
    assert 'html[data-theme="light"]' in css
    assert 'html[data-fontsize="large"]' in css
    assert "--qf-bg-void" in css and "--color-up" in css


# ───────────────────── P3-04 / C-09 状态总览 ─────────────────────


def test_health_panel_has_capability_overview():
    html = _read(INDEX)
    assert "function _renderCapabilityOverview(data)" in html
    assert "数据与能力状态总览" in html
    for key in ("Tavily", "TinyFish", "TTAPI", "READONLY_TOKENS"):
        assert key in html


# ───────────────────── C-05 / C-13 ─────────────────────


def test_wizard_failure_has_token_gate_and_modal_semantics():
    wiz = _read(STATIC / "js/wizard.js")
    assert "tokenGateHTML('持仓补录'" in wiz
    html = _read(INDEX)
    for mid in ("holdingsModal", "uploadModal", "multiAgentModal"):
        m = re.search(r'<div id="%s"[^>]*>' % mid, html)
        assert m and 'role="dialog"' in m.group(0) and 'aria-modal="true"' in m.group(0)


# ───────────────────── M-03 前端快照提示 ─────────────────────


def test_frontend_handles_scan_snapshot_meta():
    html = _read(INDEX)
    assert "X-Scan-Snapshot-Date" in html and "X-Scan-Snapshot-Stale" in html
    assert "_scanMeta" in html
    assert "最近交易日" in html and "scanSnapshotNote" in html


# ───────────────────── M-04 预测闭环入口 ─────────────────────


def test_prediction_admin_actions_wired():
    js = _read(PRED)
    for ep in ("/api/prediction/predictions/generate", "/api/prediction/recommendations/generate",
               "/api/prediction/verify", "/api/prediction/export"):
        assert ep in js, f"prediction.js 未接入 {ep}"
    for fn in ("generatePrediction", "generateRecommendations", "verifyToday", "exportDb"):
        assert fn in js
    html = _read(INDEX)
    assert "PredictionPage.generateRecommendations(this)" in html
    assert "predAdminBar" in js


# ───────────────────── 17 条未接入端点 ─────────────────────


def test_extra_tools_wires_previously_unwired_endpoints():
    js = _read(EXTRA)
    for ep in ("/api/monitor/capital_flow", "/api/market/news", "/api/fund/realtime",
               "/api/market/fund_history", "/api/agent/multi_analyze", "/api/health/llm",
               "/api/health/llm/probe", "/api/portfolio/webhook/scan",
               "/api/agent/fund_analyze_steps", "/api/agent/skills/categories", "/api/trade/history"):
        assert ep in js, f"extra-tools.js 未接入 {ep}"
    assert "extra-tools.js" in _read(INDEX)


def test_api_supports_custom_headers_for_scan_key():
    html = _read(INDEX)
    block = html[html.index("async function api(url, options={}) {"):]
    block = block[:block.index("\nfunction hideApiErrorIfSame")]
    assert "options.headers" in block and "X-Api-Key" in _read(EXTRA)


# ───────────────────── M-07 独立页统一导航 ─────────────────────


@pytest.mark.parametrize("name", STANDALONE)
def test_standalone_pages_share_nav_and_theme(name):
    html = _read(STATIC / name)
    assert "standalone-nav.js" in html
    assert "theme.css" in html


def test_standalone_nav_script_contract():
    js = _read(SNAV)
    assert "/api/health" in js
    assert "/static/index.html#" in js
    assert "aria-label" in js
