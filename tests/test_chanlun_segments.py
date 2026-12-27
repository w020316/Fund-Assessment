"""M-01(2026-12-27)：缠论线段构建与级别递归（笔 → 线段 → 线段级别中枢）。"""
from __future__ import annotations

from src.analysis.chanlun import (
    _build_levels,
    _build_pivots,
    _build_segments,
    analyze_chanlun,
)


def _stroke(direction, start_price, end_price, start_date, end_date):
    return {
        "direction": direction,
        "start_price": start_price,
        "end_price": end_price,
        "start_date": start_date,
        "end_date": end_date,
    }


def _zigzag_strokes():
    """上-下-上-下（破坏）→ 一段向上线段（3 笔）；之后 下-上-下 构成向下线段。"""
    return [
        _stroke("up", 10, 20, "d1", "d2"),
        _stroke("down", 20, 15, "d2", "d3"),
        _stroke("up", 15, 25, "d3", "d4"),
        # 向下跌破前一同向笔起点 15 → 终结向上线段
        _stroke("down", 25, 12, "d4", "d5"),
        _stroke("up", 12, 18, "d5", "d6"),
        _stroke("down", 18, 9, "d6", "d7"),
        # 向上突破前一同向笔起点 18 → 终结向下线段
        _stroke("up", 9, 22, "d7", "d8"),
    ]


def test_segments_require_at_least_three_strokes():
    two = _zigzag_strokes()[:2]
    assert _build_segments(two) == []
    assert _build_segments([]) == []


def test_up_segment_ends_on_break_and_has_three_strokes():
    segs = _build_segments(_zigzag_strokes())
    assert len(segs) >= 1
    first = segs[0]
    assert first["direction"] == "up"
    assert first["stroke_count"] == 3
    assert first["start_price"] == 10 and first["end_price"] == 25
    assert first["start_date"] == "d1" and first["end_date"] == "d4"
    assert first["high"] == 25 and first["low"] == 10


def test_down_segment_symmetric():
    segs = _build_segments(_zigzag_strokes())
    assert len(segs) == 2
    second = segs[1]
    assert second["direction"] == "down"
    assert second["stroke_count"] == 3
    assert second["start_price"] == 25 and second["end_price"] == 9


def test_short_break_does_not_split_segment():
    """破坏发生时线段不足 3 笔：忽略该破坏，继续延伸（不把噪音切成线段）。"""
    strokes = [
        _stroke("up", 10, 20, "d1", "d2"),
        _stroke("down", 20, 8, "d2", "d3"),   # 跌破起点 10，但此时仅 1 笔，不终结
        _stroke("up", 8, 22, "d3", "d4"),
        _stroke("down", 22, 12, "d4", "d5"),  # 未跌破 8，继续
        _stroke("up", 12, 30, "d5", "d6"),
        _stroke("down", 30, 5, "d6", "d7"),   # 跌破 12 且已有 5 笔 → 终结
    ]
    segs = _build_segments(strokes)
    assert len(segs) == 1
    assert segs[0]["direction"] == "up"
    assert segs[0]["stroke_count"] == 5
    assert segs[0]["end_price"] == 30


def test_levels_recursion_contains_stroke_and_segment_levels():
    strokes = _zigzag_strokes()
    segs = _build_segments(strokes)
    levels = _build_levels(strokes, segs)
    assert [lv["level"] for lv in levels] == ["笔", "线段"]
    assert levels[0]["count"] == len(strokes)
    assert levels[1]["count"] == len(segs)
    assert levels[0]["pivots"] == _build_pivots(strokes)
    assert levels[1]["pivots"] == _build_pivots(segs)
    # 每一层中枢结构字段与笔级别一致
    for lv in levels:
        for p in lv["pivots"]:
            assert {"zg", "zd", "gg", "dd", "start_date", "end_date"} <= set(p.keys())


def test_levels_without_segments_only_has_stroke_level():
    levels = _build_levels(_zigzag_strokes()[:2], [])
    assert [lv["level"] for lv in levels] == ["笔"]


def _zigzag_bars(n: int = 120):
    bars = []
    price = 10.0
    for i in range(n):
        step = 0.6 if (i // 6) % 2 == 0 else -0.45
        o = price
        c = round(price + step, 2)
        hi = round(max(o, c) + 0.25, 2)
        lo = round(min(o, c) - 0.25, 2)
        bars.append({"date": f"2026-01-{i + 1:02d}", "open": o, "high": hi, "low": lo, "close": c})
        price = c
    return bars


def test_analyze_output_includes_segments_and_levels():
    out = analyze_chanlun(_zigzag_bars(), code="000001")
    assert out["available"] is True
    for key in ("segments", "levels"):
        assert key in out and isinstance(out[key], list)
    assert out["levels"][0]["level"] == "笔"
    assert isinstance(out["summary"]["levels"], list)
    assert "线段" in out["note"] and "级别" in out["note"] or "递归" in out["note"]
    if out["segments"]:
        assert "last_segment" in out["summary"]
        assert [lv["level"] for lv in out["levels"]] == ["笔", "线段"]
