"""策略扫描快照（M-03，2026-12-27）：成功结果落盘，休市日回放最近交易日快照。

设计约束：
- 只保存**真实成功扫描**的非空结果，不合成、不补 0；
- 休市日回放时必须带 ``stale`` 与 ``trade_date`` 标记，前端显式展示「最近交易日快照」；
- 存储目录可用环境变量 ``SCAN_SNAPSHOT_DIR`` 覆盖（测试用 tmp_path 隔离）；
- 读写失败一律静默降级（快照是增强能力，不影响主链路）。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_TZ = ZoneInfo("Asia/Shanghai")
_LOCK = threading.Lock()


def snapshot_dir() -> Path:
    override = os.getenv("SCAN_SNAPSHOT_DIR", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / "data" / "scan_snapshots"


def _path(key: str) -> Path:
    safe = "".join(ch for ch in str(key) if ch.isalnum() or ch in ("_", "-")) or "default"
    return snapshot_dir() / f"{safe}.json"


def save(key: str, items: Any) -> bool:
    """保存一次成功的扫描结果；空结果不覆盖已有快照。"""
    if not isinstance(items, list) or not items:
        return False
    now = datetime.now(_TZ)
    payload = {
        "key": key,
        "trade_date": now.strftime("%Y-%m-%d"),
        "saved_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(items),
        "data": items,
    }
    try:
        with _LOCK:
            p = _path(key)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, p)
        return True
    except Exception:  # noqa: BLE001 — 快照写失败不影响主流程
        return False


def load(key: str) -> dict[str, Any] | None:
    """读取最近一次成功快照；不存在或损坏返回 None。"""
    try:
        with _LOCK:
            p = _path(key)
            if not p.exists():
                return None
            raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("data"), list):
            return None
        return raw
    except Exception:  # noqa: BLE001
        return None
