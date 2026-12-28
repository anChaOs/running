#!/usr/bin/env python3
"""Unit & integration tests for the modular tools/audio pipeline."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
from scipy.io import wavfile

TOOLS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(TOOLS_DIR / "assemble"))

import final_export
import program_edl as edl
import todo_list
from audio import pipeline as audio_pipeline
from audio.context import AudioContext, load_word_spans, program_audio_signature
from audio.engines import get_engine, list_engines
from audio.spec import AudioPipelineSpec, StageSpec, list_profiles, load_audio_spec
from audio.stages import (
    apply_hf_band_attenuation,
    detect_sniffle_windows,
    run_de_event_stage,
)


def _make_synthetic_clip(path: Path, dur_s: float = 3.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0x223344:s=1920x1080:r=30:d={dur_s}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={dur_s}",
            "-ac",
            "2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            str(path),
        ],
        check=True,
    )


def _stage_tiny_episode(root: Path) -> tuple[Path, Path]:
    media = root / "2026-01-02-audio-demo"
    episode = root / "ep-2026-01-02-audio-demo"
    media.mkdir(parents=True)
    episode.mkdir(parents=True)
    open_clip = media / "raw" / "2026-01-02-open.mp4"
    run_clip = media / "raw" / "2026-01-02-run-a.mp4"
    _make_synthetic_clip(open_clip, dur_s=2.0)
    _make_synthetic_clip(run_clip, dur_s=2.0)

    table = edl.empty_program("2026-01-02-audio-demo")
    edl.set_source_sync(
        table,
        [{"clip": "2026-01-02-run-a.mp4", "fit": "2026-01-02-run-data.fit", "offset_s": 0.0}],
    )
    edl.upsert_keeps(
        table,
        [
            {"clip": "2026-01-02-open.mp4", "src_start_s": 0.0, "src_end_s": 2.0},
            {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 2.0},
        ],
    )
    edl.record_hud(table, shoe_name="1080v14", shoe_km_after=139.49, weather_city="shanghai")
    edl.freeze(table)
    edl.save(media, table)

    # Create a real 2s transparent qtrle alpha for run-a so final_export runs end-to-end
    sys.path.insert(0, str(TOOLS_DIR / "hud"))
    import render_running_hud as hud

    plans = hud.plan_alpha_jobs(media, table, {"2026-01-02-run-a.mp4": 2.0})
    for plan in plans:
        plan["dest"].parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-v", "error",
                "-f", "lavfi", "-i", "color=c=black@0.0:s=1920x1080:r=30:d=2.0,format=rgba",
                "-c:v", "qtrle", str(plan["dest"]),
            ],
            check=True,
        )
    hud.write_alpha_manifest(media, table, plans)

    for step in ("ingest", "edl", "hud-record", "layout", "preview", "hud-render"):
        todo_list.mark(media, step, "done")
    todo_list.mark(media, "subs", "waiting-review")
    todo_list.mark(media, "subs", "aligned")
    todo_list.mark(media, "subs", "confirmed", confirmed=True)

    (episode / "assets.md").write_text(
        "## 制作状态\n- preview: done\n- qc: done\n- subs: done\n",
        encoding="utf-8",
    )
    (episode / "subtitles.txt").write_text(
        "0:00:00.20–0:00:02.50  音频管线自测\n",
        encoding="utf-8",
    )
    return media, episode


def test_spec_profiles_and_overrides() -> None:
    profiles = {name for name, _desc in list_profiles()}
    assert "outdoor-run" in profiles
    assert "outdoor-gentle" in profiles
    assert "indoor-talk" in profiles
    assert "raw-bypass" in profiles

    base = load_audio_spec("outdoor-run")
    assert base.profile == "outdoor-run"
    assert base.stage("denoise").enabled is True
    assert base.stage("denoise").params["atten_lim_db"] == 12.0
    assert base.stage("de_event").enabled is True
    assert base.stage("bgm").enabled is False

    gentle = load_audio_spec("outdoor-gentle")
    assert gentle.stage("denoise").params["atten_lim_db"] == 8.0
    assert gentle.stage("de_event").params["atten_db"] == -12.0
    assert gentle.stage("dynamics").params == base.stage("dynamics").params

    indoor = load_audio_spec("indoor-talk")
    assert indoor.stage("denoise").params["atten_lim_db"] == 10.0
    assert indoor.stage("de_event").enabled is False

    bypass = load_audio_spec("raw-bypass")
    assert bypass.stage("denoise").enabled is False
    assert bypass.stage("de_event").enabled is False

    overridden = load_audio_spec(
        "outdoor-run",
        no_denoise=True,
        no_de_sniffle=True,
        bgm_path="/tmp/demo.wav",
        bgm_lufs=-30.0,
    )
    assert overridden.stage("denoise").enabled is False
    assert overridden.stage("de_event").enabled is False
    assert overridden.stage("bgm").enabled is True
    assert overridden.stage("bgm").params["path"] == str(Path("/tmp/demo.wav").resolve())
    assert overridden.stage("bgm").params["target_lufs"] == -30.0
    assert overridden.config_hash() != base.config_hash()

    # Circular inheritance detection
    with tempfile.TemporaryDirectory() as td:
        bad = Path(td) / "bad.json"
        bad.write_text(
            json.dumps(
                {
                    "audio": {
                        "default_profile": "a",
                        "profiles": {
                            "a": {"inherits": "b", "stages": []},
                            "b": {"inherits": "a", "stages": []},
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        try:
            load_audio_spec("a", spec_path=bad)
        except ValueError as exc:
            assert "Circular" in str(exc)
        else:
            raise AssertionError("Expected circular inheritance ValueError")


def test_engine_registry() -> None:
    engines = list_engines()
    assert "deepfilternet3" in engines
    assert "noop" in engines
    assert get_engine("noop").name == "noop"


def test_program_audio_signature_invariance() -> None:
    t1 = edl.empty_program("demo")
    edl.upsert_keeps(
        t1,
        [
            {"clip": "2026-01-02-open.mp4", "src_start_s": 0.0, "src_end_s": 4.0},
            {"clip": "2026-01-02-run-a.mp4", "src_start_s": 1.0, "src_end_s": 8.0},
        ],
    )
    sig1 = program_audio_signature(t1)

    # Flipping HUD flag or adding graphic overlay does NOT alter audio signature
    t2 = json.loads(json.dumps(t1))
    t2["program"][1]["hud"] = not t2["program"][1]["hud"]
    t2["overlays"] = [{"asset": "chart.png", "start_s": 1.0, "end_s": 2.0}]
    assert program_audio_signature(t2) == sig1

    # Trimming audio slice DOES alter audio signature
    t3 = json.loads(json.dumps(t1))
    t3["program"][1]["src_end_s"] = 7.5
    assert program_audio_signature(t3) != sig1


def test_sniffle_guardrails_synthetic_waveform() -> None:
    sr = 48000
    dur_s = 8.0
    n = int(sr * dur_s)
    t = np.arange(n, dtype=np.float64) / sr
    rng = np.random.default_rng(42)

    # Continuous warm road hum at 220 Hz (~-34 dBFS) + very faint floor
    hum = 0.02 * np.sin(2 * np.pi * 220.0 * t)
    sig = hum + 0.0004 * rng.standard_normal(n)

    # Speech word [1.0, 2.5] with strong HF sibilant burst inside [1.8, 2.05] AND right-pad [2.50, 2.55]
    speech_sib = np.zeros(n)
    speech_sib[int(1.80 * sr) : int(2.05 * sr)] = 0.12 * np.sin(
        2 * np.pi * 3500.0 * t[int(1.80 * sr) : int(2.05 * sr)]
    )
    pad_sib = np.zeros(n)
    pad_sib[int(2.50 * sr) : int(2.55 * sr)] = 0.12 * np.sin(
        2 * np.pi * 3500.0 * t[int(2.50 * sr) : int(2.55 * sr)]
    )

    # Short sniffle burst in non-speech gap [4.0, 4.25] (0.25s, 3500 Hz + 5000 Hz)
    sniffle = np.zeros(n)
    s0, s1 = int(4.00 * sr), int(4.25 * sr)
    sniffle[s0:s1] = 0.10 * np.sin(2 * np.pi * 3500.0 * t[s0:s1]) + 0.05 * np.sin(
        2 * np.pi * 5200.0 * t[s0:s1]
    )

    # Long continuous HF car pass in gap [5.5, 6.9] (1.4s > max_dur_s=0.75) -> must NOT be attenuated!
    car_hf = np.zeros(n)
    c0, c1 = int(5.50 * sr), int(6.90 * sr)
    car_hf[c0:c1] = 0.08 * np.sin(2 * np.pi * 3200.0 * t[c0:c1])

    mono = sig + speech_sib + pad_sib + sniffle + car_hf
    stereo = np.stack([mono, mono], axis=1)
    words = [(1.0, 2.5)]

    params = load_audio_spec("outdoor-run").stage("de_event").params
    windows, _metrics = detect_sniffle_windows(mono, sr, words, params)
    # Must detect the [4.0, 4.25] sniffle, and NOT the speech sibilant or 1.4s car
    assert len(windows) >= 1
    assert any(w[0] >= 3.90 and w[1] <= 4.35 for w in windows), windows
    assert not any(w[0] < 2.56 and w[1] > 0.95 for w in windows), f"Word/pad leaked: {windows}"
    assert not any(w[0] >= 5.3 and w[1] <= 7.1 for w in windows), f"Long car misclassified: {windows}"

    out = apply_hf_band_attenuation(
        stereo,
        sr,
        windows,
        crossover_hz=float(params["crossover_hz"]),
        atten_db=float(params["atten_db"]),
        fade_ms=float(params["fade_ms"]),
    )

    # Speech sibilant & right guard pad must be bit-exact untouched
    speech_diff = np.max(np.abs(out[int(1.0 * sr) : int(2.56 * sr)] - stereo[int(1.0 * sr) : int(2.56 * sr)]))
    assert speech_diff < 1e-6, f"Speech modified: {speech_diff}"

    # Long car must be untouched
    car_diff = np.max(np.abs(out[int(5.6 * sr) : int(6.8 * sr)] - stereo[int(5.6 * sr) : int(6.8 * sr)]))
    assert car_diff < 1e-6, f"Long car modified: {car_diff}"

    # Inside sniffle center [4.05, 4.20]: HF attenuated ~15 dB, LF 220 Hz preserved (<0.5 dB diff)
    from scipy.signal import butter, sosfiltfilt

    mid0, mid1 = int(4.05 * sr), int(4.20 * sr)
    sos_hf = butter(4, 2000 / (sr / 2), btype="highpass", output="sos")
    sos_lf = butter(4, 500 / (sr / 2), btype="lowpass", output="sos")
    hf_in = float(np.sqrt(np.mean(sosfiltfilt(sos_hf, stereo[:, 0])[mid0:mid1] ** 2)))
    hf_out = float(np.sqrt(np.mean(sosfiltfilt(sos_hf, out[:, 0])[mid0:mid1] ** 2)))
    lf_in = float(np.sqrt(np.mean(sosfiltfilt(sos_lf, stereo[:, 0])[mid0:mid1] ** 2)))
    lf_out = float(np.sqrt(np.mean(sosfiltfilt(sos_lf, out[:, 0])[mid0:mid1] ** 2)))

    hf_drop_db = 20.0 * np.log10((hf_out + 1e-12) / (hf_in + 1e-12))
    lf_diff_db = abs(20.0 * np.log10((lf_out + 1e-12) / (lf_in + 1e-12)))
    assert -17.0 <= hf_drop_db <= -12.0, f"Unexpected HF drop: {hf_drop_db:.2f} dB"
    assert lf_diff_db < 0.5, f"LF hum altered too much: {lf_diff_db:.2f} dB"


def test_de_event_skips_safely_without_words_json() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        in_wav = root / "in.wav"
        out_wav = root / "out.wav"
        data = np.zeros((48000, 2), dtype=np.int16)
        wavfile.write(str(in_wav), 48000, data)
        ctx = AudioContext(
            media_dir=root,
            table={"program": [], "transitions": []},
            fps=30,
            sample_rate=48000,
            abitrate="192k",
            cache_dir=root,
            program_sig="test",
            words_path=None,
            words_sig="none",
        )
        res = run_de_event_stage(in_wav, out_wav, ctx, load_audio_spec("outdoor-run").stage("de_event").params)
        assert res.metrics.get("skipped") == "no_words_json"
        assert any("words.json" in w for w in res.warnings)
        assert out_wav.read_bytes() == in_wav.read_bytes()


def test_stage_caching_and_final_export_reuse() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        media, episode = _stage_tiny_episode(root)

        # Build a fast spec using noop engine so test runs in ~2 seconds with zero external model dependency
        base = load_audio_spec("outdoor-run")
        noop_stages = tuple(
            StageSpec("denoise", True, {"engine": "noop"}) if s.name == "denoise" else s
            for s in base.stages
        )
        fast_spec = AudioPipelineSpec(
            profile="test-noop",
            description="fast noop test profile",
            stages=noop_stages,
            sample_rate=base.sample_rate,
            abitrate=base.abitrate,
        )

        # 1. Prep runs without words.json
        prep = audio_pipeline.run_prep(media, fast_spec, log_wall=False)
        assert prep.mode == "prep"
        assert prep.output_path.is_file()
        assert not audio_pipeline.final_audio_reusable(media, fast_spec)

        # 2. Add words.json -> finalize reuses extract_raw / denoise / dynamics from cache!
        words_file = media / "asr" / "2026-01-02-run-final.wav.words.json"
        words_file.parent.mkdir(parents=True, exist_ok=True)
        words_file.write_text(json.dumps([[0.2, 1.0], [1.2, 2.4]]), encoding="utf-8")
        assert load_word_spans(words_file) == [(0.2, 1.0), (1.2, 2.4)]

        fin = audio_pipeline.run_finalize(media, fast_spec, log_wall=False)
        assert fin.output_path == audio_pipeline.final_audio_path(media)
        assert fin.output_path.is_file() and fin.output_path.stat().st_size > 0
        by_name = {s.name: s for s in fin.stages}
        assert by_name["extract_raw"].cached is True
        assert by_name["denoise"].cached is True
        assert by_name["dynamics"].cached is True
        assert by_name["loudnorm"].cached is False
        assert todo_list.load(media)["loudness-measure"] == "done"
        assert audio_pipeline.final_audio_reusable(media, fast_spec)

        # 3. Updating words.json invalidates finalize but STILL reuses denoise/dynamics cache!
        words_file.write_text(json.dumps([[0.2, 1.1], [1.3, 2.5]]), encoding="utf-8")
        assert not audio_pipeline.final_audio_reusable(media, fast_spec)
        fin2 = audio_pipeline.run_finalize(media, fast_spec, log_wall=False)
        by_name2 = {s.name: s for s in fin2.stages}
        assert by_name2["extract_raw"].cached is True
        assert by_name2["denoise"].cached is True
        assert by_name2["dynamics"].cached is True
        assert by_name2["de_event"].cached is False
        assert audio_pipeline.final_audio_reusable(media, fast_spec)

        # 4. final_export --confirmed automatically reuses audio-renders/program-audio.m4a!
        out_mp4 = media / "2026-01-02-run-final.mp4"
        with (
            patch("audio.spec.load_audio_spec", return_value=fast_spec),
            patch.object(final_export, "program_audio_cmd", side_effect=AssertionError("should reuse audio pipeline")),
            patch.object(final_export, "measure_program_cmd", side_effect=AssertionError("should not re-measure")),
        ):
            rc = final_export.main(
                [
                    "--media-dir", str(media),
                    "--episode-dir", str(episode),
                    "--out", str(out_mp4),
                    "--confirmed",
                    "--test-codec", "libx264",
                ]
            )
        assert rc == 0
        assert out_mp4.is_file() and out_mp4.stat().st_size > 0
        assert todo_list.load(media)["final-export"] == "done"


def test_xfade_still_source_invalidation_and_words_schema() -> None:
    from audio.stages import extract_raw_program_wav, probe_duration_s

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        media = root / "2026-01-03-xfade-demo"
        (media / "raw").mkdir(parents=True)
        (media / "data").mkdir(parents=True)
        open_clip = media / "raw" / "2026-01-03-open.mp4"
        run_clip = media / "raw" / "2026-01-03-run-a.mp4"
        still_img = media / "data" / "2026-01-03-stats-01.png"
        _make_synthetic_clip(open_clip, dur_s=2.0)
        _make_synthetic_clip(run_clip, dur_s=2.0)
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-v", "error",
                "-f", "lavfi", "-i", "color=c=0x112233:s=320x180:d=1",
                "-frames:v", "1", str(still_img),
            ],
            check=True,
        )

        # Build timeline: open (2s) --xfade 0.2s--> run-a (2s) --wind--> still (1s)
        table = edl.empty_program("2026-01-03-xfade-demo")
        edl.set_source_sync(
            table,
            [{"clip": "2026-01-03-run-a.mp4", "fit": "2026-01-03-run-data.fit", "offset_s": 0.0}],
        )
        edl.upsert_keeps(
            table,
            [
                {"clip": "2026-01-03-open.mp4", "src_start_s": 0.0, "src_end_s": 2.0},
                {"clip": "2026-01-03-run-a.mp4", "src_start_s": 0.0, "src_end_s": 2.0},
            ],
        )
        still_id = "insert-stats-1"
        table["program"].append(
            {
                "id": still_id,
                "type": "insert",
                "clip": "2026-01-03-stats-01.png",
                "src_start_s": 0.0,
                "src_end_s": 1.0,
                "program_start_s": 3.8,
                "program_end_s": 4.8,
                "hud": False,
            }
        )
        run_id = table["program"][1]["id"]
        table["transitions"] = [
            {"before_id": run_id, "type": "xfade", "duration_s": 0.2},
            {"before_id": still_id, "type": "wind", "duration_s": 0.23},
        ]
        edl.save(media, table)

        ctx = AudioContext.from_media_dir(media)
        expected_dur = edl.frame_program_duration(table, 30)  # 2.0 + 2.0 - 0.2 + 1.0 = 4.8s
        assert abs(expected_dur - 4.8) < 1e-6
        assert ctx.whoosh_seam_frames() == [114], ctx.whoosh_seam_frames()

        out_wav = media / "audio-renders" / "raw-xfade.wav"
        extract_raw_program_wav(ctx, out_wav)
        actual_dur = probe_duration_s(out_wav)
        assert abs(actual_dur - expected_dur) < 0.03, (actual_dur, expected_dur)

        # Tail 0.8s (still image) must be silent
        sr, pcm = wavfile.read(out_wav)
        assert sr == 48000
        tail_rms = float(np.sqrt(np.mean((pcm[-int(0.8 * sr) :].astype(np.float64) / 32768.0) ** 2)))
        assert tail_rms < 1e-5, f"Still segment not silent: {tail_rms}"

        # Changing xfade duration or replacing source file invalidates signature
        sig_before = ctx.program_sig
        table2 = json.loads(json.dumps(table))
        table2["transitions"][0]["duration_s"] = 0.4
        assert program_audio_signature(table2, media_dir=media) != sig_before

        # Touch/rewrite source clip with different size -> signature changes
        _make_synthetic_clip(open_clip, dur_s=2.5)
        assert program_audio_signature(table, media_dir=media) != sig_before

        # force_align dict words schema {"words": [{"s": ..., "e": ..., "w": ..., "p": ...}]}
        wf = media / "asr" / "align.words.json"
        wf.parent.mkdir(parents=True, exist_ok=True)
        wf.write_text(
            json.dumps({"words": [{"s": 0.5, "e": 1.1, "w": "今天", "p": 0.98}, {"s": 1.4, "e": 1.9, "w": "跑步", "p": 0.95}]}),
            encoding="utf-8",
        )
        assert load_word_spans(wf) == [(0.5, 1.1), (1.4, 1.9)]


def test_recorded_profile_preserved_on_export() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        media, _episode = _stage_tiny_episode(root)
        bypass = load_audio_spec("raw-bypass")
        audio_pipeline.run_prep(media, bypass, log_wall=False)
        assert audio_pipeline.recorded_profile(media) == "raw-bypass"


def test_segment_bgm_spec_defaults_soft_knee_and_ramps() -> None:
    from audio.stages import _merge_speech_windows, _soft_knee_limit, run_bgm_stage
    from audio.context import AudioContext

    # 1. Spec defaults: full BGM keeps -33.0, segment BGM defaults to -18.5, explicit --bgm-lufs wins
    spec_full = load_audio_spec("outdoor-run", bgm_path="/tmp/a.wav")
    bgm_full = [s for s in spec_full.stages if s.name == "bgm"][0]
    assert bgm_full.params["target_lufs"] == -33.0

    spec_seg = load_audio_spec("outdoor-run", bgm_path="/tmp/a.wav", bgm_start_s=10.0)
    bgm_seg = [s for s in spec_seg.stages if s.name == "bgm"][0]
    assert bgm_seg.params["target_lufs"] == -18.5
    assert bgm_seg.params["start_s"] == 10.0

    spec_ovr = load_audio_spec("outdoor-run", bgm_path="/tmp/a.wav", bgm_start_s=10.0, bgm_lufs=-21.0, bgm_duck_db=-10.0)
    bgm_ovr = [s for s in spec_ovr.stages if s.name == "bgm"][0]
    assert bgm_ovr.params["target_lufs"] == -21.0
    assert bgm_ovr.params["duck_db"] == -10.0

    # 2. _merge_speech_windows merges nearby spans and clips to [win_start, win_end]
    wins = _merge_speech_windows([(1.0, 1.5), (2.0, 2.5), (5.0, 5.5)], 0.5, 6.0)
    assert len(wins) == 2
    assert wins[0][0] < 1.0 and wins[0][1] > 2.5

    # 3. _soft_knee_limit leaves normal levels untouched and enforces ceiling
    arr = np.array([-1.5, -0.5, 0.0, 0.5, 0.78, 1.2, 2.5], dtype=np.float32)
    lim = _soft_knee_limit(arr, knee=0.78, ceiling=0.87)
    assert np.allclose(lim[1:5], arr[1:5], atol=1e-6)
    assert float(np.max(np.abs(lim))) <= 0.87 + 1e-6

    # 4. _run_segment_bgm_stage: smooth 0.25s lead-in ramp + speech ducking + silent BGM (-inf LUFS) safety
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        sr = 48000
        # 4s constant ambient tone at 0.2 amplitude
        t = np.arange(sr * 4, dtype=np.float32) / sr
        base_tone = (0.2 * np.sin(2.0 * np.pi * 220.0 * t)).astype(np.float32)
        base_wav = root / "in.wav"
        silent_bgm = root / "silent.wav"
        out_wav = root / "out.wav"
        for path, mono in ((base_wav, base_tone), (silent_bgm, np.zeros(sr * 2, dtype=np.float32))):
            raw = root / f"{path.stem}.f32"
            np.column_stack([mono, mono]).astype(np.float32).tofile(str(raw))
            subprocess.run(
                ["ffmpeg", "-y", "-hide_banner", "-v", "error", "-f", "f32le", "-ar", str(sr), "-ac", "2", "-i", str(raw), "-c:a", "pcm_s24le", str(path)],
                check=True,
            )
        ctx = AudioContext(
            media_dir=root,
            table={},
            program_sig="sig",
            words_path=None,
            words_sig="none",
            sample_rate=sr,
            fps=30,
            abitrate="192k",
            cache_dir=root,
        )
        res = run_bgm_stage(base_wav, out_wav, ctx, {"path": str(silent_bgm), "start_s": 1.0, "target_lufs": -18.5, "duck_db": -8.0})
        assert res.metrics["mode"] == "segment"
        assert res.metrics["in_lufs"] is None  # silent BGM handled cleanly without overflow
        assert res.metrics["gain_db"] == 0.0
        # Verify lead-in at start_s=1.0 starts near 1.0 (not hard-stepped to 0.562)
        raw_out = root / "check.f32"
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-v", "error", "-i", str(out_wav), "-ac", "2", "-ar", str(sr), "-f", "f32le", "-c:a", "pcm_f32le", str(raw_out)],
            check=True,
        )
        out_pcm = np.fromfile(str(raw_out), dtype=np.float32).reshape(-1, 2)
        # First 5ms after start_s=1.0 should remain ~full amplitude (ratio > 0.95 vs before)
        rms_before = float(np.sqrt(np.mean(out_pcm[int(0.95 * sr) : int(1.0 * sr)] ** 2)))
        rms_edge = float(np.sqrt(np.mean(out_pcm[int(1.0 * sr) : int(1.01 * sr)] ** 2)))
        rms_mid = float(np.sqrt(np.mean(out_pcm[int(1.5 * sr) : int(1.6 * sr)] ** 2)))
        assert rms_edge / rms_before > 0.95, f"Hard step at start_s: {rms_edge / rms_before:.3f}"
        assert rms_mid / rms_before < 0.65, f"Ambient tuck did not settle: {rms_mid / rms_before:.3f}"


def test_card_sfx_mixing_speech_ducking_and_toggle() -> None:
    from audio.stages import run_sfx_stage

    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        sr = 48000
        dur_s = 5.0
        n = sr * int(dur_s)
        in_wav = root / "silence.wav"
        raw = root / "in.f32"
        np.zeros((n, 2), dtype=np.float32).tofile(str(raw))
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-v", "error", "-f", "f32le", "-ar", str(sr), "-ac", "2", "-i", str(raw), "-c:a", "pcm_s24le", str(in_wav)],
            check=True,
        )
        words_file = root / "words.json"
        # Card #1 at 1.0s (quiet gap), Card #2 at 3.0s (inside speech [2.8, 3.4]), stats at 2.0s (ignored), muted graphic at 4.0s (ignored)
        words_file.write_text(json.dumps([[2.8, 3.4]]), encoding="utf-8")
        table = {
            "program": [],
            "transitions": [],
            "overlays": [
                {"asset": "overlays/c1.mov", "role": "graphic", "program_start_s": 1.0, "program_end_s": 2.0},
                {"asset": "data/stats-01.jpg", "role": "stats", "program_start_s": 2.0, "program_end_s": 2.5},
                {"asset": "overlays/c2.mov", "role": "graphic", "program_start_s": 3.0, "program_end_s": 4.0},
                {"asset": "overlays/c3.mov", "role": "graphic", "program_start_s": 4.0, "program_end_s": 4.5, "sfx": False},
            ],
        }
        ctx = AudioContext(
            media_dir=root,
            table=table,
            fps=30,
            sample_rate=sr,
            abitrate="192k",
            cache_dir=root,
            program_sig="cardsig",
            words_path=words_file,
            words_sig="wsig",
        )
        assert ctx.card_cue_times_s() == [1.0, 3.0], ctx.card_cue_times_s()

        # Enabled: mixes both graphic cues, ducking the speech-overlapping cue by ~3.5 dB
        out_on = root / "sfx_on.wav"
        res_on = run_sfx_stage(in_wav, out_on, ctx, load_audio_spec("outdoor-run").stage("sfx").params)
        assert res_on.metrics["card_sfx_count"] == 2
        assert res_on.metrics["card_cue_times_s"] == [1.0, 3.0]
        raw_out = root / "out_on.f32"
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-v", "error", "-i", str(out_on), "-ac", "2", "-ar", str(sr), "-f", "f32le", "-c:a", "pcm_f32le", str(raw_out)],
            check=True,
        )
        pcm = np.fromfile(str(raw_out), dtype=np.float32).reshape(-1, 2)
        rms = lambda t0, t1: float(np.sqrt(np.mean(pcm[int(t0 * sr) : int(t1 * sr)] ** 2)))
        r_c1 = rms(1.0, 1.09)
        r_stats = rms(2.0, 2.09)
        r_c2 = rms(3.0, 3.09)
        r_muted = rms(4.0, 4.09)
        assert r_c1 > 0.005, r_c1
        assert r_stats < 1e-6 and r_muted < 1e-6, (r_stats, r_muted)
        diff_db = 20.0 * np.log10((r_c2 + 1e-12) / (r_c1 + 1e-12))
        assert -4.2 <= diff_db <= -2.8, f"Expected ~-3.5dB speech duck on card sfx, got {diff_db:.2f} dB"

        # Disabled via --no-card-sfx
        spec_off = load_audio_spec("outdoor-run", no_card_sfx=True)
        out_off = root / "sfx_off.wav"
        res_off = run_sfx_stage(in_wav, out_off, ctx, spec_off.stage("sfx").params)
        assert res_off.metrics["card_sfx_count"] == 0


def test_bgm_library_chapter_plan_multi_segment_and_no_bgm() -> None:
    from audio import bgm_library
    from audio.stages import run_bgm_stage

    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        sr = 48000
        bgm_dir = root / ".bgm"
        bgm_dir.mkdir()

        def _write_tone(path: Path, freq: float, dur_s: float) -> None:
            t = np.arange(int(sr * dur_s), dtype=np.float32) / sr
            sig = (0.18 * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)
            raw = root / f"{path.stem}.f32"
            np.column_stack([sig, sig]).tofile(str(raw))
            subprocess.run(
                ["ffmpeg", "-y", "-hide_banner", "-v", "error", "-f", "f32le", "-ar", str(sr), "-ac", "2", "-i", str(raw), "-c:a", "pcm_s24le", str(path)],
                check=True,
            )

        _write_tone(bgm_dir / "easy-loop.wav", 260.0, 4.0)
        _write_tone(bgm_dir / "deep-loop.wav", 220.0, 4.0)
        _write_tone(bgm_dir / "int-loop.wav", 300.0, 4.0)
        _write_tone(bgm_dir / "outro-loop.wav", 330.0, 4.0)
        _write_tone(bgm_dir / "outro-tail.wav", 330.0, 2.0)

        (bgm_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "tracks": [
                        {"id": "easy-1", "mood": "easy-run", "file": "easy-loop.wav", "bpm": 90, "loop_bar_s": 2.0},
                        {"id": "deep-1", "mood": "deep-talk", "file": "deep-loop.wav", "bpm": 114, "loop_bar_s": 2.0},
                        {"id": "int-1", "mood": "interval-race", "file": "int-loop.wav", "bpm": 134, "loop_bar_s": 2.0},
                        {"id": "outro-1", "mood": "outro-uplift", "file": "outro-loop.wav", "tail_file": "outro-tail.wav", "bpm": 96, "loop_bar_s": 2.0},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # Build a 120s episode timeline: open (30s) + run-a (65s) + close (25s)
        table = edl.empty_program("2026-12-28-bgm-demo")
        edl.upsert_keeps(
            table,
            [
                {"clip": "raw/2026-12-28-open.mp4", "src_start_s": 0.0, "src_end_s": 30.0},
                {"clip": "raw/2026-12-28-run-a.mp4", "src_start_s": 0.0, "src_end_s": 65.0},
                {"clip": "raw/2026-12-28-close.mp4", "src_start_s": 0.0, "src_end_s": 25.0},
            ],
        )

        story = bgm_library.build_chapter_bgm_plan(table, recipe="story", bgm_dir=bgm_dir)
        assert [s["label"] for s in story] == ["intro", "outro"], story
        assert abs(story[0]["end_s"] - 30.0) < 0.05, story[0]
        assert abs(story[1]["start_s"] - 95.0) < 0.05 and abs(story[1]["end_s"] - 120.0) < 0.05, story[1]
        assert story[1]["preserve_tail"] is True and story[1]["align_end"] is True

        steady = bgm_library.build_chapter_bgm_plan(table, recipe="steady", bgm_dir=bgm_dir)
        assert [s["label"] for s in steady] == ["intro", "body-bed", "outro"], steady

        interval = bgm_library.build_chapter_bgm_plan(table, recipe="interval", bgm_dir=bgm_dir)
        assert [s["label"] for s in interval] == ["intro", "interval-drive", "outro"], interval

        # --no-bgm overrides both single-file bgm and multi-segment plan
        spec_no = load_audio_spec("outdoor-run", bgm_path=bgm_dir / "easy-loop.wav", bgm_segments=story, no_bgm=True)
        assert spec_no.stage("bgm").enabled is False
        assert "segments" not in spec_no.stage("bgm").params

        # --bgm-lufs and --bgm-duck-db propagate into multi-segment entries
        spec_ovr = load_audio_spec("outdoor-run", bgm_segments=story, bgm_lufs=-31.0, bgm_duck_db=-9.0)
        for seg in spec_ovr.stage("bgm").params["segments"]:
            assert seg["target_lufs"] == -31.0 and seg["duck_db"] == -9.0

        # Overlapping segments and positive duck_db are rejected cleanly
        try:
            bgm_library.resolve_bgm_plan(
                [
                    {"mood": "easy-run", "start_s": 0.0, "end_s": 10.0},
                    {"mood": "outro-uplift", "start_s": 8.0, "end_s": 15.0},
                ],
                bgm_dir=bgm_dir,
            )
        except ValueError as exc:
            assert "Overlapping" in str(exc)
        else:
            raise AssertionError("Overlapping BGM segments should fail")

        try:
            bgm_library.resolve_bgm_plan([{"mood": "easy-run", "start_s": 0.0, "end_s": 5.0, "duck_db": 3.0}], bgm_dir=bgm_dir)
        except ValueError as exc:
            assert "duck_db" in str(exc)
        else:
            raise AssertionError("Positive duck_db should fail")

        # Real multi-segment mixing test on 14s silent base: intro [0, 5] + quiet gap [5, 8] + outro [8, 14] with tail & speech duck at [1.5, 3.0]
        base_wav = root / "base.wav"
        raw = root / "base.f32"
        np.zeros((sr * 14, 2), dtype=np.float32).tofile(str(raw))
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-v", "error", "-f", "f32le", "-ar", str(sr), "-ac", "2", "-i", str(raw), "-c:a", "pcm_s24le", str(base_wav)],
            check=True,
        )
        words_file = root / "words.json"
        words_file.write_text(json.dumps([[1.5, 3.0]]), encoding="utf-8")
        plan_file = root / "bgm-plan.json"
        plan_file.write_text(
            json.dumps(
                {
                    "segments": [
                        {"label": "intro", "mood": "easy-run", "start_s": 0.0, "end_s": 5.0, "target_lufs": -24.0, "duck_db": -8.0, "fade_in_s": 0.4, "fade_out_s": 0.4},
                        {"label": "outro", "mood": "outro-uplift", "start_s": 8.0, "end_s": 14.0, "target_lufs": -24.0, "duck_db": -6.0, "fade_in_s": 0.4, "preserve_tail": True},
                    ]
                }
            ),
            encoding="utf-8",
        )
        resolved = bgm_library.resolve_bgm_plan(plan_file, bgm_dir=bgm_dir)
        spec_multi = load_audio_spec("outdoor-run", bgm_segments=resolved)
        ctx = AudioContext(
            media_dir=root, table=table, fps=30, sample_rate=sr, abitrate="192k",
            cache_dir=root, program_sig="multisig", words_path=words_file, words_sig="wsig",
        )
        out_wav = root / "mixed.wav"
        res = run_bgm_stage(base_wav, out_wav, ctx, spec_multi.stage("bgm").params)
        assert res.metrics["mode"] == "multi-segment"
        assert res.metrics["segment_count"] == 2
        assert res.metrics["segments"][1]["used_tail"] is True

        raw_out = root / "mixed.f32"
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-v", "error", "-i", str(out_wav), "-ac", "2", "-ar", str(sr), "-f", "f32le", "-c:a", "pcm_f32le", str(raw_out)],
            check=True,
        )
        pcm = np.fromfile(str(raw_out), dtype=np.float32).reshape(-1, 2)
        rms = lambda t0, t1: float(np.sqrt(np.mean(pcm[int(t0 * sr) : int(t1 * sr)] ** 2)))
        r_open = rms(0.6, 1.1)     # non-speaking inside intro
        r_duck = rms(1.9, 2.7)     # speaking inside intro -> ducked -8 dB
        r_gap = rms(5.8, 7.2)      # quiet middle gap -> true silence
        r_outro = rms(9.0, 10.5)   # outro active
        assert r_open > 0.01 and r_outro > 0.01, (r_open, r_outro)
        assert r_gap < 1e-5, f"Middle gap not silent: {r_gap}"
        duck_db = 20.0 * np.log10((r_duck + 1e-12) / (r_open + 1e-12))
        assert -9.5 <= duck_db <= -6.5, f"Expected ~-8dB voice ducking, got {duck_db:.2f} dB"


def test_reusable_invalidates_on_new_card_and_export_preserves_recorded_bgm_spec() -> None:
    """Regression tests for CR P0 #1 (card overlay cache invalidation) and P0 #2 (recorded_spec reuse in final_export)."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        media, episode = _stage_tiny_episode(root)
        sr = 48000
        bgm_wav = root / "bed.wav"
        raw = root / "bed.f32"
        t = np.arange(sr * 3, dtype=np.float32) / sr
        sig = (0.12 * np.sin(2.0 * np.pi * 240.0 * t)).astype(np.float32)
        np.column_stack([sig, sig]).tofile(str(raw))
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-v", "error", "-f", "f32le", "-ar", str(sr), "-ac", "2", "-i", str(raw), "-c:a", "pcm_s24le", str(bgm_wav)],
            check=True,
        )

        # 1. Finalize with a custom multi-segment BGM spec (using noop denoise for speed)
        base = load_audio_spec(
            "outdoor-run",
            bgm_segments=[
                {
                    "label": "intro",
                    "path": str(bgm_wav),
                    "start_s": 0.0,
                    "end_s": 4.0,
                    "target_lufs": -26.0,
                    "duck_db": -6.0,
                    "fade_in_s": 0.2,
                    "fade_out_s": 0.2,
                }
            ],
        )
        fast_bgm_spec = AudioPipelineSpec(
            profile=base.profile,
            description=base.description,
            stages=tuple(StageSpec("denoise", True, {"engine": "noop"}) if s.name == "denoise" else s for s in base.stages),
            sample_rate=base.sample_rate,
            abitrate=base.abitrate,
        )
        fin1 = audio_pipeline.run_finalize(media, fast_bgm_spec, log_wall=False)
        assert audio_pipeline.final_audio_reusable(media, fast_bgm_spec)

        # P0 #2: recorded_spec preserves full BGM segments, and final_export without explicit audio flags reuses it without wiping BGM!
        restored = audio_pipeline.recorded_spec(media)
        assert restored is not None and restored.config_hash() == fast_bgm_spec.config_hash()
        assert restored.stage("bgm").enabled is True and len(restored.stage("bgm").params["segments"]) == 1

        out_mp4 = media / "2026-01-02-run-final.mp4"
        with patch.object(audio_pipeline, "run_finalize", side_effect=AssertionError("should reuse recorded BGM audio")):
            rc = final_export.main(
                [
                    "--media-dir", str(media),
                    "--episode-dir", str(episode),
                    "--out", str(out_mp4),
                    "--confirmed",
                    "--test-codec", "libx264",
                ]
            )
        assert rc == 0 and out_mp4.is_file()

        # P0 #1: Registering a graphic overlay card AFTER finalize MUST invalidate final_audio_reusable!
        table = edl.load_media(media)
        edl.add_overlay(
            table,
            {"asset": "overlays/card-1.mov", "role": "graphic", "program_start_s": 1.5, "program_end_s": 3.0},
            expect_duration_s=edl.program_duration(table),
        )
        edl.save(media, table)
        assert not audio_pipeline.final_audio_reusable(media, fast_bgm_spec)

        # Re-finalizing reuses denoise/dynamics/de_event cache while re-running sfx -> bgm -> loudnorm
        fin2 = audio_pipeline.run_finalize(media, fast_bgm_spec, log_wall=False)
        by_name = {s.name: s for s in fin2.stages}
        assert by_name["denoise"].cached is True
        assert by_name["sfx"].cached is False
        assert by_name["sfx"].metrics["card_sfx_count"] == 1
        assert audio_pipeline.final_audio_reusable(media, fast_bgm_spec)

        # Verify overlay sfx=False is preserved by program_edl.add_overlay and disables cue
        edl.add_overlay(
            table,
            {"asset": "overlays/card-1.mov", "role": "graphic", "program_start_s": 1.5, "program_end_s": 3.0, "sfx": False},
            expect_duration_s=edl.program_duration(table),
        )
        edl.save(media, table)
        assert not audio_pipeline.final_audio_reusable(media, fast_bgm_spec)
        assert AudioContext.from_media_dir(media).card_cue_times_s() == []


if __name__ == "__main__":
    test_spec_profiles_and_overrides()
    test_engine_registry()
    test_program_audio_signature_invariance()
    test_sniffle_guardrails_synthetic_waveform()
    test_de_event_skips_safely_without_words_json()
    test_stage_caching_and_final_export_reuse()
    test_xfade_still_source_invalidation_and_words_schema()
    test_recorded_profile_preserved_on_export()
    test_segment_bgm_spec_defaults_soft_knee_and_ramps()
    test_card_sfx_mixing_speech_ducking_and_toggle()
    test_bgm_library_chapter_plan_multi_segment_and_no_bgm()
    test_reusable_invalidates_on_new_card_and_export_preserves_recorded_bgm_spec()
    print("ok test_audio_pipeline")
