#!/usr/bin/env python3
"""trim_talk_pauses --inspect-long-cuts 单元测试（含真实 ffmpeg 抽帧拼图验证）。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

TOOLS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(TOOLS_DIR / "ingest"))

import trim_talk_pauses as ttp  # noqa: E402


def test_collect_long_cuts_filters_threshold_and_computes_removed_midpoint() -> None:
    plans = [
        {
            "path": Path("/media/raw/2026-12-25-run-a.mp4"),
            "source": Path("/media/raw/2026-12-25-run-a.mp4"),
            "keep_gap": 0.65,
            "outliers": [
                (5.0, 6.8),    # 1.8s < 2.5s -> 跳过
                (12.0, 15.6),  # 3.6s >= 2.5s -> 实际裁 [12.65, 15.15], mid=13.90
                (30.0, 32.5),  # 2.5s >= 2.5s -> 实际裁 [30.65, 32.05], mid=31.35
            ],
        },
        {
            "path": Path("/media/raw/2026-12-25-close.mp4"),
            "source": Path("/media/raw/2026-12-25-close.mp4"),
            "keep_gap": 2.2,
            "outliers": [
                (10.0, 12.6),  # keep_gap(2.2) + HEAD_TAIL(0.45) >= 2.6 - 0.05 -> 未实际裁切，跳过
            ],
        },
    ]
    cuts = ttp.collect_long_cuts(plans, min_gap_s=2.5)
    assert len(cuts) == 2, cuts
    c0, c1 = cuts
    assert c0.clip == "2026-12-25-run-a.mp4"
    assert abs(c0.cut_start_s - 12.65) < 1e-3
    assert abs(c0.cut_end_s - 15.15) < 1e-3
    assert abs(c0.mid_s - 13.90) < 1e-3
    assert abs(c0.removed_s - 2.50) < 1e-3
    assert c0.protect_arg == "2026-12-25-run-a:12.0-15.6"
    assert abs(c1.mid_s - 31.35) < 1e-3

    # 校验 clip 级作用域 --protect 不会误伤其它片段同一秒段
    g_p, s_p = ttp.parse_protect_scoped(["2026-12-25-run-a:12.0-15.6", "close:40-45"])
    assert g_p == []
    assert ttp.protect_for_clip(Path("2026-12-25-run-a.mp4"), g_p, s_p) == [(12.0, 15.6)]
    assert ttp.protect_for_clip(Path("2026-12-25-open.mp4"), g_p, s_p) == []
    assert ttp.protect_for_clip(Path("2026-12-25-close.mp4"), g_p, s_p) == [(40.0, 45.0)]


def test_build_long_cuts_sheet_and_cli_real_ffmpeg() -> None:
    if not shutil.which("ffmpeg"):
        print("SKIP test_build_long_cuts_sheet_and_cli_real_ffmpeg (no ffmpeg)")
        return
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        media = root / "2026-12-28-cuts-demo"
        (media / "raw").mkdir(parents=True)
        clip = media / "raw" / "2026-12-28-open.mp4"
        # 造一段 15s 视频：含 3 个正常短停顿(0.5s) + 1 个离群长停顿(4.0s: 7.0..11.0s)
        # 说话段: [0,1.5], [2.0,3.5], [4.0,5.5], [6.0,7.0], [11.0,15.0]
        speech_expr = (
            "(lt(t,1.5)+between(t,2.0,3.5)+between(t,4.0,5.5)+between(t,6.0,7.0)+gte(t,11.0))"
            "*0.35*sin(2*PI*600*t)"
        )
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-v", "error",
                "-f", "lavfi", "-i", "color=c=0x2a4460:s=640x360:r=30:d=15",
                "-f", "lavfi", "-i", f"aevalsrc='{speech_expr}':s=48000:d=15",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k", "-shortest", str(clip),
            ],
            check=True,
        )
        out_sheet = media / "qc" / "long-cuts-sheet.png"
        proc = subprocess.run(
            [
                sys.executable,
                str(TOOLS_DIR / "ingest" / "trim_talk_pauses.py"),
                "--media-dir", str(media),
                "--targets", "open",
                "--speech-detect", "band",
                "--inspect-long-cuts",
                "--long-cut-min", "2.5",
                "--inspect-out", str(out_sheet),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        assert "long-cuts: 抽帧 1 处" in proc.stdout, proc.stdout
        assert out_sheet.is_file()
        plan_json = out_sheet.with_name(f"{out_sheet.stem}-plan.json")
        assert plan_json.is_file()
        rows = json.loads(plan_json.read_text(encoding="utf-8"))
        assert len(rows) == 1 and 3.5 <= rows[0]["gap_dur_s"] <= 4.5, rows
        with Image.open(out_sheet) as im:
            assert im.width >= 640 and im.height >= 360

        # 加上 --protect 覆盖该长停顿后，不再被切、并自动清理上次遗留的旧图和旧计划
        proc2 = subprocess.run(
            [
                sys.executable,
                str(TOOLS_DIR / "ingest" / "trim_talk_pauses.py"),
                "--media-dir", str(media),
                "--targets", "open",
                "--speech-detect", "band",
                "--protect", rows[0]["protect_arg"],
                "--inspect-long-cuts",
                "--long-cut-min", "2.5",
                "--inspect-out", str(out_sheet),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        assert "没有 >= 2.50s 的被切长停顿" in proc2.stdout, proc2.stdout
        assert not out_sheet.exists() and not plan_json.exists()


if __name__ == "__main__":
    test_collect_long_cuts_filters_threshold_and_computes_removed_midpoint()
    test_build_long_cuts_sheet_and_cli_real_ffmpeg()
    print("ok test_trim_talk_pauses")
