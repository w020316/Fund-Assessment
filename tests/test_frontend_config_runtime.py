"""P1(2026-11-30) 前端设置页的「实际生效 AI 路由」只读区。

背景：`config/settings.yaml` 的 `ai.provider/model/base_url` 只是模板默认值，
真正调用由 `src/core/llm_router.py` 的 Provider 链 + 难度分层决定。后端新增
`GET /api/config/settings` 的 `ai_runtime` 字段暴露真实路由，前端只做**只读展示**。

契约（前端侧）：
1. `data.ai_runtime` 存在 → 渲染只读行（含三档 tier 链、可用 Provider、note）；
2. `data.ai_runtime` 缺失 → 不渲染、不报错（老后端/路由器异常时页面照常可用）；
3. 只读区**绝不能进入 `saveConfig` 的 payload** —— 否则 PUT 回写会把运行时快照
   写进 settings.yaml，把"只读事实"变成"可写配置"。

验证方式：抽真实函数体交给 node 执行，用假 DOM 捕获 `insertAdjacentHTML` 与
PUT 请求体。没有 node 则 skip。
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "web/static/index.html"

NODE = shutil.which("node")


def _extract_block(src: str, signature: str) -> str:
    """按花括号配平截取 `signature` 起的完整片段（字符串/模板串感知）。"""
    start = src.index(signature)
    brace = src.index("{", start)
    depth = 0
    i = brace
    while i < len(src):
        ch = src[i]
        if ch in "'\"":
            quote = ch
            i += 1
            while i < len(src):
                if src[i] == "\\":
                    i += 2
                    continue
                if src[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch == "`":
            i += 1
            while i < len(src):
                if src[i] == "\\":
                    i += 2
                    continue
                if src[i] == "`":
                    i += 1
                    break
                i += 1
            continue
        if ch == "/" and src.startswith("//", i):
            i = src.index("\n", i)
            continue
        if ch == "/" and src.startswith("/*", i):
            i = src.index("*/", i) + 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1
    raise AssertionError(f"{signature} 花括号未配平")


_HARNESS = """
var elements = {};
function fakeEl(id) {
  if (!elements[id]) {
    elements[id] = {
      id: id, textContent: '', innerHTML: '', value: '',
      style: {}, inserted: []
    };
    elements[id].insertAdjacentHTML = function (where, html) {
      this.inserted.push({ where: where, html: html });
    };
  }
  return elements[id];
}
var document = { getElementById: function (id) { return fakeEl(id); } };
var localStorage = {
  getItem: function () { return 'test-token'; },
  setItem: function () {}, removeItem: function () {}
};
function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
    return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
  });
}
function tokenGateHTML() { return '<gate/>'; }
function showToast() {}
var currentConfig = {};
var CONFIG_RESPONSE = __CONFIG__;
var putPayloads = [];
function api(url, opts) {
  if (opts && opts.method === 'PUT') {
    putPayloads.push(JSON.parse(opts.body));
    return Promise.resolve({ settings: {} });
  }
  return Promise.resolve(CONFIG_RESPONSE);
}
__LOAD_SETTINGS__
__SAVE_CONFIG__
(async function () {
  await loadSettings();
  fakeEl('cfg-trade-mode').value = 'live';
  fakeEl('cfg-email').value = 'qa@example.com';
  fakeEl('cfg-wechat').value = 'true';
  fakeEl('cfg-refresh').value = '9';
  await saveConfig();
  console.log(JSON.stringify({
    formInserted: fakeEl('configForm').inserted,
    formHtml: fakeEl('configForm').innerHTML,
    riskHtml: fakeEl('riskParams').innerHTML,
    putPayloads: putPayloads
  }));
})().catch(function (e) { console.error(e && e.stack || e); process.exit(1); });
"""

_AI_RUNTIME = {
    "source": "llm_router",
    "note": "settings.yaml 的 ai.provider/model/base_url 是模板默认值",
    "available_providers": ["agnes", "zhipu_glm"],
    "providers": [
        {"name": "agnes", "model": "agnes-2", "priority": 1,
         "available": True, "protocol": "openai", "rpm": 60},
    ],
    "tiers": {"deep": ["agnes", "zhipu_glm"], "standard": ["zhipu_glm"], "light": ["zhipu_glm"]},
    "budgets_seconds": {"deep": 18, "standard": 12, "light": 8},
}

_SETTINGS = {
    "trade_mode": "simulation",
    "notify_email": "old@example.com",
    "notify_wechat": False,
    "refresh_interval": 5,
}


def _run(config_response: dict) -> dict:
    html = INDEX.read_text(encoding="utf-8")
    script = (
        _HARNESS.replace("__CONFIG__", json.dumps(config_response))
        .replace("__LOAD_SETTINGS__", _extract_block(html, "async function loadSettings() {"))
        .replace("__SAVE_CONFIG__", _extract_block(html, "async function saveConfig() {"))
    )
    proc = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=60, check=False
    )
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端设置页逻辑")
def test_ai_runtime_renders_readonly_block_when_present():
    out = _run({"settings": _SETTINGS, "ai_runtime": _AI_RUNTIME})

    assert len(out["formInserted"]) == 1, "ai_runtime 存在时必须渲染一块只读区"
    block = out["formInserted"][0]
    assert block["where"] == "afterbegin"
    html = block["html"]
    assert "实际生效 AI 路由" in html
    assert "只读" in html
    # 三档 tier 链必须按 deep→standard→light 展示
    assert "deep=agnes→zhipu_glm" in html
    assert "standard=zhipu_glm" in html and "light=zhipu_glm" in html
    assert "agnes" in html and "zhipu_glm" in html
    assert "模板默认值" in html


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端设置页逻辑")
def test_settings_page_works_without_ai_runtime():
    """老后端 / 路由器异常（ai_runtime=None）时不得报错，也不得渲染空块。"""
    out = _run({"settings": _SETTINGS, "ai_runtime": None})

    assert out["formInserted"] == [], "ai_runtime 缺失时不应插入只读区"
    assert "cfg-trade-mode" in out["formHtml"], "表单本身仍必须正常渲染"
    assert "max_position" not in out["formHtml"]


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端设置页逻辑")
def test_ai_runtime_never_enters_save_payload():
    """只读区绝不能进 PUT payload —— 否则会把运行时快照写进 settings.yaml。"""
    out = _run({"settings": _SETTINGS, "ai_runtime": _AI_RUNTIME})

    assert len(out["putPayloads"]) == 1, "应恰好发生一次 PUT"
    payload = out["putPayloads"][0]
    assert "ai_runtime" not in payload, "ai_runtime 被写进 PUT payload，会污染 settings.yaml"
    assert set(payload.keys()) == {"settings"}
    assert set(payload["settings"].keys()) == {
        "trade_mode", "notify_email", "notify_wechat", "refresh_interval"
    }, f"saveConfig payload 多了字段: {sorted(payload['settings'])}"
    # 表单值确实被正确读入（证明测的是真实分支，而不是空 payload）
    assert payload["settings"]["trade_mode"] == "live"
    assert payload["settings"]["notify_wechat"] is True
    assert payload["settings"]["refresh_interval"] == 9
