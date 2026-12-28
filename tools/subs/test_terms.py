#!/usr/bin/env python3
"""专名表读取 / 英文专名拼写统一自检（无模型、无音频）。

运行：python3 tools/subs/test_terms.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import subs_core as sc  # noqa: E402

PROMPT = "高驰、COROS、Personal Agent、VO2max、LetsRun、乳酸阈"


def test_fix_case_and_space():
    t, fx = sc.fix_terms("我用coros看vo2 max", PROMPT)
    assert t == "我用COROS看VO2max", t
    assert ("coros", "COROS") in fx
    t, _ = sc.fix_terms("personal agent和lets run", PROMPT)
    assert t == "Personal Agent和LetsRun", t


def test_no_partial_word():
    t, fx = sc.fix_terms("decorosity COROSX", PROMPT)
    assert t == "decorosity COROSX" and not fx, t


def test_chinese_untouched():
    t, fx = sc.fix_terms("乳酸域高池", PROMPT)
    assert t == "乳酸域高池" and not fx


def test_episode_terms():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)
        (p / "episode.md").write_text("---\ntitle: x\n---\n封面句：y\n专名：高驰，COROS、 乳酸阈\n", encoding="utf-8")
        assert sc.episode_terms(p / "subtitles.txt") == "高驰、COROS、乳酸阈"
        assert sc.resolve_prompt(None, p / "subtitles.txt") == "高驰、COROS、乳酸阈"
        assert sc.resolve_prompt("", p / "subtitles.txt") is None
        assert sc.resolve_prompt("A", p / "subtitles.txt") == "A"
        (p / "episode.md").write_text("专名：（口播会说到的产品名、人名）\n", encoding="utf-8")
        assert sc.episode_terms(p) is None
        (p / "episode.md").write_text("无专名\n", encoding="utf-8")
        assert sc.episode_terms(p) is None


def test_ensure_wav_from_mp4():
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        return
    with tempfile.TemporaryDirectory() as d:
        root = Path(d).resolve()
        mp4 = root / "x-run-final.mp4"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=1", str(mp4)], check=True)
        wav = sc.ensure_wav(mp4)
        assert wav == root / "asr" / "x-run-final.wav" and wav.is_file()
        assert sc.ensure_wav(mp4) == wav  # 第二次复用


def test_ensure_wav_from_edl():
    import shutil
    import subprocess
    import wave
    if not shutil.which("ffmpeg"):
        return
    with tempfile.TemporaryDirectory() as d:
        root = Path(d).resolve()
        raw = root / "raw"
        prev = root / "preview"
        raw.mkdir()
        prev.mkdir()
        clip = raw / "2026-12-01-open.mp4"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=2", str(clip)], check=True)
        edl = prev / "2026-12-01-review-preview.edl"
        edl.write_text("# mpv EDL v0\n../raw/2026-12-01-open.mp4,0.0,0.5\n../raw/2026-12-01-open.mp4,1.0,0.5\n", encoding="utf-8")
        wav = sc.ensure_wav(edl)
        assert wav == root / "asr" / "2026-12-01-run-final.wav" and wav.is_file()
        with wave.open(str(wav), "rb") as w:
            assert w.getframerate() == sc.SR and w.getnchannels() == 1
            dur = w.getnframes() / w.getframerate()
            assert 0.9 <= dur <= 1.1, f"unexpected duration {dur}"
        assert sc.ensure_wav(edl) == wav  # 第二次复用
        import os
        old_mtime = clip.stat().st_mtime
        os.utime(wav, (old_mtime - 10, old_mtime - 10))
        wav2 = sc.ensure_wav(edl)
        assert wav2 == wav and wav2.stat().st_mtime >= old_mtime  # 原片更新会重抽


def test_cache_key_and_model_guard():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        wav = root / "a.wav"
        wav.write_bytes(b"RIFF")
        model = root / "faster-whisper-large-v3-turbo"
        model.mkdir()
        (model / "config.json").write_text("{}", encoding="utf-8")
        first = sc.words_cache_key(wav, model, "COROS")
        second = sc.words_cache_key(wav, model, "COROS、Vaporfly")
        assert first != second
        (model / "model.bin").write_bytes(b"abc")
        assert sc.words_cache_key(wav, model, "COROS") != first
        cache = root / "a.words.json"
        cache.write_text(
            '{"key": "%s", "words": [{"s": 0, "e": 1, "w": "旧", "p": 1}]}' % first,
            encoding="utf-8",
        )
        assert sc.read_cached_words(cache, first) is None
        cache.write_text(
            '{"key": "%s", "engine": "%s", "words": [{"s": 0, "e": 1, "w": "新", "p": 1}]}' % (first, sc.ENGINE_ID),
            encoding="utf-8",
        )
        hit = sc.read_cached_words(cache, first)
        assert hit is not None and hit[0].w == "新"
        try:
            sc.assert_model_allowed(root / "faster-whisper-tiny")
        except SystemExit as exc:
            assert "tiny" in str(exc)
        else:
            raise AssertionError("tiny model should be refused")
        missing = root / "my-large-model"
        try:
            sc.ensure_model(missing)
        except SystemExit as exc:
            assert "不完整" in str(exc)
        else:
            raise AssertionError("custom model dir should not be downloaded")

        # 模拟首次运行：cached_words 触发模型落盘后，写入的 key 须与落盘后的 model_identity 对齐
        fresh_model = root / "faster-whisper-large-v3-turbo-fresh"
        fresh_model.mkdir()
        fresh_cache = root / "fresh.words.json"
        orig_get = sc.get_model
        orig_tx = sc.transcribe_words
        orig_load = sc.load_audio
        try:
            def fake_get_model(md: Path, compute_type: str = "int8"):
                (md / "config.json").write_text("{}", encoding="utf-8")
                (md / "model.bin").write_bytes(b"123456")
                return object()

            sc.get_model = fake_get_model  # type: ignore[assignment]
            sc.load_audio = lambda _p: []  # type: ignore[assignment]
            sc.transcribe_words = lambda _m, _a, prompt=None: [sc.Word(0.0, 0.5, "跑", 1.0)]  # type: ignore[assignment]
            out = sc.cached_words(wav, fresh_model, fresh_cache, "COROS")
            assert len(out) == 1 and out[0].w == "跑"
            post_key = sc.words_cache_key(wav, fresh_model, "COROS")
            hit_after = sc.read_cached_words(fresh_cache, post_key)
            assert hit_after is not None and hit_after[0].w == "跑"
        finally:
            sc.get_model = orig_get
            sc.transcribe_words = orig_tx
            sc.load_audio = orig_load


def test_cap_prompt():
    long = "、".join(f"专名{i:02d}" for i in range(60))
    out = sc.cap_prompt(long)
    assert len(out) <= sc.PROMPT_MAX_CHARS and out.startswith("专名00") and not out.endswith("、")
    assert sc.cap_prompt("COROS、Vaporfly") == "COROS、Vaporfly"
    print("ok test_cap_prompt")


def test_mpv_edl_parse_escaped_and_silent_fallback():
    import os
    import subprocess

    # 1. %<utf8_bytes>% 转义解析（含逗号、中文、感叹号）与注释/指令行跳过
    assert sc.parse_mpv_edl_line("# mpv EDL v0") is None
    assert sc.parse_mpv_edl_line("!new_stream") is None
    tricky = "../raw/跑步,第一段!测试.mp4"
    escaped = f"%{len(tricky.encode('utf-8'))}%{tricky},1.250000,4.500000"
    parsed = sc.parse_mpv_edl_line(escaped)
    assert parsed == (tricky, 1.25, 4.5), parsed
    plain = sc.parse_mpv_edl_line("../raw/open.mp4,0.0,3.0")
    assert plain == ("../raw/open.mp4", 0.0, 3.0), plain
    for bad_line in (
        "%-5%abc,0.0,1.0",
        "%99%short,0.0,1.0",
        "../raw/open.mp4,-1.0,2.0",
        "../raw/open.mp4,0.0,0.0",
    ):
        try:
            sc.parse_mpv_edl_line(bad_line)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid EDL line should fail: {bad_line!r}")

    # 2. 静帧图片直接判定无音轨
    assert sc._has_audio_stream(Path("slide.png")) is False

    # 3. 在 preview/ 目录传相对路径 + 含转义名原片 + 无音轨静帧插入段，验证 wav 落到 <media>/asr/ 且静帧走 anullsrc
    with tempfile.TemporaryDirectory() as d:
        media = Path(d)
        raw_dir = media / "raw"
        prev_dir = media / "preview"
        raw_dir.mkdir()
        prev_dir.mkdir()
        clip_a = raw_dir / "跑步,第一段!测试.mp4"
        clip_b = raw_dir / "card.png"
        clip_a.write_bytes(b"mp4")
        clip_b.write_bytes(b"png")
        edl_p = prev_dir / "2026-12-25-review-preview.edl"
        edl_p.write_text(
            "# mpv EDL v0\n"
            f"%{len(tricky.encode('utf-8'))}%{tricky},0.500000,2.000000\n"
            "../raw/card.png,0.000000,1.500000\n",
            encoding="utf-8",
        )

        rows = sc.parse_mpv_edl(edl_p)
        assert len(rows) == 2 and rows[0][0] == clip_a.resolve() and rows[1][0] == clip_b.resolve(), rows

        seen_cmds: list[list[str]] = []
        orig_run = subprocess.run
        orig_has_audio = sc._has_audio_stream
        old_cwd = Path.cwd()
        try:
            sc._has_audio_stream = lambda p: p.suffix.lower() != ".png"  # type: ignore[assignment]

            def fake_run(cmd, **kw):
                seen_cmds.append(list(cmd))
                Path(cmd[-1]).write_bytes(b"RIFF")
                return subprocess.CompletedProcess(cmd, 0)

            subprocess.run = fake_run  # type: ignore[assignment]
            os.chdir(prev_dir)
            wav = sc.ensure_wav(Path(edl_p.name))
            assert wav == (media / "asr" / "2026-12-25-run-final.wav").resolve(), wav
            assert wav.is_file()
            assert len(seen_cmds) == 3, seen_cmds
            # 第 1 段有音轨用 atrim，第 2 段静帧无音轨用 anullsrc
            assert any("atrim=start=" in str(x) for x in seen_cmds[0]), seen_cmds[0]
            assert any("anullsrc=" in str(x) for x in seen_cmds[1]), seen_cmds[1]
        finally:
            os.chdir(old_cwd)
            subprocess.run = orig_run
            sc._has_audio_stream = orig_has_audio


def test_ensure_wav_from_edl_escaped_and_silent_real_ffmpeg():
    import shutil
    import subprocess
    import wave

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("SKIP test_ensure_wav_from_edl_escaped_and_silent_real_ffmpeg (no ffmpeg)")
        return
    with tempfile.TemporaryDirectory() as d:
        media = Path(d)
        raw_dir = media / "raw"
        prev_dir = media / "preview"
        raw_dir.mkdir()
        prev_dir.mkdir()
        clip = raw_dir / "跑步,第一段!测试.mp4"
        silent = raw_dir / "silent.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "aac", str(clip)],
            check=True,
        )
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1", "-c:v", "libx264", str(silent)],
            check=True,
        )
        rel = "../raw/跑步,第一段!测试.mp4"
        edl_p = prev_dir / "2026-12-25-review-preview.edl"
        edl_p.write_text(
            "# mpv EDL v0\n"
            f"%{len(rel.encode('utf-8'))}%{rel},0.500000,1.000000\n"
            "../raw/silent.mp4,0.000000,0.500000\n",
            encoding="utf-8",
        )
        wav = sc.ensure_wav(edl_p)
        assert wav == (media / "asr" / "2026-12-25-run-final.wav").resolve()
        with wave.open(str(wav), "rb") as w:
            assert w.getnchannels() == 1 and w.getframerate() == sc.SR
            dur = w.getnframes() / w.getframerate()
            assert abs(dur - 1.5) < 0.05, dur


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
