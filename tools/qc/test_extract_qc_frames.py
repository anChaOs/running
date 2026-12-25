#!/usr/bin/env python3
"""extract_qc_frames 自测（无需 ffmpeg / 真实视频）。"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from PIL import Image

TOOLS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(TOOLS_DIR / "subs"))
sys.path.insert(0, str(TOOLS_DIR / "qc"))

import extract_qc_frames as qcf  # noqa: E402
import program_edl as edl  # noqa: E402
import subs_core as sc  # noqa: E402


def _sample_table() -> dict:
    table = edl.empty_program("2026-12-25-demo")
    edl.upsert_keeps(
        table,
        [
            {"clip": "raw/2026-12-25-open.mp4", "src_start_s": 0.0, "src_end_s": 20.0},
            {"clip": "raw/2026-12-25-run-a.mp4", "src_start_s": 0.0, "src_end_s": 120.0},
            {"clip": "raw/2026-12-25-close.mp4", "src_start_s": 0.0, "src_end_s": 30.0},
        ],
    )
    edl.add_overlay(
        table,
        {
            "asset": "overlays/card-01.mov",
            "role": "graphic",
            "program_start_s": 50.0,
            "program_end_s": 85.0,
            "fade_in": 0.3,
        },
        expect_duration_s=edl.program_duration(table),
    )
    return table


def test_plan_qc_shots_prioritizes_hud_widest_subs_seams_and_overlays() -> None:
    table = _sample_table()
    cues = [
        sc.Cue(5.0, 8.0, "这是一句落在开场无HUD段但没有出画的十八个字字幕"),
        sc.Cue(30.0, 34.0, "这是跑中段非常宽可能撞到左下角HUD的字幕"),
        sc.Cue(60.0, 63.0, "短字幕"),
        sc.Cue(95.0, 98.0, "另一条跑中段较长的字幕用于抽检测试"),
    ]
    shots = qcf.plan_qc_shots(table, cues)
    tags = [s.tag for s in shots]
    assert "hud-entry" in tags, tags
    assert "sub-wide-1" in tags, tags
    assert "seam-1" in tags and "seam-2" in tags, tags
    assert "overlay-1" in tags, tags
    assert "close-mid" in tags, tags
    # 最宽字幕 #1 应优先选落在 HUD 段里超安全宽的那条（32.0s）
    wide1 = next(s for s in shots if s.tag == "sub-wide-1")
    assert 30.0 <= wide1.time_s <= 34.0, wide1
    assert "撞HUD风险" in wide1.title or "出画风险" in wide1.title, wide1
    # 贴图帧落在淡入完成后（50 + 0.3 + 1.2 = 51.5）
    ov = next(s for s in shots if s.tag == "overlay-1")
    assert abs(ov.time_s - 51.5) < 0.05, ov
    # 按时间升序
    assert [s.time_s for s in shots] == sorted(s.time_s for s in shots)


def test_plan_qc_shots_catches_frame_overflow_outside_hud_and_labels_accurately() -> None:
    table = _sample_table()
    cues = [
        sc.Cue(5.0, 8.0, "一" * 24),  # 无 HUD 段但超 1760px 出画
        sc.Cue(12.0, 15.0, "一" * 17),  # 无 HUD 段且 <1760px（不应标撞HUD）
        sc.Cue(30.0, 34.0, "一" * 16),  # HUD 段超 1300px
        sc.Cue(60.0, 63.0, "一" * 14),  # HUD 段安全
    ]
    shots = qcf.plan_qc_shots(table, cues, max_wide_subs=2)
    wides = [s for s in shots if s.tag.startswith("sub-wide-")]
    assert len(wides) == 2
    # 无 HUD 段的 24 字出画行不可被 HUD 段挤掉
    assert any(5.0 <= s.time_s <= 8.0 and "出画风险" in s.title for s in wides), wides
    # HUD 段 16 字撞 HUD 行也被选中
    assert any(30.0 <= s.time_s <= 34.0 and "撞HUD风险" in s.title for s in wides), wides
    # 若只有无 HUD 段的 17 字行，不应误标「撞HUD风险」
    shots2 = qcf.plan_qc_shots(table, [cues[1]], max_wide_subs=1)
    w = next(s for s in shots2 if s.tag == "sub-wide-1")
    assert "安全宽" in w.title and "撞HUD" not in w.title, w


def test_build_contact_sheet_renders_image() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        f1 = root / "01.jpg"
        f2 = root / "02.jpg"
        Image.new("RGB", (1920, 1080), (40, 60, 80)).save(f1)
        Image.new("RGB", (1920, 1080), (80, 50, 40)).save(f2)
        items = [
            (qcf.QCShot(21.5, "hud-entry", "HUD 首现", "查对齐"), f1),
            (qcf.QCShot(51.5, "overlay-1", "贴图#1", "card-01.mov"), f2),
        ]
        out = qcf.build_contact_sheet(items, root / "qc-sheet.jpg", tile_w=480, tile_h=270)
        assert out.is_file()
        with Image.open(out) as im:
            assert im.width > 960 and im.height > 270


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
