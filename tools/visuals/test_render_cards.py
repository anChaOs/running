#!/usr/bin/env python3
"""render_cards 自测（安全区校验 + 静态渲染 + 预览拼图，无需 ffmpeg）。"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from PIL import Image

TOOLS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(TOOLS_DIR / "visuals"))

import render_cards as rc  # noqa: E402


def test_safe_zone_rejects_hud_and_subtitle_collisions() -> None:
    # 默认中右落位 + 2 行，安全
    assert rc.validate_safe_zone(rc.DEFAULT_CARD_X, rc.DEFAULT_CARD_Y, rc.DEFAULT_CARD_W, 2) == []
    # 侵入左列 HUD
    left_err = rc.validate_safe_zone(250, 450, 540, 2)
    assert any("HUD" in msg for msg in left_err), left_err
    # 侵入左上地图区（x<420 且 y<420）
    map_err = rc.validate_safe_zone(340, 200, 540, 2)
    assert any("地图" in msg for msg in map_err), map_err
    # 地图下方（y>=420）且避开左列面板（x>=320）安全
    assert rc.validate_safe_zone(340, 450, 540, 2) == []
    # 压到底部字幕带（行数过多导致 bottom > 890）
    sub_err = rc.validate_safe_zone(1080, 330, 540, 7)
    assert any("字幕" in msg for msg in sub_err), sub_err
    # 压到顶部进度条
    top_err = rc.validate_safe_zone(1080, 80, 540, 1)
    assert any("顶部" in msg for msg in top_err), top_err


def test_static_render_and_preview_sheet() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        spec_path = root / "cards.json"
        spec_path.write_text(
            json.dumps(
                {
                    "total_categories": 3,
                    "cards": [
                        {
                            "stem": "card-01",
                            "cat_idx": 1,
                            "title": "01 吃胶好处",
                            "rows": [{"title": "稳住跑姿", "sub": "过90分钟补糖不掉状态"}],
                            "start_s": 10.0,
                            "end_s": 30.0,
                        },
                        {
                            "stem": "card-02",
                            "cat_idx": 2,
                            "card_x": 460,
                            "card_y": 460,
                            "title": "02 常见误区",
                            "rows": [
                                {"title": "肌糖原 vs 血糖", "sub": "途中吃胶线粒体照样长"},
                                {"title": "刻意低糖不更快", "sub": "全马大头仍靠糖原供能"},
                            ],
                            "start_s": 40.0,
                            "end_s": 70.0,
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        res = rc.render_from_spec(spec_path, root, static_only=True)
        assert res["count"] == 2
        assert (root / "static" / "card-01.png").is_file()
        assert (root / "static" / "card-02.png").is_file()
        sheet = Path(res["preview"])
        assert sheet.is_file()
        with Image.open(sheet) as im:
            assert im.width > 1000 and im.height > 200
            # 右侧 tile（card-02 覆写了 card_x=460）应包含暖墨沙面板像素，而非纯背景底色
            right_half = im.crop((im.width // 2, 0, im.width, im.height))
            raw = right_half.tobytes()
            warm = sum(1 for i in range(0, len(raw), 3) if raw[i] > 60 and raw[i] > raw[i + 2] + 20)
            assert warm > 5000, warm


def _make_valid_program(media: Path) -> None:
    import program_edl as edl

    (media / "logs").mkdir(exist_ok=True)
    table = edl.empty_program("2026-12-25-demo")
    edl.set_source_sync(
        table,
        [{"clip": "raw/2026-12-25-run-a.mp4", "fit": "data/2026-12-25-run-data.fit", "offset_s": 0.0}],
    )
    edl.upsert_keeps(
        table,
        [{"clip": "raw/2026-12-25-run-a.mp4", "src_start_s": 0.0, "src_end_s": 60.0}],
    )
    edl.save(media, table)


def test_register_writes_valid_program_edl_and_rejects_out_of_range() -> None:
    """不依赖 ffmpeg，始终验证 --register 的真实 schema 入表与越界拦截。"""
    import program_edl as edl

    orig_render = rc.render_entrance_mov
    try:
        def fake_mov(_spec, out_mov: Path, **_kw) -> Path:
            out_mov.parent.mkdir(parents=True, exist_ok=True)
            out_mov.write_bytes(b"fake-qtrle")
            return out_mov

        rc.render_entrance_mov = fake_mov  # type: ignore[assignment]
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            _make_valid_program(media)
            ov_dir = media / "overlays"
            ov_dir.mkdir()
            spec_path = ov_dir / "cards.json"
            spec_path.write_text(
                json.dumps(
                    {
                        "total_categories": 2,
                        "cards": [
                            {
                                "stem": "demo-01",
                                "cat_idx": 1,
                                "title": "01 测试卡",
                                "rows": [{"title": "短入场+定格", "sub": "配合 hold_last 快速导出"}],
                                "start_s": 10.0,
                                "end_s": 40.0,
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rc.render_from_spec(spec_path, ov_dir, static_only=False, register_media_dir=media)
            updated = edl.load_media(media)
            assert edl.validate(updated, require_frozen=False, check_subs_stale=False) == []
            assert len(updated["overlays"]) == 1
            ov = updated["overlays"][0]
            assert ov["hold_last"] is True and ov["fade_out"] == 0.35
            assert ov["asset"] == "overlays/animated/demo-01-alpha.mov"

            # 超出成片总长（60s）必须拒绝落盘
            bad_spec = ov_dir / "bad.json"
            bad_spec.write_text(
                json.dumps(
                    {
                        "cards": [
                            {
                                "stem": "demo-bad",
                                "title": "越界卡",
                                "rows": [{"title": "超长"}],
                                "start_s": 50.0,
                                "end_s": 90.0,
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            try:
                rc.render_from_spec(bad_spec, ov_dir, static_only=False, register_media_dir=media)
            except SystemExit as exc:
                assert "校验失败" in str(exc)
            else:
                raise AssertionError("out-of-range overlay should be rejected")
    finally:
        rc.render_entrance_mov = orig_render


def test_animated_hold_last_real_ffmpeg() -> None:
    import shutil

    if not shutil.which("ffmpeg"):
        print("SKIP test_animated_hold_last_real_ffmpeg (no ffmpeg)")
        return
    with tempfile.TemporaryDirectory() as td:
        media = Path(td)
        _make_valid_program(media)
        ov_dir = media / "overlays"
        ov_dir.mkdir()
        spec_path = ov_dir / "cards.json"
        spec_path.write_text(
            json.dumps(
                {
                    "total_categories": 2,
                    "cards": [
                        {
                            "stem": "demo-01",
                            "cat_idx": 1,
                            "title": "01 测试卡",
                            "rows": [{"title": "短入场+定格", "sub": "配合 hold_last 快速导出"}],
                            "start_s": 10.0,
                            "end_s": 40.0,
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        rc.render_from_spec(spec_path, ov_dir, static_only=False, register_media_dir=media)
        mov = ov_dir / "animated" / "demo-01-alpha.mov"
        assert mov.is_file() and mov.stat().st_size > 1000


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
