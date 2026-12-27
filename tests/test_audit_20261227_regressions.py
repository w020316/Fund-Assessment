"""2026-12-27 全量体验测试（线上 d48aced）P0/P1/P2 回归契约测试。

覆盖：
- P0-01 withLoading() 透传返回值（node 真实执行：返回值严格相等 / 同步抛错不卡按钮 / 无按钮仍执行）；
- P0-02 侧栏悬浮菜单：浮层紧贴侧栏（不再 +6px 间隙）+ 关闭延迟 + 移入浮层取消关闭；
- P1-01 stage6 六处「接口无响应」改为区分鉴权并渲染 tokenGateHTML；
- P1-02 三页映射 + hash 同步（映射表 20 键由 test_frontend_shell_contract.py 钉住）；
- P1-03/P1-04/P2-03 错误卡跨页清理、api() throwOnError、401 只读自动加载静默、422 中文文案；
- P1-06 命令面板空查询回退全部页面；
- P2-01 未配令牌保存按钮禁用 + 空值保护；P2-02 三处输入 maxlength；
- P3-01 三个独立页 favicon。
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "web/static/index.html"
SHELL_JS = ROOT / "web/static/js/qf-shell.js"
CMDK_JS = ROOT / "web/static/js/qf-cmdk.js"
STAGE6_JS = ROOT / "web/static/js/stage6-portfolio.js"
EVOLUTION_JS = ROOT / "web/static/js/evolution.js"
STANDALONE = ["factor-research.html", "ma-optimizer.html", "stock-compare.html"]

NODE = shutil.which("node")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _brace_block(text: str, signature: str) -> str:
    """截取以 signature（含结尾的 `{`）开头的完整函数体。"""
    start = text.index(signature)
    brace = start + len(signature) - 1
    assert text[brace] == "{", f"signature 必须以 {{ 结尾: {signature}"
    depth = 0
    for i in range(brace, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise AssertionError(f"{signature} 花括号未配平")


# ─────────────────────────────── P0-01 withLoading ───────────────────────────────


def _with_loading_source() -> str:
    return _brace_block(_read(INDEX), "function withLoading(btn, asyncFn) {")


def test_with_loading_passes_through_return_value_static():
    src = _with_loading_source()
    assert "return res;" in src, "withLoading 必须把 asyncFn 的结果原样返回（P0-01）"
    assert "Promise.resolve().then(asyncFn)" in src, "同步抛错也必须进入 finally 恢复按钮"


def test_three_p0_call_sites_still_await_with_loading():
    html = _read(INDEX)
    # 三处调用方仍以 `await withLoading(...)` 取返回值（修复点在 withLoading 一处）
    assert "const resp = btn ? await withLoading(btn, run) : await run();" in html  # _postJournal
    assert "const resp = await withLoading(btn, () => api('/api/review/three_question'" in html  # runGate
    assert "const resp = trigger ? await withLoading(trigger, run) : await run();" in html  # runDispatch


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行 withLoading")
def test_with_loading_returns_identical_result_and_recovers_button():
    src = _with_loading_source()
    script = r"""
