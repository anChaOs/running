#!/usr/bin/env python3
"""multimodal_subs.py 自检（无真实模型调用、无网络）。

运行：.venv/bin/python tools/subs/test_multimodal_subs.py
"""
from __future__ import annotations

import json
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


def test_compute_split_points_prefers_silence_and_marks_hard_cut():
    vad = [(0.0, 140.0), (142.0, 295.0), (297.5, 420.0)]
    plan = ms.compute_split_plan(420.0, vad, target_sec=150.0, max_sec=180.0, window_sec=30.0)
    assert len(plan) == 3 and plan[0][0] == 0.0 and plan[-1][1] == 420.0, plan
    assert abs(plan[0][1] - 141.0) < 0.05 and plan[0][2] is False, plan
    assert abs(plan[1][1] - 296.25) < 0.05 and plan[1][2] is False, plan

    # 全程无静音空隙 → 硬切并标记 hard_cut_end=True
    plan_hard = ms.compute_split_plan(400.0, [(0.0, 400.0)], target_sec=150.0, max_sec=180.0)
    assert plan_hard[0][2] is True and plan_hard[0][1] == 150.0, plan_hard
    assert plan_hard[-1][2] is False and plan_hard[-1][1] == 400.0, plan_hard

    # 过小 chunk_sec 应直接报错，防止死循环
    try:
        ms.compute_split_plan(200.0, [], target_sec=20.0)
    except ValueError:
        pass
    else:
        raise AssertionError("target_sec < MIN_CHUNK_SEC should raise ValueError")


def test_clean_subtitle_line():
    assert ms.clean_subtitle_line("今天跑了15.98公里，感觉不错！") == "今天跑了15.98公里感觉不错"
    assert ms.clean_subtitle_line("行 那就这样") == "行那就这样"
    assert ms.clean_subtitle_line("配速4:30，心率80%") == "配速4:30心率80%"
    assert ms.clean_subtitle_line("0:01:02.30–0:01:04.50  coros手表很好用", "COROS") == "COROS手表很好用"
    assert ms.clean_subtitle_line("Hello 大家好") == "Hello 大家好"


def test_parse_agy_response_strict_json():
    # 1. 围栏 JSON
    raw_fenced = (
        "前置说明 {忽略这个}\n```json\n"
        '{"lines": ["今天跑了15.98公里，", "平均配速5分18！"], '
        '"uncertain": [{"text": "一堆有氧", "note": "接近以堆"}]}\n'
        "```\n后置说明 {也忽略}\n"
    )
    lines, unc, ok = ms.parse_agy_response(raw_fenced)
    assert ok is True and lines == ["今天跑了15.98公里", "平均配速5分18"], (lines, ok)
    assert len(unc) == 1 and unc[0]["text"] == "一堆有氧" and "以堆" in unc[0]["note"], unc

    # 2. 无围栏但前后带其他花括号的合法 JSON
    raw_extra_braces = '调试日志 {"debug": true}\n{"lines": ["OK跑完了", "平均心率143"], "uncertain": []}\n结束 {end}'
    lines2, unc2, ok2 = ms.parse_agy_response(raw_extra_braces)
    assert ok2 is True and lines2 == ["OK跑完了", "平均心率143"] and unc2 == [], (lines2, unc2, ok2)

    # 3. 合法静音段（显式空数组）→ ok=True
    lines_empty, unc_empty, ok_empty = ms.parse_agy_response('{"lines": [], "uncertain": []}')
    assert ok_empty is True and lines_empty == [] and unc_empty == []

    # 4. 损坏输出即使包含 "lines" 子串也必须判解析失败，绝不把解释文字当字幕
    for bad in [
        '抱歉我无法解析，未生成 "lines" 字段。',
        '1. 这只是模型解释\n2. 不应变成字幕',
        '{"lines": "not-a-list"}',
    ]:
        lines_b, _, ok_b = ms.parse_agy_response(bad)
        assert ok_b is False and lines_b == [], (bad, lines_b, ok_b)


def test_build_draft_cues_monotonic_and_bounded():
    c1 = ms.AudioChunk(1, 0.0, 2.0, Path("chunk_01.mp3"), hard_cut_end=True)
    c2 = ms.AudioChunk(2, 2.0, 20.0, Path("chunk_02.mp3"))
    # 即便 chunk 1 有 20 条短句，尾端也不得挤推 chunk 2 的起点（2.0）
    many_lines = [f"短句{i}" for i in range(20)]
    res = [
        ms.ChunkResult(c2, ["后段第一条", "后段第二条"], [], 1.0),
        ms.ChunkResult(c1, many_lines, [], 1.0),
    ]
    cues = ms.build_draft_cues(res)
    assert cues[19].end <= 2.01 and cues[20].start >= cues[19].end, (cues[19], cues[20])
    for i in range(len(cues)):
        assert cues[i].end > cues[i].start, cues[i]
        if i + 1 < len(cues):
            assert cues[i].end <= cues[i + 1].start, (cues[i], cues[i + 1])

    rep = ms.render_multimodal_report("subtitles.txt", ms.DEFAULT_MODEL, None, cues, res, [], 10.0)
    assert "硬切接缝提醒" in rep and "00:02.00" in rep, rep


def _make_wav(path: Path, seconds: int = 2) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sc.SR)
        w.writeframes(b"\x00\x00" * (sc.SR * seconds))


def test_cli_custom_model_retry_dry_run_and_claude_guard():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        asr = root / "media" / "asr"
        ep = root / "episode"
        asr.mkdir(parents=True)
        ep.mkdir(parents=True)
        wav = asr / "2026-12-10-run-final.wav"
        _make_wav(wav, seconds=2)

        txt = ep / "subtitles.txt"
        txt.write_text("existing\n", encoding="utf-8")

        # 1. --dry-run 不受已有 subtitles.txt 阻挡，且不写 asr/chunks/
        res_dry = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent / "multimodal_subs.py"),
                "--audio", str(wav),
                "--txt", str(txt),
                "--dry-run",
            ],
            capture_output=True,
            text=True,
        )
        assert res_dry.returncode == 0 and "chunk_01" in res_dry.stdout, (res_dry.returncode, res_dry.stdout, res_dry.stderr)
        assert not (asr / "chunks").exists()
        txt.unlink()

        # 2. claude 模型被拦
        args_log = root / "agy_args.json"
        attempt_file = root / "attempt.txt"
        fake_agy = root / "fake_agy.py"
        # 第 1 次返回坏 JSON（带 "lines" 字样），验证会重试并在第 2 次成功
        fake_agy.write_text(
            f"""#!{sys.executable}
import json, sys
from pathlib import Path
Path({str(args_log)!r}).write_text(json.dumps(sys.argv[1:], ensure_ascii=False), encoding="utf-8")
af = Path({str(attempt_file)!r})
n = int(af.read_text()) if af.is_file() else 0
af.write_text(str(n + 1))
if n == 0:
    print('模型解释：未能输出 "lines" 数组')
else:
    print(json.dumps({{"lines": ["测试第一行", "平均配速5分18"], "uncertain": [{{"text": "测试第一行", "note": "测试存疑"}}]}}, ensure_ascii=False))
""",
            encoding="utf-8",
        )
        fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IXUSR)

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

        # 3. 自定义 Gemini 模型 + effort 透传 + 首次坏输出自动重试成功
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
        assert attempt_file.read_text() == "2", attempt_file.read_text()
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
