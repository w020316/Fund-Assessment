"""C-05(2026-11-17):前端超时映射必须覆盖 diversification。

根因: `/api/portfolio/diversification` 未进 `API_TIMEOUT_MS` 分档, 落到默认 15s。
该端点逐只基金拉历史净值(信号量并发), 与 `/api/portfolio/risk` 同源同量级 ——
后者早已显式给 30s。持仓 ≥3 只时前端先 abort 报"网络错误", 后端仍在跑,
用户重试反而叠加上游压力。

验证方式(刻意不用"源码子串断言"):把 `API_TIMEOUT_MS` 函数体原样抽出来交给
node 执行, 用真实入参断言返回值。没有 node 则 skip(汇总里会报是否跳过)。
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

NODE = shutil.which("node")
SIGNATURE = "const API_TIMEOUT_MS = (url) => {"


def _api_timeout_source() -> str:
    """按花括号配平截取 `API_TIMEOUT_MS` 的完整定义(含 const 前缀)。"""
    text = INDEX.read_text(encoding="utf-8")
    start = text.index(SIGNATURE)
    brace = text.index("{", start)
    depth = 0
    for i in range(brace, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1] + ";"
    raise AssertionError("API_TIMEOUT_MS 花括号未配平")


def _timeouts(urls: list[str]) -> list[int]:
    script = (
        _api_timeout_source()
        + "\nconsole.log(JSON.stringify(" + json.dumps(urls) + ".map(API_TIMEOUT_MS)));"
    )
    proc = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=30, check=False
    )
    assert proc.returncode == 0, f"node 执行失败: {proc.stderr}"
    return json.loads(proc.stdout.strip())


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端超时映射")
def test_diversification_gets_thirty_seconds():
    """diversification 必须命中 30000 分支, 而不是默认 15000。"""
    got = _timeouts(["/api/portfolio/diversification?window=1y"])

    assert got[0] == 30000, "diversification 落回默认 15s → 持仓多只时前端先 abort"


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端超时映射")
def test_other_slow_endpoints_unchanged():
    """回归保护: risk / attribution 仍是 30s, 扫描仍是 25s, 普通行情仍 15s。"""
    got = _timeouts([
        "/api/portfolio/risk?window=1y",
        "/api/portfolio/attribution?period=mtd",
        "/api/strategy/scan/limit_up",
        "/api/market/index_realtime?_t=1",
    ])

    assert got == [30000, 30000, 25000, 15000]


# ──────────────────────────────────────────────
# P0(2026-11-30)：/api/agent/* 与 /api/review/board 的前端预算必须 40s
# ──────────────────────────────────────────────
# 线上缺陷：后端 deep 档 LLM 预算 60s + 12 路数据聚合，实测 31.5s，而前端只有 30s
# → 约一半请求被 abort（后端仍在跑，白烧额度）。修复后：
#   后端 /api/agent/* 硬 deadline 25s + 2s 兜底；
#   后端 /api/review/board 聚合 deadline 20s + 2s 兜底；
#   前端两者都给 40s，留出网络/渲染余量。
# 这里仍用"抽真实函数体交给 node 执行"的方式断言，而不是源码子串匹配 ——
# 否则把 return 40000 改成注释里写 40000 也能过。

_WB_JS = ROOT / "web/static/js/workbench.js"


def _extract(js: str, signature: str) -> str:
    """按花括号配平截取 `signature` 起的完整函数（含签名）。"""
    start = js.index(signature)
    brace = js.index("{", start)
    depth = 0
    for i in range(brace, len(js)):
        ch = js[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return js[start:i + 1]
    raise AssertionError(f"{signature} 花括号未配平")


def _workbench_timeouts(urls: list[str]) -> list[int]:
    """执行 workbench.js 里真实的 `timeoutFor()`，返回各 URL 的实际预算。"""
    js = _WB_JS.read_text(encoding="utf-8")
    script = "\n".join([
        "var FETCH_TIMEOUT_MS = " + str(_js_const(js, "FETCH_TIMEOUT_MS")) + ";",
        "var FETCH_TIMEOUT_BOARD_MS = " + str(_js_const(js, "FETCH_TIMEOUT_BOARD_MS")) + ";",
        _extract(js, "function timeoutFor(url) {"),
        "console.log(JSON.stringify(" + json.dumps(urls) + ".map(timeoutFor)));",
    ])
    proc = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=30, check=False
    )
    assert proc.returncode == 0, f"node 执行 workbench timeoutFor 失败: {proc.stderr}"
    return json.loads(proc.stdout.strip())


def _js_const(js: str, name: str) -> int:
    """从源码里取 `var NAME = <int>;` 的字面值，供 node 脚本还原上下文。"""
    m = re.search(rf"^\s*var\s+{name}\s*=\s*(\d+)\s*;", js, re.MULTILINE)
    assert m is not None, f"workbench.js 缺少 var {name} = <int>;"
    return int(m.group(1))


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端超时映射")
def test_agent_and_review_endpoints_get_forty_seconds():
    """后端 25s/20s 硬 deadline + 2s 兜底，前端都必须给 40s。"""
    got = _timeouts([
        "/api/agent/analyze",
        "/api/agent/quick_analysis",
        "/api/review/board",
        "/api/review/board?refresh=1",
    ])

    assert got == [40000, 40000, 40000, 40000], (
        "前端预算与后端 deadline 脱钩 → 用户会先看到「网络错误」，而后端仍在跑"
    )


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端超时映射")
def test_frontend_budget_strictly_covers_backend_deadline():
    """契约守卫：前端预算必须严格大于「后端 deadline + 兜底」+ 至少 5s 余量。

    改任何一侧（把前端降回 30s / 把后端 deadline 提到 35s）都必须先让本用例失败，
    而不是等线上出现 abort。数值取自后端真实常量，不是硬编码。
    """
    from web.routes import agent as agent_route
    from web.routes import review as review_route

    agent_budget = agent_route._AI_DEADLINE_S + agent_route._AI_WAIT_PADDING_S
    review_budget = review_route._BOARD_DEADLINE_S + review_route._BOARD_WAIT_PADDING_S
    frontend_agent, frontend_review = _timeouts(["/api/agent/analyze", "/api/review/board"])

    assert frontend_agent - agent_budget >= 5, (
        f"前端 {frontend_agent}ms 对后端 {agent_budget}s 太紧，网络/渲染余量不足"
    )
    assert frontend_review - review_budget >= 5, (
        f"前端 {frontend_review}ms 对后端 {review_budget}s 太紧，网络/渲染余量不足"
    )


@pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端超时映射")
def test_workbench_board_budget_is_forty_seconds():
    """工作台同样用 40s 拉复盘板（此前 30s，冷启动首屏必然失败）。"""
    got = _workbench_timeouts([
        "/api/review/board",
        "/api/market/index_realtime?_t=1",
    ])

    assert got == [40000, 15000], "工作台复盘板预算必须 40s，其余行情面板仍 15s"

