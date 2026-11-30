"""P0(2026-11-30) 前端"部分就绪(partial)"渲染契约。

背景（线上缺陷）：复盘看板冷启动时 akshare 抓 5 个涨停/炸板/跌停池可达数十秒，
后端新增 20s 聚合 deadline 后会**提前返回**已就绪的部分，未赶上的池放进
`missing_sections`，而它们的 `limit_up_count` / `broken_count` 等计数仍是 **0**。

前端若照旧 `?? 0` 渲染，用户会看到"今天 0 家涨停" —— 这是把"还没算出来"
读成"真的没有"，比报错更危险。契约：

1. `web/static/index.html` 的 `ReviewDesk.loadBoard`：
   - `missing_sections` 里的池一律渲染 `—`（绝不渲染 0），梯队显示"聚合中"；
   - 且**只调度一次** 10s 重试（partial 持续时不能无限重试把上游打满）。
2. `web/static/js/workbench.js` 的 `renderBreadth` / `renderLadder` 同理。

验证方式：把真实函数体从源码里按花括号配平抽出来，交给 node 执行，
用假 DOM 捕获渲染结果。**不是**源码子串断言 —— 把 `0` 改成注释里的 `—` 也过不了。
没有 node 则 skip。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "web/static/index.html"
WB_JS = ROOT / "web/static/js/workbench.js"

NODE = shutil.which("node")


# ──────────────────────────────────────────────
# 源码抽取：花括号配平（字符串/模板串/注释感知）
# ──────────────────────────────────────────────
def _skip_quoted(src: str, i: int) -> int:
    """i 指向引号，返回闭引号之后的下标（处理反斜杠转义）。"""
    quote = src[i]
    i += 1
    while i < len(src):
        if src[i] == "\\":
            i += 2
            continue
        if src[i] == quote:
            return i + 1
        i += 1
    raise AssertionError("字符串未闭合")


def _skip_template(src: str, i: int) -> int:
    """i 指向反引号，返回闭反引号之后的下标（处理 ``${...}`` 嵌套）。"""
    i += 1
    while i < len(src):
        if src[i] == "\\":
            i += 2
            continue
        if src[i] == "`":
            return i + 1
        if src[i] == "$" and i + 1 < len(src) and src[i + 1] == "{":
            i = _skip_braced_expr(src, i + 1)
            continue
        i += 1
    raise AssertionError("模板字符串未闭合")


def _skip_braced_expr(src: str, i: int) -> int:
    """i 指向 ``{``，返回与之配平的 ``}`` 之后的下标。"""
    depth = 0
    while i < len(src):
        ch = src[i]
        if ch in "'\"":
            i = _skip_quoted(src, i)
            continue
        if ch == "`":
            i = _skip_template(src, i)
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
                return i + 1
        i += 1
    raise AssertionError("花括号未配平")


def _extract_block(src: str, signature: str) -> str:
    """抽出自 `signature` 起、到配平 `}` 为止的完整片段。"""
    start = src.index(signature)
    brace = src.index("{", start)
    return src[start:_skip_braced_expr(src, brace)]


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=60, check=False
    )
    assert proc.returncode == 0, f"node 执行失败:\nSTDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ──────────────────────────────────────────────
# index.html: ReviewDesk.loadBoard
# ──────────────────────────────────────────────
_DOM_STUB = """
var elements = {};
function fakeEl(id) {
  if (!elements[id]) elements[id] = { id: id, textContent: '', innerHTML: '', style: {} };
  return elements[id];
}
var document = {
  hidden: false,
  getElementById: function (id) { return fakeEl(id); }
};
var window = {};
var scheduledDelays = [];
function setTimeout(fn, ms) { scheduledDelays.push(ms); return scheduledDelays.length; }
function clearTimeout() {}
function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
    return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
  });
}
function loadReviewDiscipline() {}
var BOARD = __BOARD__;
function api() { return Promise.resolve({ data: BOARD }); }
var ReviewDesk = {
  _partialRetryScheduled: false,
  _partialRetryTimer: null,
  _partialRetryCount: 0,
  _PARTIAL_RETRY_MAX: __PARTIAL_RETRY_MAX__,
  _tint: function () { return '#000'; },
  loadNote: function () {},
  _renderPartialHint: { __RENDER_PARTIAL_HINT__ }._renderPartialHint,
  loadBoard: { __LOAD_BOARD__ }.loadBoard
};
(async function () {
  await ReviewDesk.loadBoard(false);
  await ReviewDesk.loadBoard(false);   /* 第二次：验证重试仍只调度一次 */
  await ReviewDesk.loadBoard(false);
  console.log(JSON.stringify({
    limitCount: fakeEl('reviewLimitCount').textContent,
    limitSub: fakeEl('reviewLimitSub').textContent,
    brokenRate: fakeEl('reviewBrokenRate').textContent,
    brokenSub: fakeEl('reviewBrokenSub').textContent,
    compareHtml: fakeEl('reviewCompare').innerHTML,
    ladderHtml: fakeEl('reviewLadder').innerHTML,
    hintDisplay: fakeEl('reviewPartialHint').style.display,
    hintText: fakeEl('reviewPartialHint').textContent,
    scheduledDelays: scheduledDelays
  }));
})().catch(function (e) { console.error(e && e.stack || e); process.exit(1); });
"""


def _partial_retry_max(html: str) -> int:
    """从源码取 `ReviewDesk` 上的 `_PARTIAL_RETRY_MAX` 字面值。

    不在这里写死 3：上限是生产契约的一部分，测试必须跟着源码走，
    否则源码把上限改成 0（等于关掉自动重试）测试还会"通过"。
    """
    match = re.search(r"_PARTIAL_RETRY_MAX\s*:\s*(\d+)", html)
    assert match is not None, "index.html 的 ReviewDesk 缺少 _PARTIAL_RETRY_MAX: <int>"
    return int(match.group(1))


def _render_board(monkeypatch_board: dict) -> dict:
    html = INDEX.read_text(encoding="utf-8")
    script = (
        _DOM_STUB.replace("__BOARD__", json.dumps(monkeypatch_board))
        .replace("__PARTIAL_RETRY_MAX__", str(_partial_retry_max(html)))
        .replace("__RENDER_PARTIAL_HINT__", _extract_block(html, "_renderPartialHint(d) {"))
        .replace("__LOAD_BOARD__", _extract_block(html, "async loadBoard(force = false) {"))
    )
    return _run_node(script)


# ──────────────────────────────────────────────
# index.html: 自动重试次数上限（定时器真的会被触发的那条路径）
# ──────────────────────────────────────────────
# 上一个 stub 的 setTimeout 只记录不执行，覆盖不到"定时器触发 → 又是 partial →
# 再排一次"的循环。这里让 setTimeout 把回调存进队列，测试手动逐个触发，
# 从而真实复现"用户停在复盘页、partial 持续"的场景。
_RETRY_LOOP_STUB = """
var elements = {};
function fakeEl(id) {
  if (!elements[id]) elements[id] = { id: id, textContent: '', innerHTML: '', style: {} };
  return elements[id];
}
var document = {
  hidden: false,
  getElementById: function (id) { return fakeEl(id); }
};
var window = {};
var scheduledDelays = [];
var pending = [];
function setTimeout(fn, ms) { scheduledDelays.push(ms); pending.push(fn); return pending.length; }
function clearTimeout() {}
function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
    return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
  });
}
function loadReviewDiscipline() {}
var BOARD = __BOARD__;
function api() { return Promise.resolve({ data: BOARD }); }
var ReviewDesk = {
  _partialRetryScheduled: false,
  _partialRetryTimer: null,
  _partialRetryCount: 0,
  _PARTIAL_RETRY_MAX: __PARTIAL_RETRY_MAX__,
  _tint: function () { return '#000'; },
  loadNote: function () {},
  _renderPartialHint: { __RENDER_PARTIAL_HINT__ }._renderPartialHint,
  loadBoard: { __LOAD_BOARD__ }.loadBoard
};
/* 手动触发队首定时器，并把 loadBoard 的微任务链抽干（api() 立即 resolve）。 */
async function fireNext() {
  if (!pending.length) return false;
  var fn = pending.shift();
  fn();
  for (var i = 0; i < 30; i++) { await Promise.resolve(); }
  return true;
}
(async function () {
  await ReviewDesk.loadBoard(false);
  var firstText = fakeEl('reviewPartialHint').textContent;
  var fired = 0;
  var guard = 10;
  while (fired < guard) {
    if (!(await fireNext())) break;
    fired++;
  }
  var exhaustedText = fakeEl('reviewPartialHint').textContent;
  var afterExhaustDelays = scheduledDelays.slice();
  /* 用户手动刷新：额度归零 → 文案回到"自动刷新"，并重新排一次 */
  await ReviewDesk.loadBoard(true);
  var afterForceText = fakeEl('reviewPartialHint').textContent;
  console.log(JSON.stringify({
    firstText: firstText,
    fired: fired,
    exhaustedText: exhaustedText,
    afterExhaustDelays: afterExhaustDelays,
    afterForceText: afterForceText,
    afterForceDelays: scheduledDelays.slice()
  }));
})().catch(function (e) { console.error(e && e.stack || e); process.exit(1); });
"""


def _render_board_with_firing_timers() -> dict:
    html = INDEX.read_text(encoding="utf-8")
    script = (
        _RETRY_LOOP_STUB.replace("__BOARD__", json.dumps(_PARTIAL_BOARD))
        .replace("__PARTIAL_RETRY_MAX__", str(_partial_retry_max(html)))
        .replace("__RENDER_PARTIAL_HINT__", _extract_block(html, "_renderPartialHint(d) {"))
        .replace("__LOAD_BOARD__", _extract_block(html, "async loadBoard(force = false) {"))
    )
    return _run_node(script)


_PARTIAL_BOARD = {
    "date": "2026-11-30",
    "available": True,
    "data_quality": "partial",
    "partial": True,
    "warming": True,
    "missing_sections": ["limit_up_pool", "broken_pool"],
    "temperature": {"score": 55.5, "level": "偏冷", "breakdown": {}},
    "market": {"rise_ratio": 0.6, "rise_count": 3000, "fall_count": 1500,
               "flat_count": 200, "counts_available": True},
    # 后端提前返回时这些计数是 0 —— 前端必须显示 "—" 而不是 0
    "limit": {
        "limit_up_count": 0, "limit_down_count": 0, "broken_count": 0,
        "broken_rate_pct": 0.0, "max_streak": 0, "ladder": {},
    },
    "yesterday": {"limit_up_count": 0, "broken_rate_pct": 0.0, "max_streak": 0, "limit_up_delta": 0},
    "tonight": {}, "review": {},
}

_FULL_BOARD = {
    "date": "2026-11-30",
    "available": True,
    "data_quality": "normal",
    "partial": False,
    "warming": False,
    "missing_sections": [],
    "temperature": {"score": 72.0, "level": "偏热", "breakdown": {}},
    "market": {"rise_ratio": 0.7, "rise_count": 3500, "fall_count": 1200,
               "flat_count": 200, "counts_available": True},
    "limit": {
        "limit_up_count": 42, "limit_down_count": 5, "broken_count": 12,
        "broken_rate_pct": 22.2, "max_streak": 4,
        "ladder": {"首板": 30, "2板": 8, "3板": 3, "4板+": 1},
    },
    "yesterday": {"limit_up_count": 38, "broken_rate_pct": 18.0, "max_streak": 3, "limit_up_delta": 4},
    "tonight": {}, "review": {},
}


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端渲染函数")
def test_partial_board_renders_dash_not_zero():
    """missing_sections 里的池必须渲染 "—"，绝不能把 0 当真实家数展示。"""
    out = _render_board(_PARTIAL_BOARD)

    assert out["limitCount"].startswith("—"), (
        f"涨停池缺失却渲染成 {out['limitCount']!r} —— 用户会读成「今天 0 家涨停」"
    )
    assert "涨停 — 家" in out["limitSub"], out["limitSub"]
    assert "(聚合中)" in out["limitSub"], "缺失池必须在副标题标注聚合中"
    # 炸板率依赖 涨停池 + 炸板池，两者都缺失 → 算不出来，只能是 "—"
    assert out["brokenRate"] == "—", f"炸板率应为 '—'，实得 {out['brokenRate']!r}"
    assert "炸板 — 家" in out["brokenSub"], out["brokenSub"]
    # 梯队不能显示「今日无涨停梯队」，要显示聚合中
    assert "聚合中" in out["ladderHtml"], out["ladderHtml"]
    assert "今日无涨停梯队" not in out["ladderHtml"]
    # 昨日池缺失时 delta 无意义，不能拿 0 当基准算出 "+0"
    assert "今日 —" in out["compareHtml"], out["compareHtml"]


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端渲染函数")
def test_partial_board_schedules_exactly_one_retry():
    """partial 持续时只能调度一次 10s 重试（连调三次 loadBoard 也只排一个）。"""
    out = _render_board(_PARTIAL_BOARD)

    assert out["hintDisplay"] == "block", "partial 时必须显示「仍在聚合」提示"
    assert "涨停池" in out["hintText"], out["hintText"]
    assert "10 秒后自动刷新" in out["hintText"], out["hintText"]
    assert out["scheduledDelays"] == [10000], (
        f"应只调度一次 10s 重试，实得 {out['scheduledDelays']} —— 多次调度会把上游打满"
    )


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端渲染函数")
def test_full_board_renders_real_numbers_and_no_retry():
    """完整板（partial=false）：正常渲染真实家数，且不排重试、不显示提示。"""
    out = _render_board(_FULL_BOARD)

    assert out["limitCount"] == "42 / 5", out["limitCount"]
    assert "涨停 42 家" in out["limitSub"], out["limitSub"]
    assert "(聚合中)" not in out["limitSub"]
    assert out["brokenRate"] == "22.2%", out["brokenRate"]
    assert "炸板 12 家" in out["brokenSub"], out["brokenSub"]
    assert "首板" in out["ladderHtml"] and "30" in out["ladderHtml"]
    assert out["hintDisplay"] == "none", "完整板不应显示「仍在聚合」提示"
    assert out["scheduledDelays"] == [], "完整板不应调度重试"


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端渲染函数")
def test_partial_retry_is_capped_and_then_asks_for_manual_refresh():
    """定时器触发后仍是 partial：最多排 `_PARTIAL_RETRY_MAX`(3) 次，之后停手。

    缺陷原状：定时器一触发就把 flag 复位并 loadBoard，新响应仍是 partial →
    再排一个 10s 定时器 → 用户停在复盘页时每 10s 打一次**全量聚合**
    （后端 partial 缓存 TTL 只有 10s，几乎每轮都真跑 5 个 akshare 池）。
    """
    html = INDEX.read_text(encoding="utf-8")
    max_retries = _partial_retry_max(html)
    assert max_retries == 3, f"自动重试上限应为 3 次（约 30s），实得 {max_retries}"

    out = _render_board_with_firing_timers()

    # 只有上限次自动重试被排出来；循环终止而不是无限重排
    assert out["afterExhaustDelays"] == [10000] * max_retries, (
        f"自动重试应被封顶在 {max_retries} 次，实得 {out['afterExhaustDelays']}"
    )
    assert out["fired"] == max_retries, (
        f"定时器应恰好被触发 {max_retries} 次后停手，实得 {out['fired']}"
    )
    # 额度用尽后不能再承诺自动刷新，必须让用户手动介入
    assert "请手动刷新" in out["exhaustedText"], out["exhaustedText"]
    assert "10 秒后自动刷新" not in out["exhaustedText"], out["exhaustedText"]
    # 首次提示语保持原样（已有用例 test_partial_board_schedules_exactly_one_retry 依赖）
    assert "10 秒后自动刷新" in out["firstText"], out["firstText"]

    # 手动刷新是用户主动行为 → 重新获得额度，文案回到"自动刷新"
    assert "10 秒后自动刷新" in out["afterForceText"], out["afterForceText"]
    assert len(out["afterForceDelays"]) == max_retries + 1, (
        f"手动刷新后应重新排 1 次重试，实得 {out['afterForceDelays']}"
    )


# ──────────────────────────────────────────────
# workbench.js: renderBreadth / renderLadder
# ──────────────────────────────────────────────
_WB_HARNESS = """
var elements = {};
function fakeEl(id) {
  if (!elements[id]) elements[id] = { id: id, textContent: '', innerHTML: '', style: {} };
  return elements[id];
}
function $id(id) { return fakeEl(id); }
function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
    return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
  });
}
__HELPERS__
var BOARD = __BOARD__;
__RENDER__
console.log(JSON.stringify({
  breadth: fakeEl('wbBreadth').innerHTML,
  ladder: fakeEl('wbLadderBody').innerHTML,
  ladderMeta: fakeEl('wbLadderMeta').textContent
}));
"""


def _render_workbench(board: dict, render_call: str) -> dict:
    js = WB_JS.read_text(encoding="utf-8")
    refresh_ms = _js_int_const(js, "REFRESH_MS")
    helpers = "\n".join([
        f"var REFRESH_MS = {refresh_ms};",
        _extract_block(js, "var REVIEW_SECTION_LABELS = {"),
        _extract_block(js, "function missingSections(board) {"),
        _extract_block(js, "function sectionMissing(board, key) {"),
        _extract_block(js, "function esc(s) {"),
        _extract_block(js, "function isNum(v) {"),
        _extract_block(js, "function num(v, d) {"),
        _extract_block(js, "function renderBreadth(board) {"),
        _extract_block(js, "function renderLadder(board) {"),
    ])
    script = (
        _WB_HARNESS.replace("__HELPERS__", helpers)
        .replace("__BOARD__", json.dumps(board))
        .replace("__RENDER__", render_call)
    )
    return _run_node(script)


def _js_int_const(src: str, name: str) -> int:
    """从源码取 `var NAME = <int>;` 的字面值。"""
    match = re.search(rf"^\s*var\s+{name}\s*=\s*(\d+)\s*;", src, re.MULTILINE)
    assert match is not None, f"workbench.js 缺少 var {name} = <int>;"
    return int(match.group(1))



@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端渲染函数")
def test_workbench_partial_pools_show_pending_not_zero():
    """工作台涨跌分布 / 涨停梯队：缺失池显示"聚合中"，不得渲染成 0 家。"""
    out = _render_workbench(
        _PARTIAL_BOARD,
        "renderBreadth(BOARD); renderLadder(BOARD);",
    )

    assert "聚合中" in out["breadth"], out["breadth"]
    assert "涨停 <b>聚合中</b>" in out["breadth"], out["breadth"]
    assert "涨停 <b>0</b>" not in out["breadth"], "缺失的涨停池被渲染成 0 家"
    assert "聚合中" in out["ladder"], out["ladder"]
    assert "今日无涨停梯队" not in out["ladder"]
    assert "聚合中" in out["ladderMeta"], out["ladderMeta"]


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端渲染函数")
def test_workbench_full_board_shows_real_numbers():
    """完整板：工作台必须显示真实家数与梯队，不能被"聚合中"劫持。"""
    out = _render_workbench(_FULL_BOARD, "renderBreadth(BOARD); renderLadder(BOARD);")

    assert "涨停 <b>42</b>" in out["breadth"], out["breadth"]
    assert "跌停 <b>5</b>" in out["breadth"], out["breadth"]
    assert "聚合中" not in out["breadth"]
    assert "首板" in out["ladder"], out["ladder"]
    assert "封板率" in out["ladderMeta"], out["ladderMeta"]


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端渲染函数")
def test_workbench_helpers_used_by_partial_path_exist():
    """partial 分支用到的辅助函数必须真实存在（`esc` 缺失会让渲染静默变空）。"""
    js = WB_JS.read_text(encoding="utf-8")

    for sig in (
        "function esc(s) {",
        "function isNum(v) {",
        "function missingSections(board) {",
        "function sectionMissing(board, key) {",
        "var REVIEW_SECTION_LABELS = {",
    ):
        assert sig in js, f"workbench.js 缺少 partial 渲染所需的 {sig}"
    # esc 必须真的转义，而不是恒返回空串（否则页面会变成一片空白）
    out = _render_workbench(
        {**_PARTIAL_BOARD, "limit": {**_PARTIAL_BOARD["limit"], "limit_down_count": 7}},
        "renderBreadth(BOARD);",
    )
    assert "跌停 <b>7</b>" in out["breadth"], out["breadth"]


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端渲染函数")
def test_workbench_ladder_copy_does_not_promise_a_retry_that_never_happens():
    """文案不得承诺工作台不存在的 10s 重试。

    工作台只有 REFRESH_MS(60s) 定时刷新，没有 10s 重试。此前文案写「10 秒后自动
    重试」，会让用户盯着一个不会发生的重试。文案必须与实际刷新节奏一致：
    要么不提具体秒数，要么写的就是 REFRESH_MS。
    """
    js = WB_JS.read_text(encoding="utf-8")
    refresh_s = _js_int_const(js, "REFRESH_MS") // 1000

    out = _render_workbench(_PARTIAL_BOARD, "renderLadder(BOARD);")

    assert "10 秒后自动重试" not in out["ladder"], (
        f"工作台没有 10s 重试，文案却在承诺: {out['ladder']}"
    )
    assert f"{refresh_s} 秒" in out["ladder"], (
        f"文案应与真实刷新节奏({refresh_s}s)一致: {out['ladder']}"
    )

