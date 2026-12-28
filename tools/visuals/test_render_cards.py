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


def test_multi_templates_render_validate_and_fold_long_intervals() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        spec_path = root / "multi.json"
        spec_path.write_text(
            json.dumps(
                {
                    "cards": [
                        {
                            "stem": "cmp-01",
                            "template": "compare",
                            "title": "吃胶 vs 不吃胶",
                            "badge": "对比",
                            "left": {"label": "途中补胶", "points": ["后程更稳", {"title": "线粒体照常长", "sub": "不靠低血糖"}]},
                            "right": {"label": "全程不吃", "points": ["后半程掉速", "恢复变慢"]},
                        },
                        {
                            "stem": "call-01",
                            "template": "callout",
                            "metric": "90 分钟",
                            "unit": "补给临界点",
                            "badge": "结论",
                            "headline": "超过 90 分钟空腹硬顶，掉速代价高于燃脂收益",
                            "note": "参考：Jeukendrup 综述",
                        },
                        {
                            "stem": "int-10",
                            "template": "interval",
                            "title": "10×400m 间歇课表",
                            "subtitle": "目标配速 3'50\" · 休 90 秒",
                            "active_idx": 5,
                            "steps": [
                                {"label": f"第{i + 1}组", "target": "3'50\"", "detail": "保持节奏不冲爆" if i == 5 else ""}
                                for i in range(10)
                            ],
                        },
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        res = rc.render_from_spec(spec_path, root, static_only=True)
        assert res["count"] == 3
        for stem in ("cmp-01", "call-01", "int-10"):
            png = root / "static" / f"{stem}.png"
            assert png.is_file()
            with Image.open(png) as im:
                assert im.size == (rc.W, rc.H)
                alpha_px = sum(1 for a in im.getchannel("A").tobytes() if a > 128)
                assert alpha_px > 20000, (stem, alpha_px)
        # 10 组间歇自动折叠后，默认位置也落在安全区内不压字幕
        cards_list = json.loads(spec_path.read_text(encoding="utf-8"))["cards"]
        int_spec = cards_list[2]
        cx, cy, cw = rc.resolve_card_box(int_spec)
        assert rc.validate_card_safe_zone(int_spec, cx, cy, cw) == []
        # 动画初帧（reveal_p=0.0）与中途帧渲染无异常
        for card in cards_list:
            for rp in (0.0, 0.05, 0.5, 1.0):
                fr = rc.draw_card(card, reveal_p=rp, master_alpha=0.8)
                assert fr.size == (rc.W, rc.H)
        # 多组窄卡（40 组）进度条不抛 x1 > x0，空 steps / 空 points 不崩
        many_steps = {"stem": "int-40", "template": "interval", "title": "40×100m", "active_idx": 20, "steps": [{"label": f"{i+1}"} for i in range(40)]}
        assert rc.draw_card(many_steps, card_w=340).size == (rc.W, rc.H)
        assert rc.draw_card({"stem": "empty-cmp", "template": "compare", "title": "空对比"}).size == (rc.W, rc.H)
        assert rc.draw_card({"stem": "empty-int", "template": "interval", "title": "空间歇"}).size == (rc.W, rc.H)
        # 过窄 compare 卡片应被安全区校验拦截
        narrow_err = rc.validate_card_safe_zone(cards_list[0], 1080, 300, 300)
        assert any("过窄" in msg for msg in narrow_err), narrow_err
        # 未知模板应报错
        try:
            rc.card_template({"template": "unknown"})
        except ValueError:
            pass
        else:
            raise AssertionError("unknown template should raise ValueError")


def test_interval_pyramid_bars_and_all_done_mode() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        spec_path = root / "pyramid.json"
        spec_path.write_text(
            json.dumps(
                {
                    "cards": [
                        {
                            "stem": "pyr-set3",
                            "template": "interval",
                            "title": "倒金字塔间歇",
                            "active_idx": 2,
                            "steps": [
                                {"label": "4K", "target": "4'02\"–4'06\"", "actual": "4'06\"", "phase": "阈值耐力", "hr": "目标心率 176–182 bpm", "accent": [232, 196, 142]},
                                {"label": "3K", "target": "3'57\"–4'01\"", "actual": "4'01\"", "phase": "真实阈值", "hr": "目标心率 180–185 bpm", "accent": [244, 184, 92]},
                                {"label": "2K", "target": "3'52\"–3'56\"", "phase": "高心肺", "hr": "目标心率 183–187 bpm", "accent": [245, 138, 75]},
                                {"label": "1K", "target": "3'40\"–3'45\"", "phase": "冲刺收尾", "hr": "最后一组 · 全力收尾", "accent": [255, 98, 66]},
                            ],
                        },
                        {
                            "stem": "pyr-done",
                            "template": "interval",
                            "title": "倒金字塔间歇",
                            "steps": [
                                {"label": "4K", "actual": "4'06\"", "state": "done"},
                                {"label": "3K", "actual": "4'01\"", "state": "done"},
                                {"label": "2K", "actual": "3'53\"", "state": "done"},
                                {"label": "1K", "actual": "3'37\"", "state": "done", "hr": "最后一组 · 全力收尾"},
                            ],
                        },
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        res = rc.render_from_spec(spec_path, root, static_only=True)
        assert res["count"] == 2
        cards = json.loads(spec_path.read_text(encoding="utf-8"))["cards"]
        steps0 = rc._normalize_interval_steps(cards[0])
        # 自动从 4K/3K/2K/1K 推导出 1.0 / 0.75 / 0.50 / 0.25 比例
        ratios = [round(float(s["ratio"]), 2) for s in steps0]
        assert ratios == [1.0, 0.75, 0.5, 0.25], ratios
        assert rc._interval_uses_bars(cards[0], steps0) is True
        cx, cy, cw = rc.resolve_card_box(cards[0])
        assert rc.validate_card_safe_zone(cards[0], cx, cy, cw) == []
        # 全完成态含绿色徽章/进度条像素
        with Image.open(root / "static" / "pyr-done.png") as im:
            raw = im.tobytes()
            green_px = sum(1 for i in range(0, len(raw), 4) if raw[i + 3] > 200 and raw[i + 1] > raw[i] + 25)
            assert green_px > 4000, green_px

        # 边界保护：interval bars 过窄(<420)拦截；全 todo、0K、混量纲(4K+10min)、超长文案均安全渲染不崩
        narrow_bar = rc.validate_card_safe_zone(cards[0], 1080, 250, 360)
        assert any("过窄" in m for m in narrow_bar), narrow_bar
        edge_spec = {
            "stem": "edge-bar",
            "template": "interval",
            "title": "极长标题测试倒金字塔混合课表",
            "steps": [
                {"label": "0K", "target": "1'30\"", "phase": "非常长非常长的阶段标题测试", "hr": "非常长非常长的心率区间说明测试"},
                {"label": "10min", "target": "3'50\"–4'10\""},
                {"label": "第3组超长标签测试", "actual": "4'06\"/km"},
            ],
        }
        # 混量纲(0K + 10min + 中文)统一等宽 1.0，不把 0K 或秒数与米数混比
        norm_edge = rc._normalize_interval_steps(edge_spec)
        assert all(abs(float(s["ratio"]) - 1.0) < 1e-6 for s in norm_edge), norm_edge
        assert rc._interval_focus_step(norm_edge) == (None, False)
        assert rc.draw_card(edge_spec).size == (rc.W, rc.H)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
