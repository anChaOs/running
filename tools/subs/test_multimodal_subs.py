#!/usr/bin/env python3
"""multimodal_subs.py 自检（无真实模型调用、无网络）。

运行：.venv/bin/python tools/subs/test_multimodal_subs.py
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import multimodal_subs as ms  # noqa: E402
import subs_core as sc  # noqa: E402


def test_default_model_is_hydrogen_medium():
    assert ms.DEFAULT_MODEL == "gemini-4-hydrogen-medium", ms.DEFAULT_MODEL


def test_compute_split_points_prefers_silence():
    vad = [(0.0, 140.0), (142.0, 295.0), (297.5, 420.0)]
    cuts = ms.compute_split_points(420.0, vad, target_sec=150.0, max_sec=180.0, window_sec=30.0)
    assert cuts[0] == 0.0 and cuts[-1] == 420.0, cuts
    # 应在第一个 2.0s 静音中点（141.0）和第二个 2.5s 静音中点（296.25）切开
    assert abs(cuts[1] - 141.0) < 0.05, cuts
    assert abs(cuts[2] - 296.25) < 0.05, cuts


def test_clean_subtitle_line():
    assert ms.clean_subtitle_line("今天跑了15.98公里，感觉不错！") == "今天跑了15.98公里感觉不错"
    assert ms.clean_subtitle_line("行 那就这样") == "行那就这样"
    assert ms.clean_subtitle_line("配速4:30，心率80%") == "配速4:30心率80%"
    assert ms.clean_subtitle_line("0:01:02.30–0:01:04.50  coros手表很好用", "COROS") == "COROS手表很好用"
    assert ms.clean_subtitle_line("Hello 大家好") == "Hello 大家好"


def test_parse_agy_response_json_and_fallback():
    raw_fenced = (
        "一些前置说明\n```json\n"
        '{"lines": ["今天跑了15.98公里，", "平均配速5分18！"], '
        '"uncertain": [{"text": "一堆有氧", "note": "接近以堆"}]}\n'
        "```\n"
    )
    lines, unc = ms.parse_agy_response(raw_fenced)
    assert lines == ["今天跑了15.98公里", "平均配速5分18"], lines
    assert len(unc) == 1 and unc[0]["text"] == "一堆有氧" and "以堆" in unc[0]["note"], unc

    raw_plain = "1. OK跑完了\n2. 平均心率143\n"
    lines2, unc2 = ms.parse_agy_response(raw_plain)
    assert lines2 == ["OK跑完了", "平均心率143"] and unc2 == [], (lines2, unc2)


def test_build_draft_cues_monotonic():
    c1 = ms.AudioChunk(1, 0.0, 10.0, Path("chunk_01.mp3"))
    c2 = ms.AudioChunk(2, 10.0, 20.0, Path("chunk_02.mp3"))
    res = [
        ms.ChunkResult(c2, ["第三条字幕", "第四条字幕"], [], 1.0),
        ms.ChunkResult(c1, ["第一条字幕", "第二条字幕"], [], 1.0),
    ]
    cues = ms.build_draft_cues(res)
    assert [c.text for c in cues] == ["第一条字幕", "第二条字幕", "第三条字幕", "第四条字幕"]
    for i in range(len(cues)):
        assert cues[i].end > cues[i].start, cues[i]
        if i + 1 < len(cues):
            assert cues[i].end <= cues[i + 1].start, (cues[i], cues[i + 1])


def test_cli_custom_model_and_claude_guard():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        asr = root / "media" / "asr"
        ep = root / "episode"
        asr.mkdir(parents=True)
        ep.mkdir(parents=True)
        wav = asr / "2026-12-10-run-final.wav"
        # 生成 2 秒静音 16k 单声道 16-bit wav
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sc.SR)
            w.writeframes(b"\x00\x00" * (sc.SR * 2))

        args_log = root / "agy_args.json"
        fake_agy = root / "fake_agy.py"
        fake_agy.write_text(
            f"""#!{sys.executable}
import json, sys
from pathlib import Path
Path({str(args_log)!r}).write_text(json.dumps(sys.argv[1:], ensure_ascii=False), encoding="utf-8")
print(json.dumps({{"lines": ["测试第一行", "平均配速5分18"], "uncertain": [{{"text": "测试第一行", "note": "测试存疑"}}]}}, ensure_ascii=False))
""",
            encoding="utf-8",
        )
        fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IXUSR)

        txt = ep / "subtitles.txt"
        # 1. claude 模型应被明确拦截
        res_bad = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent / "multimodal_subs.py"),
                "--audio", str(wav),
                "--txt", str(txt),
                "--model", "claude-opus-5-5-high",
                "--agy-bin", str(fake_agy),
            ],
            capture_output=True,
            text=True,
        )
        assert res_bad.returncode != 0 and "不支持原生听音频" in res_bad.stderr, (res_bad.returncode, res_bad.stderr)

        # 2. 自定义 Gemini 模型 + effort 透传并写出 subtitles.txt 与报告
        res_ok = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent / "multimodal_subs.py"),
                "--audio", str(wav),
                "--txt", str(txt),
                "--model", "gemini-4-neon-high",
                "--effort", "high",
                "--agy-bin", str(fake_agy),
            ],
            capture_output=True,
            text=True,
        )
        assert res_ok.returncode == 0, (res_ok.stdout, res_ok.stderr)
        argv = json.loads(args_log.read_text(encoding="utf-8"))
        assert "--model" in argv and argv[argv.index("--model") + 1] == "gemini-4-neon-high", argv
        assert "--effort" in argv and argv[argv.index("--effort") + 1] == "high", argv
        cues = sc.load_any(txt)
        assert [c.text for c in cues] == ["测试第一行", "平均配速5分18"], cues
        assert (asr / "multimodal-report.md").is_file()
        assert "gemini-4-neon-high" in (asr / "multimodal-report.md").read_text(encoding="utf-8")


def main() -> int:
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
