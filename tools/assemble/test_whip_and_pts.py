#!/usr/bin/env python3
"""回归测试：甩镜前驱缓冲拆段上限、setpts 浮点截断修复与 subs_core.ensure_wav 零漂移补齐。"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "assemble"))
sys.path.insert(0, str(ROOT / "tools" / "subs"))

import final_export
import subs_core

edl = final_export.edl


def _long_whip_table() -> dict:
    """含 85s 长前驱 + 多段连续短前驱甩镜的时间表，用于验证峰值内存拆段上限。"""
    table = edl.empty_program("2026-12-06-test-whip")
    edl.set_source_sync(
        table,
        [
            {"clip": "2026-12-06-run-a.mp4", "fit": "run.fit", "offset_s": 0.0},
            {"clip": "2026-12-06-run-b.mp4", "fit": "run.fit", "offset_s": 0.0},
            {"clip": "2026-12-06-run-c.mp4", "fit": "run.fit", "offset_s": 0.0},
        ],
    )
    edl.upsert_keeps(
        table,
        [
            {"clip": "2026-12-06-open-01.mp4", "src_start_s": 0.0, "src_end_s": 85.0},
            {"clip": "2026-12-06-run-a.mp4", "src_start_s": 0.0, "src_end_s": 12.0},
            {"clip": "2026-12-06-run-b.mp4", "src_start_s": 0.0, "src_end_s": 12.0},
            {"clip": "2026-12-06-run-c.mp4", "src_start_s": 0.0, "src_end_s": 12.0},
            {"clip": "2026-12-06-close-01.mp4", "src_start_s": 0.0, "src_end_s": 30.0},
        ],
    )
    return table


def test_plan_confirmed_segments_caps_whip_buffer() -> None:
    fps = 30
    table = _long_whip_table()
    max_whip_s = final_export.SEGMENT_WHIP_BUFFER_MAX_S
    max_whip_frames = int(round(max_whip_s * fps))
    blocked = final_export.segment_blocked_starts(table, fps)
    segs = final_export.plan_confirmed_segments(table, fps=fps)

    # 覆盖完整成片，无缺帧/重帧，且段界不落在转场保护区内
    tl = edl.frame_timeline(table, fps)
    total = int(tl[-1]["program_start_frame"] + tl[-1]["frames"])
    assert segs[0].start_frame == 0
    assert segs[-1].end_frame == total
    assert sum(s.frames for s in segs) == total
    for prev, curr in zip(segs, segs[1:]):
        assert prev.end_frame == curr.start_frame
        assert curr.start_frame not in blocked

    # 每一段内所有甩镜的前驱累计帧数均不超过预算上限
    for seg in segs:
        sub, _ = final_export.segment_program(table, seg, fps)
        stl = edl.frame_timeline(sub, fps)
        swinds = {str(w["before_id"]): w for w in edl.wind_transitions(sub)}
        acts = final_export._program_acts(stl, set(swinds))
        act_lens = [sum(int(stl[i]["frames"]) for i in a) for a in acts]
        pre_sum = sum(
            act_lens[ai - 1]
            for ai in range(1, len(acts))
            if str(stl[acts[ai][0]]["id"]) in swinds
        )
        assert pre_sum <= max_whip_frames, f"segment {seg} pre-wind buffer {pre_sum} > {max_whip_frames}"


def test_build_program_filter_uses_segment_and_exact_setpts() -> None:
    table = _long_whip_table()
    # 取包含两段甩镜的小区间
    sub, skips = final_export.segment_program(table, final_export.ExportSegment(2500, 3200), 30)
    hud_n = sum(1 for sl in edl.frame_timeline(sub, 30) if sl["hud"])
    fg = final_export.build_program_filter(
        sub, ["kept"] * hud_n, 0, None, final_export.FINAL_SPEC, alpha_skip=skips, video_only=True
    )
    assert "segment=frames=" in fg
    assert "setpts=N/(30*TB)" in fg
    # _opening_video 与 act 切分均不应再出现易触发 IEEE-754 截断的 N/30/TB
    for part in fg.split(";"):
        if part.startswith("[0:v]") or "[rw" in part:
            assert "setpts=N/30/TB" not in part, f"unexpected N/30/TB in: {part}"


def test_ensure_wav_pads_short_audio_slices_without_drift() -> None:
    """原片音轨比视频短 50ms 时，ensure_wav 用 apad=whole_dur 补齐到精确长度，不累计漂移。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        clip = root / "clip.mp4"
        # 生成 2.00s 视频 + 1.94s 音频（模拟相机 MP4 尾帧音频偏短）
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=64x64:r=30:d=2.0",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1.94",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                str(clip),
            ],
            check=True,
        )
        # 先确认合成源片的音轨确实短于 2.00s，避免假阳
        src_adur = float(
            subprocess.check_output(
                [
                    "ffprobe", "-v", "error", "-select_streams", "a:0",
                    "-show_entries", "stream=duration", "-of", "default=nw=1:nk=1", str(clip),
                ],
                text=True,
            ).strip()
        )
        assert src_adur < 1.98, f"expected short audio < 1.98s, got {src_adur:.6f}s"

        edl_path = root / "review.edl"
        # 连续 5 段各 2.00s → 期望总时长严格等于 10.000s（160000 采样）
        lines = ["# mpv EDL v0"] + [f"clip.mp4,0.000000,2.000000" for _ in range(5)]
        edl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        wav = subs_core.ensure_wav(edl_path)
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(wav)],
            text=True,
        ).strip()
        dur = float(out)
        assert abs(dur - 10.0) < 0.001, f"expected 10.000s, got {dur:.6f}s"


def main() -> int:
    test_plan_confirmed_segments_caps_whip_buffer()
    test_build_program_filter_uses_segment_and_exact_setpts()
    test_ensure_wav_pads_short_audio_slices_without_drift()
    print("ok test_whip_and_pts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
