"""P2-04(2026-12-27): 休市日策略扫描返回可区分的 non_trading_day，不再让用户反复重试。

背景：周日实测 /api/strategy/scan/* 返回 503 SCAN_DATA_UNAVAILABLE（15.6s 超时后），
文案只说「请稍后重试」；同时 /api/market/status 已明示 is_open=false / weekend。
前端因此无法区分「休市无当日数据」与「上游故障」。

修复：_run_scan 在非交易日（周末）直接返回 503（不启动上游抓取、不进入冷却），
detail 保留 code=SCAN_DATA_UNAVAILABLE（既有契约）并新增 non_trading_day / next_open_time。
单测在 conftest 中默认强制 _is_trading_day=True；本文件显式覆盖为 False 验证休市分支。
"""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from web.api import app
from web.routes import strategy

client = TestClient(app)


@pytest.fixture(autouse=True)
def _isolated_snapshot_dir(tmp_path, monkeypatch):
    """快照目录隔离到 tmp_path，避免真实 data/scan_snapshots 干扰休市断言。"""
    monkeypatch.setenv("SCAN_SNAPSHOT_DIR", str(tmp_path))
    return tmp_path


@pytest.mark.asyncio
async def test_run_scan_non_trading_day_does_not_call_upstream():
    calls: list[int] = []

    def fn():
        calls.append(1)
        return ["should-not-run"]

    with patch.object(strategy, "_is_trading_day", lambda *a, **k: False):
        with pytest.raises(HTTPException) as ei:
            await strategy._run_scan("涨停扫描", fn)

    detail = ei.value.detail
    assert ei.value.status_code == 503
    assert detail["code"] == "SCAN_DATA_UNAVAILABLE"
    assert detail["non_trading_day"] is True
    assert "休市" in detail["message"]
    assert "下一交易日" in detail["message"]
    assert detail["next_open_time"]
    assert calls == [], "休市日不得启动上游抓取"


def test_scan_endpoints_report_non_trading_day_over_http():
    class BoomAnalyzer:
        def scan_limit_up(self):
            raise AssertionError("休市日不应调用上游")

    with patch.object(strategy, "_is_trading_day", lambda *a, **k: False), \
         patch.object(strategy, "_HAS_STRATEGIES", True), \
         patch.object(strategy, "LimitUpAnalyzer", BoomAnalyzer):
        resp = client.get("/api/strategy/scan/limit_up")

    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["non_trading_day"] is True
    assert "休市" in detail["message"]
    # 休市不应进入冷却（否则周一开盘后第一次扫描会被 60s 冷却挡住）
    assert strategy._scan_cooldown_remaining() == 0.0


def test_holiday_replays_last_snapshot_with_stale_header(_isolated_snapshot_dir):
    """M-03：休市日若存在最近交易日成功快照，回放快照并带 stale/date 头（不是 503）。"""
    from src.core import scan_snapshot

    snapshot_rows = [{
        "stock_code": "600519", "stock_name": "贵州茅台", "level": "二板",
        "reason": "封板", "seal_time": "09:35", "open_count": 0,
        "seal_volume": 1000.0, "quality_score": 80.0,
    }]
    assert scan_snapshot.save("limit_up", snapshot_rows) is True

    with patch.object(strategy, "_is_trading_day", lambda *a, **k: False):
        resp = client.get("/api/strategy/scan/limit_up")

    assert resp.status_code == 200
    assert resp.headers.get("X-Scan-Snapshot-Stale") == "1"
    assert resp.headers.get("X-Scan-Snapshot-Date")
    rows = resp.json()
    assert [r["stock_code"] for r in rows] == ["600519"]
    assert rows[0]["level"] == "二板"


def test_successful_scan_writes_snapshot(_isolated_snapshot_dir):
    """真实成功扫描（非空）必须落盘快照，供下次休市回放。"""
    from src.core import scan_snapshot

    class OneAnalyzer:
        def scan_limit_up(self):
            from types import SimpleNamespace

            class L:
                value = "首板"

            class R:
                value = "封板"

            return [SimpleNamespace(
                stock_code="000001", stock_name="平安银行", level=L(), reason=R(),
                seal_time="09:40", open_count=0, seal_volume=100.0, quality_score=70.0,
            )]

    with patch.object(strategy, "_is_trading_day", lambda *a, **k: True), \
         patch.object(strategy, "_HAS_STRATEGIES", True), \
         patch.object(strategy, "LimitUpAnalyzer", OneAnalyzer):
        resp = client.get("/api/strategy/scan/limit_up")

    assert resp.status_code == 200
    assert resp.json()[0]["stock_code"] == "000001"
    snap = scan_snapshot.load("limit_up")
    assert snap is not None and snap["count"] == 1
    assert snap["data"][0]["stock_code"] == "000001"
    assert snap["trade_date"]


def test_holiday_without_snapshot_still_503(_isolated_snapshot_dir):
    with patch.object(strategy, "_is_trading_day", lambda *a, **k: False):
        resp = client.get("/api/strategy/scan/limit_up")
    assert resp.status_code == 503
    assert resp.json()["detail"]["non_trading_day"] is True