const _loadingButtons = new WeakSet();
""" + src + r"""
function makeBtn() {
  const classes = new Set(['btn-primary']);
  return {
    innerHTML: '原始文案',
    disabled: false,
    style: {},
    classList: {
      contains: (c) => classes.has(c),
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
    },
    addEventListener: () => {},
  };
}
(async () => {
  const out = {};
  const payload = { data: { passed: true } };
  const btn = makeBtn();
  const res = await withLoading(btn, async () => payload);
  out.identical = res === payload;
  out.restored = btn.innerHTML === '原始文案' && btn.disabled === false;

  // 同步抛错：异常向上抛，按钮必须恢复（不永久停在「处理中」）
  const btn2 = makeBtn();
  let threw = false;
  try { await withLoading(btn2, () => { throw new Error('sync boom'); }); } catch (e) { threw = true; }
  out.syncThrowPropagates = threw;
  out.syncThrowRestored = btn2.innerHTML === '原始文案' && btn2.disabled === false;

  // 无按钮：仍然执行回调并返回结果
  out.noBtn = (await withLoading(null, () => 42)) === 42;

  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
"""
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 0, f"node 执行失败: {proc.stderr}"
    got = json.loads(proc.stdout.strip())
    assert got["identical"] is True, "withLoading 必须原样返回 asyncFn 的结果（P0-01 根因）"
    assert got["restored"] is True, "finally 必须恢复按钮文案与 disabled 态"
    assert got["syncThrowPropagates"] is True
    assert got["syncThrowRestored"] is True
    assert got["noBtn"] is True


# ─────────────────────────────── P0-02 flyout ───────────────────────────────


def test_flyout_has_no_gap_and_closes_with_delay():
    js = _read(SHELL_JS)
    assert "r.right + 6" not in js, "浮层与侧栏之间不得再留 6px 空隙（鼠标跨过时空隙即关闭）"
    assert "var left = r.right;" in js
    assert "FLYOUT_CLOSE_DELAY_MS" in js, "mouseleave 必须延迟关闭（hover intent）"
    assert "flyoutEl.addEventListener('mouseenter', function () { cancelFlyoutClose(); });" in js
    assert "sidebar.addEventListener('mouseleave', function () {\n      /* 浮层还没真正出现" in js


# ─────────────────────────────── P1-01 stage6 ───────────────────────────────


def test_stage6_no_longer_reports_401_as_no_response():
    js = _read(STAGE6_JS)
    assert "if (!data) throw new Error('接口无响应');" not in js, "不得再把 401 统一写成「接口无响应」"
    assert js.count("gateIfNoToken(") >= 8, "六处 + 再平衡配置都要走鉴权引导"
    assert "tokenGateHTML(what" in js
    assert "接口无响应或上游不可用" in js


# ─────────────────────────────── P1-02 hash 同步 ───────────────────────────────


def test_page_wrappers_sync_hash_and_clear_error_card():
    html = _read(INDEX)
    assert "function qfSetPageHash(name)" in html
    assert "qfSetPageHash(name);" in html  # switchPage 末尾
    stage6 = _read(STAGE6_JS)
    assert "qfSetPageHash(name)" in stage6
    assert "hideApiError()" in stage6
    evo = _read(EVOLUTION_JS)
    assert "qfSetPageHash(EVO_PAGE)" in evo
    assert "hideApiError()" in evo
    assert "页面「${h}」不存在，已返回工作台" in html, "非法 hash 需要提示并规范化"


# ─────────────────────────────── P1-03/04 / P2-03 api() ───────────────────────────────


def test_switch_page_clears_global_error_card():
    html = _read(INDEX)
    block = _brace_block(html, "function switchPage(name) {")
    assert "hideApiError()" in block, "切页必须清除上一页的全局错误卡（P1-03）"


def test_api_supports_throw_on_error_and_silences_expected_paths():
    html = _read(INDEX)
    block = _brace_block(html, "async function api(url, options={}) {")
    assert "options.throwOnError === true" in block
    assert "if (throwOnError)" in block
    assert "if (e.status === 401 && isGet && !adminToken)" in block, "未配令牌的只读自动加载 401 不得弹阻断卡"
    assert "const logFn = isAbort ? (console.debug || console.log) : console.error;" in block
    assert "function _humanizeValidationDetail(" in html
    # 检索页必须走 throwOnError，否则 catch 仍是死代码
    assert "api('/api/market/search?q=' + encodeURIComponent(q), { throwOnError: true })" in html


def test_friendly_api_error_handles_422_and_non_trading_day():
    html = _read(INDEX)
    block = _brace_block(html, "function _friendlyApiError(status, err) {")
    assert "status === 422" in block
    assert "err.nonTradingDay" in block
    assert "err.retryAfter" in block


# ─────────────────────────────── P1-06 cmdk ───────────────────────────────


def test_cmdk_empty_query_falls_back_to_all_pages():
    js = _read(CMDK_JS)
    assert "return navPages();" in js, "空查询无最近记录时必须回退全部页面"
    assert "没有匹配的页面或标的，试试输入 6 位股票代码" not in js
    assert "按 / 仅看页面" in js


# ─────────────────────────────── P2-01 / P2-02 / P3-01 ───────────────────────────────


def test_config_save_buttons_disabled_without_token_and_null_guarded():
    html = _read(INDEX)
    assert 'id="saveConfigBtn"' in html and 'id="saveRiskParamsBtn"' in html
    assert "setSaveEnabled(false);" in html
    save_cfg = _brace_block(html, "async function saveConfig() {")
    assert "if (!modeEl || !emailEl || !wechatEl || !refreshEl)" in save_cfg
    save_risk = _brace_block(html, "async function saveRiskParams() {")
    assert "if (!maxPosEl || !stopLossEl || !takeProfitEl)" in save_risk


def test_inputs_have_maxlength_matching_backend_contract():
    html = _read(INDEX)
    assert 'id="stockSearchInput" maxlength="50"' in html
    assert 'id="dispatchQuery" maxlength="200"' in html
    assert 'id="newsSearchInput" maxlength="500"' in html


@pytest.mark.parametrize("name", STANDALONE)
def test_standalone_pages_have_favicon(name):
    html = _read(ROOT / "web/static" / name)
    assert 'rel="icon"' in html, f"{name} 缺 favicon（P3-01）"


# ─────────────────────────────── P1-05 health state ───────────────────────────────


def test_frontend_health_three_state():
    html = _read(INDEX)
    assert "function _healthStateOf(data)" in html
    assert "function _applyConnState(data)" in html
    assert "refreshConnState();" in html
    assert ".status-dot.degraded" in html
