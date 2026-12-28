"""Declarative audio post-processing stages with pure-function contracts."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from scipy.io import wavfile
from scipy.signal import butter, sosfiltfilt

import program_edl as edl

from .context import (
    WHOOSH_PEAK_RATIO,
    AudioContext,
    is_still_image,
    load_word_spans,
    resolve_clip_path,
)
from .engines import get_engine


@dataclass(frozen=True)
class StageResult:
    name: str
    output_path: Path
    cached: bool
    elapsed_s: float
    metrics: dict[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


def probe_duration_s(path: Path) -> float:
    raw = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=nw=1:nk=1",
            str(path),
        ],
        text=True,
    ).strip()
    return float(raw)


def _has_audio_stream(path: Path) -> bool:
    if is_still_image(path.name):
        return False
    raw = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=index",
            "-of",
            "default=nw=1:nk=1",
            str(path),
        ],
        text=True,
    ).strip()
    return bool(raw)


def _atomic_move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.name}.part.{os.getpid()}")
    shutil.move(str(src), str(tmp))
    tmp.replace(dst)


def extract_raw_program_wav(ctx: AudioContext, output_wav: Path) -> StageResult:
    """Extract frame-accurate 48 kHz stereo raw program audio via edl.frame_timeline (no whoosh)."""
    t0 = time.monotonic()
    timeline = edl.frame_timeline(ctx.table, ctx.fps)
    if not timeline:
        raise ValueError("program.json has no program segments")

    clip_order: list[str] = []
    clip_to_idx: dict[str, int] = {}
    clip_silent: dict[str, bool] = {}
    inputs: list[str] = []
    for sl in timeline:
        clip = str(sl["clip"])
        if clip in clip_silent:
            continue
        clip_path = resolve_clip_path(ctx.media_dir, clip)
        if not clip_path.is_file():
            raise FileNotFoundError(f"Program clip not found: {clip_path}")
        if not _has_audio_stream(clip_path):
            clip_silent[clip] = True
        else:
            clip_silent[clip] = False
            clip_to_idx[clip] = len(clip_order)
            clip_order.append(clip)
            inputs.extend(["-i", str(clip_path)])

    counts = [0] * len(clip_order)
    for sl in timeline:
        clip = str(sl["clip"])
        if not clip_silent[clip]:
            counts[clip_to_idx[clip]] += 1

    fc: list[str] = []
    for idx, cnt in enumerate(counts):
        if cnt > 1:
            outs = "".join(f"[c{idx}a{k}]" for k in range(cnt))
            fc.append(f"[{idx}:a]asplit={cnt}{outs}")

    used = [0] * len(clip_order)
    labels: list[str] = []
    for i, sl in enumerate(timeline):
        clip = str(sl["clip"])
        dur = int(sl["frames"]) / ctx.fps
        lbl = f"[a{i}]"
        if clip_silent[clip]:
            fc.append(
                f"anullsrc=r={ctx.sample_rate}:cl=stereo,atrim=0:{dur:.6f},asetpts=PTS-STARTPTS{lbl}"
            )
        else:
            cidx = clip_to_idx[clip]
            k = used[cidx]
            used[cidx] += 1
            in_lbl = f"[c{cidx}a{k}]" if counts[cidx] > 1 else f"[{cidx}:a]"
            s0 = float(sl["src_start_s"])
            s1 = float(sl["src_end_s"])
            fc.append(
                f"{in_lbl}atrim=start={s0:.6f}:end={s1:.6f},asetpts=PTS-STARTPTS,"
                f"aformat=sample_rates={ctx.sample_rate}:channel_layouts=stereo,"
                f"aresample=async=1:first_pts=0,apad=whole_dur={dur:.6f},atrim=0:{dur:.6f}{lbl}"
            )
        labels.append(lbl)

    total_frames = int(timeline[-1]["program_start_frame"]) + int(timeline[-1]["frames"])
    has_xfade = any(int(sl["fade_frames"]) > 0 for sl in timeline[1:])
    if len(labels) == 1:
        fc.append(f"{labels[0]}anull[aout]")
    elif not has_xfade:
        fc.append(f"{''.join(labels)}concat=n={len(labels)}:v=0:a=1[aout]")
    else:
        cur = labels[0]
        for i in range(1, len(timeline)):
            fade_n = int(timeline[i]["fade_frames"])
            nxt = "[aout]" if i == len(timeline) - 1 else f"[ax{i}]"
            if fade_n > 0:
                fade_t = fade_n / ctx.fps
                fc.append(f"{cur}{labels[i]}acrossfade=d={fade_t:.6f}{nxt}")
            else:
                fc.append(f"{cur}{labels[i]}concat=n=2:v=0:a=1{nxt}")
            cur = nxt

    output_wav.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="audio-extract-") as tmp:
        tmp_dir = Path(tmp)
        fc_path = tmp_dir / "extract.fc"
        fc_path.write_text(";\n".join(fc), encoding="utf-8")
        tmp_out = tmp_dir / "raw.wav"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-v",
                "error",
                "-nostdin",
                "-filter_complex_threads",
                "2",
                *inputs,
                "-filter_complex_script",
                str(fc_path),
                "-map",
                "[aout]",
                "-ac",
                "2",
                "-ar",
                str(ctx.sample_rate),
                str(tmp_out),
            ],
            check=True,
        )
        _atomic_move(tmp_out, output_wav)

    return StageResult(
        name="extract_raw",
        output_path=output_wav,
        cached=False,
        elapsed_s=round(time.monotonic() - t0, 2),
        metrics={"segments": len(timeline), "frames": total_frames, "duration_s": round(total_frames / ctx.fps, 3)},
    )


def run_denoise_stage(in_wav: Path, out_wav: Path, ctx: AudioContext, params: dict[str, Any]) -> StageResult:
    t0 = time.monotonic()
    engine_name = str(params.get("engine", "deepfilternet3"))
    engine = get_engine(engine_name)
    res = engine.enhance(in_wav, out_wav, params)
    return StageResult(
        name="denoise",
        output_path=res.output_wav,
        cached=False,
        elapsed_s=round(time.monotonic() - t0, 2),
        metrics=res.metrics,
    )


def run_dynamics_stage(in_wav: Path, out_wav: Path, ctx: AudioContext, params: dict[str, Any]) -> StageResult:
    """Gentle highpass + non-pumping downward compressor (never boosts silence)."""
    t0 = time.monotonic()
    filters: list[str] = []
    hp = params.get("highpass_hz")
    if hp is not None and float(hp) > 0:
        filters.append(f"highpass=f={float(hp):g}")
    comp = params.get("compressor")
    if isinstance(comp, dict) and comp.get("enabled", True):
        th = float(comp.get("threshold_db", -22.0))
        ratio = float(comp.get("ratio", 2.5))
        att = float(comp.get("attack_ms", 10.0))
        rel = float(comp.get("release_ms", 150.0))
        mk = float(comp.get("makeup_db", 2.0))
        filters.append(f"acompressor=threshold={th:g}dB:ratio={ratio:g}:attack={att:g}:release={rel:g}:makeup={mk:g}")
    af = ",".join(filters) if filters else "anull"

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="audio-dyn-") as tmp:
        tmp_out = Path(tmp) / "dyn.wav"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-v",
                "error",
                "-nostdin",
                "-i",
                str(in_wav),
                "-af",
                af,
                "-ac",
                "2",
                "-ar",
                str(ctx.sample_rate),
                str(tmp_out),
            ],
            check=True,
        )
        _atomic_move(tmp_out, out_wav)

    return StageResult(
        name="dynamics",
        output_path=out_wav,
        cached=False,
        elapsed_s=round(time.monotonic() - t0, 2),
        metrics={"filter": af},
    )


def _merge_spans(
    spans: list[tuple[float, float]],
    *,
    gap: float,
    pad_l: float,
    pad_r: float,
    max_t: float,
) -> list[tuple[float, float]]:
    if not spans:
        return []
    padded = sorted((max(0.0, s - pad_l), min(max_t, e + pad_r)) for s, e in spans if e > s)
    if not padded:
        return []
    merged: list[list[float]] = [list(padded[0])]
    for s, e in padded[1:]:
        if s <= merged[-1][1] + gap:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(a, b) for a, b in merged]


def detect_sniffle_windows(
    audio: np.ndarray,
    sr: int,
    speech_spans: list[tuple[float, float]],
    params: dict[str, Any],
) -> tuple[list[tuple[float, float]], dict[str, Any]]:
    """Detect short high-frequency sniffle bursts strictly inside non-speech gaps."""
    n = len(audio)
    dur_s = n / sr
    if n < int(0.2 * sr) or not speech_spans:
        return [], {"skipped": "no_words_json" if not speech_spans else "too_short"}

    gap_merge = float(params.get("word_gap_s", 0.08))
    pad_l = float(params.get("word_pad_left_s", 0.045))
    pad_r = float(params.get("word_pad_right_s", 0.070))
    merged_speech = _merge_spans(speech_spans, gap=gap_merge, pad_l=pad_l, pad_r=pad_r, max_t=dur_s)

    gaps: list[tuple[float, float]] = []
    cur = 0.0
    for s, e in merged_speech:
        if s > cur + 0.05:
            gaps.append((cur, s))
        cur = max(cur, e)
    if cur < dur_s - 0.05:
        gaps.append((cur, dur_s))
    if not gaps:
        return [], {"gaps": 0, "windows": 0}

    mono = audio.mean(axis=1) if audio.ndim == 2 else audio
    hf_lo = float(params.get("hf_low_hz", 1500))
    hf_hi = min(float(params.get("hf_high_hz", 7000)), sr * 0.45)
    lf_lo = float(params.get("lf_low_hz", 120))
    lf_hi = float(params.get("lf_high_hz", 800))

    sos_hi = butter(4, [hf_lo, hf_hi], btype="bandpass", fs=sr, output="sos")
    sos_lo = butter(4, [lf_lo, lf_hi], btype="bandpass", fs=sr, output="sos")
    hi = sosfiltfilt(sos_hi, mono)
    lo = sosfiltfilt(sos_lo, mono)

    hop_s = 0.02
    win_s = 0.05
    hop = max(1, int(hop_s * sr))
    win = max(1, int(win_s * sr))
    n_frames = (n - win) // hop
    if n_frames <= 0:
        return [], {"gaps": len(gaps), "windows": 0}

    idx = np.arange(n_frames)[:, None] * hop + np.arange(win)[None, :]
    frames_hi = np.sqrt(np.mean(hi[idx] ** 2, axis=1) + 1e-12)
    frames_lo = np.sqrt(np.mean(lo[idx] ** 2, axis=1) + 1e-12)

    gap_mask = np.zeros(n_frames, dtype=bool)
    for gs, ge in gaps:
        gap_mask[int(gs / hop_s) : min(n_frames, int(ge / hop_s))] = True
    if not gap_mask.any():
        return [], {"gaps": len(gaps), "windows": 0}

    global_bg_hi = float(np.percentile(frames_hi[gap_mask], 30))
    local_bg = np.full(n_frames, global_bg_hi, dtype=np.float32)
    half_w = int(10.0 / hop_s)  # +/- 10s local adaptive floor
    step = int(1.0 / hop_s)
    for center in range(0, n_frames, step):
        a, b = max(0, center - half_w), min(n_frames, center + half_w)
        m = gap_mask[a:b]
        val = float(np.percentile(frames_hi[a:b][m], 30)) if int(m.sum()) >= 15 else global_bg_hi
        local_bg[center : min(n_frames, center + step)] = val

    bg_mult = float(params.get("local_bg_mult", 1.9))
    min_hi_rms = float(params.get("min_hi_rms", 0.0018))
    min_hf_ratio = float(params.get("min_hf_ratio", 0.60))
    min_dur = float(params.get("min_dur_s", 0.10))
    max_dur = float(params.get("max_dur_s", 0.75))

    hf_ratio = frames_hi / (frames_lo + 1e-6)
    is_sniff = gap_mask & (frames_hi > np.maximum(local_bg * bg_mult, min_hi_rms)) & (hf_ratio > min_hf_ratio)

    raw_events: list[tuple[float, float]] = []
    in_ev = False
    ev_s = 0
    for i, flag in enumerate(is_sniff):
        if flag and not in_ev:
            in_ev = True
            ev_s = i
        elif not flag and in_ev:
            if any(is_sniff[i : min(n_frames, i + 5)]):
                continue
            in_ev = False
            s_t = max(0.0, ev_s * hop_s - 0.03)
            e_t = min(dur_s, i * hop_s + 0.05)
            if min_dur <= (e_t - s_t) <= max_dur:
                raw_events.append((s_t, e_t))
    if in_ev:
        s_t = max(0.0, ev_s * hop_s - 0.03)
        if min_dur <= (dur_s - s_t) <= max_dur:
            raw_events.append((s_t, dur_s))

    # Strict clip to gap boundaries so speech words can NEVER be touched
    clipped: list[tuple[float, float]] = []
    for s, e in raw_events:
        for gs, ge in gaps:
            os_, oe_ = max(s, gs), min(e, ge)
            if oe_ - os_ >= max(0.08, min_dur - 0.01):
                clipped.append((os_, oe_))

    return clipped, {
        "speech_words": len(speech_spans),
        "gaps": len(gaps),
        "windows": len(clipped),
        "global_bg_hi": round(global_bg_hi, 6),
    }


def apply_hf_band_attenuation(
    audio: np.ndarray,
    sr: int,
    windows: list[tuple[float, float]],
    *,
    crossover_hz: float = 1300.0,
    atten_db: float = -15.0,
    fade_ms: float = 40.0,
) -> np.ndarray:
    """Zero-phase 2-band split: keep <crossover_hz untouched (0 dB), softly attenuate >=crossover_hz."""
    if not windows:
        return audio.copy()
    n = len(audio)
    sos_lp = butter(4, min(crossover_hz, sr * 0.45), btype="lowpass", fs=sr, output="sos")
    if audio.ndim == 2:
        low_band = np.stack([sosfiltfilt(sos_lp, audio[:, c]) for c in range(audio.shape[1])], axis=1)
    else:
        low_band = sosfiltfilt(sos_lp, audio)
    high_band = audio - low_band

    gain = np.ones(n, dtype=np.float32)
    target = float(10.0 ** (atten_db / 20.0))
    fade_n = max(1, int((fade_ms / 1000.0) * sr))
    for s, e in windows:
        i0, i1 = max(0, int(s * sr)), min(n, int(e * sr))
        if i1 <= i0:
            continue
        f = min(fade_n, (i1 - i0) // 2)
        if f > 0:
            gain[i0 : i0 + f] = np.minimum(gain[i0 : i0 + f], np.linspace(1.0, target, f, dtype=np.float32))
            gain[i0 + f : i1 - f] = np.minimum(gain[i0 + f : i1 - f], target)
            gain[i1 - f : i1] = np.minimum(gain[i1 - f : i1], np.linspace(target, 1.0, f, dtype=np.float32))
        else:
            gain[i0:i1] = np.minimum(gain[i0:i1], target)

    if audio.ndim == 2:
        return low_band + high_band * gain[:, None]
    return low_band + high_band * gain


def run_de_event_stage(in_wav: Path, out_wav: Path, ctx: AudioContext, params: dict[str, Any]) -> StageResult:
    """Guarded HF-only de-sniffle stage; safely skips if word timestamps are unavailable."""
    t0 = time.monotonic()
    sr, data = wavfile.read(in_wav)
    if data.dtype == np.int16:
        audio = data.astype(np.float32) / 32768.0
    elif data.dtype == np.int32:
        audio = data.astype(np.float32) / 2147483648.0
    else:
        audio = data.astype(np.float32)
    if audio.ndim == 1:
        audio = np.stack([audio, audio], axis=1)

    dur_s = len(audio) / sr
    speech_spans = load_word_spans(ctx.words_path)
    warnings_list: list[str] = []

    if not speech_spans:
        warnings_list.append("words.json not found; de_event safely skipped to protect speech")
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(in_wav, out_wav)
        return StageResult(
            name="de_event",
            output_path=out_wav,
            cached=False,
            elapsed_s=round(time.monotonic() - t0, 2),
            metrics={"skipped": "no_words_json", "windows": 0, "affected_s": 0.0, "affected_ratio": 0.0},
            warnings=tuple(warnings_list),
        )

    windows, det_metrics = detect_sniffle_windows(audio, sr, speech_spans, params)
    affected_s = sum(e - s for s, e in windows)
    affected_ratio = affected_s / dur_s if dur_s > 0 else 0.0
    warn_ratio = float(params.get("warn_ratio", 0.20))
    if affected_ratio > warn_ratio:
        warnings_list.append(
            f"de_event affected {affected_ratio * 100:.1f}% of duration (> {warn_ratio * 100:.0f}% threshold); check audio floor"
        )

    crossover_hz = float(params.get("crossover_hz", 1300.0))
    atten_db = float(params.get("atten_db", -15.0))
    fade_ms = float(params.get("fade_ms", 40.0))
    processed = apply_hf_band_attenuation(
        audio, sr, windows, crossover_hz=crossover_hz, atten_db=atten_db, fade_ms=fade_ms
    )

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="audio-deevent-") as tmp:
        tmp_out = Path(tmp) / "deevent.wav"
        wavfile.write(tmp_out, sr, np.clip(processed * 32767.0, -32768, 32767).astype(np.int16))
        _atomic_move(tmp_out, out_wav)

    return StageResult(
        name="de_event",
        output_path=out_wav,
        cached=False,
        elapsed_s=round(time.monotonic() - t0, 2),
        metrics={
            **det_metrics,
            "affected_s": round(affected_s, 2),
            "affected_ratio": round(affected_ratio, 4),
            "crossover_hz": crossover_hz,
            "atten_db": atten_db,
        },
        warnings=tuple(warnings_list),
    )


def generate_card_pop_samples(sr: int = 48000) -> np.ndarray:
    """Synthesize a gentle, royalty-free warm UI pop (~85ms stereo float32) for graphic card entries."""
    dur_s = 0.085
    n = max(1, int(round(dur_s * sr)))
    t = np.arange(n, dtype=np.float64) / sr
    # Subtle warm upward pitch glide D5 (587Hz) -> G5 (784Hz) in first 24ms, zero harsh HF click
    glide = 1.0 - np.exp(-t / 0.011)
    freq = 587.33 + (783.99 - 587.33) * glide
    phase = 2.0 * np.pi * np.cumsum(freq) / sr
    tone = np.sin(phase) + 0.18 * np.sin(2.0 * phase + 0.3)

    # 4ms cosine attack + exponential decay + smooth 8ms tail fade to zero
    att_n = max(1, int(round(0.004 * sr)))
    env = np.exp(-t / 0.022)
    env[:att_n] *= 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, att_n))
    tail_n = max(1, int(round(0.008 * sr)))
    env[-tail_n:] *= 0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, tail_n))

    mono = tone * env
    sos_lp = butter(2, min(2400.0, sr * 0.45), btype="lowpass", fs=sr, output="sos")
    mono = sosfiltfilt(sos_lp, mono)
    peak = float(np.max(np.abs(mono))) if mono.size else 1.0
    if peak > 1e-9:
        mono = mono * (0.45 / peak)
    # Very gentle stereo shimmer (0.4ms L/R offset)
    delay = max(1, int(round(0.0004 * sr)))
    left = mono.astype(np.float32)
    right = np.concatenate([np.zeros(delay, dtype=np.float32), left[:-delay]])
    return np.stack([left, right], axis=1)


def _decode_f32_stereo(src: Path, sr: int, tmp_dir: Path, stem: str) -> np.ndarray:
    raw = tmp_dir / f"{stem}.f32"
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-v", "error", "-nostdin",
            "-i", str(src), "-ac", "2", "-ar", str(sr),
            "-f", "f32le", "-c:a", "pcm_f32le", str(raw),
        ],
        check=True,
    )
    arr = np.fromfile(str(raw), dtype=np.float32)
    if arr.size == 0:
        return np.zeros((0, 2), dtype=np.float32)
    return arr.reshape(-1, 2)


def _write_f32_to_wav24(samples: np.ndarray, sr: int, out_wav: Path, tmp_dir: Path) -> None:
    out_f32 = tmp_dir / "out.f32"
    tmp_wav = tmp_dir / "out.wav"
    samples.astype(np.float32, copy=False).tofile(str(out_f32))
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-v", "error", "-nostdin",
            "-f", "f32le", "-ar", str(sr), "-ac", "2", "-i", str(out_f32),
            "-c:a", "pcm_s24le", str(tmp_wav),
        ],
        check=True,
    )
    _atomic_move(tmp_wav, out_wav)


def _load_or_generate_card_pop(path: Path | None, sr: int, tmp_dir: Path) -> np.ndarray:
    if path is not None and path.is_file():
        pop = _decode_f32_stereo(path, sr, tmp_dir, "card-pop")
        if pop.shape[0] > 0:
            return pop
    return generate_card_pop_samples(sr)


def run_sfx_stage(in_wav: Path, out_wav: Path, ctx: AudioContext, params: dict[str, Any]) -> StageResult:
    """Mix transition whoosh SFX and subtle graphic-card entry pops AFTER denoise."""
    t0 = time.monotonic()
    seams = ctx.whoosh_seam_frames()
    card_enabled = bool(params.get("card_sfx_enabled", True))
    card_cues = ctx.card_cue_times_s() if card_enabled else []

    if not seams and not card_cues:
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(in_wav, out_wav)
        return StageResult(
            name="sfx",
            output_path=out_wav,
            cached=False,
            elapsed_s=round(time.monotonic() - t0, 2),
            metrics={"whoosh_count": 0, "card_sfx_count": 0},
        )

    vol = float(params.get("whoosh_volume", 0.95))
    card_vol = float(params.get("card_sfx_volume", 0.22))
    card_duck_db = float(params.get("card_sfx_speech_duck_db", -3.5))
    delays: list[int] = []

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="audio-sfx-") as tmp:
        tmp_dir = Path(tmp)
        working = in_wav
        if seams:
            if not ctx.whoosh_path.is_file():
                raise FileNotFoundError(f"whoosh.wav not found for wind transition(s): {ctx.whoosh_path}")
            peak_s = probe_duration_s(ctx.whoosh_path) * WHOOSH_PEAK_RATIO
            delays = [max(0, round(((sf / ctx.fps) - peak_s) * 1000)) for sf in seams]
            if len(delays) == 1:
                fc = (
                    f"[1:a]aformat=sample_rates={ctx.sample_rate}:channel_layouts=stereo,"
                    f"adelay=delays={delays[0]}:all=1,volume={vol:.3f}[wd0];"
                    f"[0:a][wd0]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[out]"
                )
            else:
                labels = "".join(f"[w{i}]" for i in range(len(delays)))
                parts = [f"[1:a]aformat=sample_rates={ctx.sample_rate}:channel_layouts=stereo,asplit={len(delays)}{labels}"]
                mix_in = "[0:a]"
                for i, delay in enumerate(delays):
                    parts.append(f"[w{i}]adelay=delays={delay}:all=1,volume={vol:.3f}[wd{i}]")
                    mix_in += f"[wd{i}]"
                parts.append(f"{mix_in}amix=inputs={len(delays) + 1}:duration=first:dropout_transition=0:normalize=0[out]")
                fc = ";".join(parts)
            whoosh_out = tmp_dir / "whoosh.wav"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-hide_banner",
                    "-v",
                    "error",
                    "-nostdin",
                    "-i",
                    str(in_wav),
                    "-i",
                    str(ctx.whoosh_path),
                    "-filter_complex",
                    fc,
                    "-map",
                    "[out]",
                    "-ac",
                    "2",
                    "-ar",
                    str(ctx.sample_rate),
                    str(whoosh_out),
                ],
                check=True,
            )
            working = whoosh_out

        if card_cues:
            sr = int(ctx.sample_rate)
            base = _decode_f32_stereo(working, sr, tmp_dir, "base").copy()
            custom_pop = params.get("card_sfx_path")
            pop_path = Path(str(custom_pop)).expanduser().resolve() if custom_pop else getattr(ctx, "card_sfx_path", None)
            pop = _load_or_generate_card_pop(pop_path, sr, tmp_dir)
            speech_spans = load_word_spans(ctx.words_path)
            duck_lin = float(10.0 ** (card_duck_db / 20.0))
            n_base = base.shape[0]
            n_pop = pop.shape[0]
            placed: list[float] = []
            for cue_s in card_cues:
                i0 = int(round(cue_s * sr))
                if i0 < 0 or i0 >= n_base:
                    continue
                n_copy = min(n_pop, n_base - i0)
                if n_copy <= 0:
                    continue
                in_speech = any((s - 0.05) <= cue_s <= (e + 0.05) for s, e in speech_spans)
                gain = card_vol * (duck_lin if in_speech else 1.0)
                base[i0 : i0 + n_copy] += pop[:n_copy] * np.float32(gain)
                placed.append(cue_s)
            base = _soft_knee_limit(base, knee=0.78, ceiling=0.87)
            _write_f32_to_wav24(base, sr, out_wav, tmp_dir)
        else:
            placed = []
            _atomic_move(working, out_wav)

    return StageResult(
        name="sfx",
        output_path=out_wav,
        cached=False,
        elapsed_s=round(time.monotonic() - t0, 2),
        metrics={
            "whoosh_count": len(delays),
            "delays_ms": delays,
            "volume": vol,
            "card_sfx_count": len(placed),
            "card_cue_times_s": placed,
            "card_sfx_volume": card_vol,
        },
    )


def run_bgm_stage(in_wav: Path, out_wav: Path, ctx: AudioContext, params: dict[str, Any]) -> StageResult:
    """Mix subtle mid-scooped AI BGM bed (supports full-program bed, single segment, or multi-segment chapter plan)."""
    t0 = time.monotonic()
    segments = params.get("segments")
    if isinstance(segments, list) and segments:
        return _run_multi_segment_bgm_stage(in_wav, out_wav, ctx, params, segments, t0)
    bgm_raw = params.get("path")
    if not bgm_raw:
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(in_wav, out_wav)
        return StageResult(
            name="bgm",
            output_path=out_wav,
            cached=False,
            elapsed_s=round(time.monotonic() - t0, 2),
            metrics={"skipped": "no_bgm_path"},
        )
    bgm_path = Path(str(bgm_raw)).expanduser().resolve()
    if not bgm_path.is_file():
        raise FileNotFoundError(f"BGM file not found: {bgm_path}")

    dur_s = probe_duration_s(in_wav)
    start_s = params.get("start_s")
    if start_s is not None:
        return _run_segment_bgm_stage(in_wav, out_wav, ctx, params, bgm_path, float(start_s), dur_s, t0)

    target_lufs = float(params.get("target_lufs", -33.0))
    hp = float(params.get("highpass_hz", 80))
    lp = float(params.get("lowpass_hz", 9000))
    scoop_hz = float(params.get("voice_scoop_hz", 1600))
    scoop_db = float(params.get("voice_scoop_db", -4.0))
    fade_in = float(params.get("fade_in_s", 1.2))
    fade_out = float(params.get("fade_out_s", 1.5))
    fade_out_st = max(0.0, dur_s - fade_out)

    bgm_filter = (
        f"[1:a]atrim=0:{dur_s:.3f},asetpts=PTS-STARTPTS,"
        f"highpass=f={hp:g},lowpass=f={lp:g},"
        f"equalizer=f={scoop_hz:g}:t=q:w=0.8:g={scoop_db:g},"
        f"loudnorm=I={target_lufs:g}:TP=-6:LRA=7,"
        f"afade=t=in:st=0:d={fade_in:g},afade=t=out:st={fade_out_st:.3f}:d={fade_out:g}[bgm];"
        f"[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
        f"alimiter=limit=-1.2dB:attack=5:release=50[out]"
    )

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="audio-bgm-") as tmp:
        tmp_out = Path(tmp) / "bgm.wav"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-v",
                "error",
                "-nostdin",
                "-i",
                str(in_wav),
                "-stream_loop",
                "-1",
                "-i",
                str(bgm_path),
                "-filter_complex",
                bgm_filter,
                "-map",
                "[out]",
                "-ac",
                "2",
                "-ar",
                str(ctx.sample_rate),
                str(tmp_out),
            ],
            check=True,
        )
        _atomic_move(tmp_out, out_wav)

    return StageResult(
        name="bgm",
        output_path=out_wav,
        cached=False,
        elapsed_s=round(time.monotonic() - t0, 2),
        metrics={"path": str(bgm_path), "target_lufs": target_lufs, "voice_scoop_db": scoop_db},
    )


def _merge_speech_windows(
    words: list[Any],
    win_start: float,
    win_end: float,
    *,
    pad_l: float = 0.22,
    pad_r: float = 0.30,
    merge_gap: float = 0.90,
) -> list[tuple[float, float]]:
    spans: list[tuple[float, float]] = []
    for w in words:
        if isinstance(w, dict):
            s = float(w.get("start", 0.0))
            e = float(w.get("end", 0.0))
        else:
            s, e = float(w[0]), float(w[1])
        if e <= win_start or s >= win_end or e <= s:
            continue
        spans.append((max(win_start, s - pad_l), min(win_end, e + pad_r)))
    if not spans:
        return []
    spans.sort()
    merged = [spans[0]]
    for s, e in spans[1:]:
        ps, pe = merged[-1]
        if s - pe <= merge_gap:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _soft_knee_limit(samples, *, knee: float = 0.78, ceiling: float = 0.87):
    """Leave samples with |x| <= knee untouched; softly compress peaks above knee toward ceiling."""
    import numpy as np

    abs_x = np.abs(samples)
    if not samples.size or float(np.max(abs_x)) <= knee:
        return samples
    headroom = max(ceiling - knee, 1e-6)
    excess = np.maximum(abs_x - knee, 0.0)
    limited = knee + headroom * np.tanh(excess / headroom)
    return np.where(abs_x > knee, np.sign(samples) * limited, samples).astype(np.float32, copy=False)


def _run_segment_bgm_stage(
    in_wav: Path,
    out_wav: Path,
    ctx: AudioContext,
    params: dict[str, Any],
    bgm_path: Path,
    start_s: float,
    dur_s: float,
    t0: float,
) -> StageResult:
    """Place a pre-cut BGM once at start_s with pure constant gain (preserving natural tail, zero fade-out)
    and smooth voice-aware ducking during any spoken lines inside the BGM window."""
    import math
    import numpy as np

    target_lufs = float(params.get("target_lufs", -18.5))
    duck_db = float(params.get("duck_db", -8.0))
    ambient_atten_db = float(params.get("ambient_atten_db", -5.0))
    ramp_s = 0.22

    # Measure integrated loudness of the BGM (pure constant gain keeps tail decay pristine!)
    meas = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-i", str(bgm_path),
            "-af", "loudnorm=I=-16:TP=-1.5:LRA=7:print_format=json",
            "-f", "null", "-",
        ],
        capture_output=True, text=True, check=True,
    )
    info = _parse_loudnorm_json(meas.stderr)
    try:
        in_lufs = float(info["input_i"])
    except (KeyError, ValueError):
        in_lufs = float("-inf")
    if math.isfinite(in_lufs):
        gain_db = max(-40.0, min(24.0, target_lufs - in_lufs))
    else:
        gain_db = 0.0
    gain_lin = 10.0 ** (gain_db / 20.0)

    # Decode both base & BGM to raw float32 stereo PCM at ctx.sample_rate (no external soundfile dep!)
    sr = int(ctx.sample_rate)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="audio-segbgm-") as tmp:
        base_f32 = Path(tmp) / "base.f32"
        bgm_f32 = Path(tmp) / "bgm.f32"
        out_f32 = Path(tmp) / "out.f32"
        for src, dst in ((in_wav, base_f32), (bgm_path, bgm_f32)):
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-v", "error", "-nostdin",
                    "-i", str(src), "-ac", "2", "-ar", str(sr),
                    "-f", "f32le", "-c:a", "pcm_f32le", str(dst),
                ],
                check=True,
            )
        base = np.fromfile(str(base_f32), dtype=np.float32).reshape(-1, 2)
        bgm = np.fromfile(str(bgm_f32), dtype=np.float32).reshape(-1, 2)

        n_base = base.shape[0]
        i0 = max(0, int(round(start_s * sr)))
        n_bgm = min(bgm.shape[0], max(0, n_base - i0))
        bgm_dur_s = n_bgm / sr

        # Build smooth voice-ducking envelope on [start_s, start_s + bgm_dur_s]
        raw_words = getattr(ctx, "words", None)
        if raw_words is None:
            from audio.context import load_word_spans
            raw_words = load_word_spans(getattr(ctx, "words_path", None))
        speech_wins = _merge_speech_windows(raw_words or [], start_s, start_s + bgm_dur_s)
        bgm_env = np.ones(n_bgm, dtype=np.float32) * np.float32(gain_lin)
        # Mildly tuck raw ambient road/footstep noise during non-speaking music moments
        amb_lin = 10.0 ** (ambient_atten_db / 20.0)
        base_env = np.ones(n_bgm, dtype=np.float32) * np.float32(amb_lin)

        # Smooth 0.25s lead-in from 1.0 -> amb_lin so ambient floor never hard-steps at start_s
        lead_n = min(int(round(0.25 * sr)), n_bgm)
        if lead_n > 0:
            lead_c = 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, lead_n, dtype=np.float32))
            base_env[:lead_n] = 1.0 - (1.0 - amb_lin) * lead_c

        # Keep natural base volume on the last 4.5s (soft reverb tail)
        tail_keep_s = 4.5
        if bgm_dur_s > tail_keep_s:
            tk0 = int(round((bgm_dur_s - tail_keep_s) * sr))
            tk_r = min(int(round(1.5 * sr)), n_bgm - tk0)
            if tk_r > 0:
                ramp = 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, tk_r, dtype=np.float32))
                base_env[tk0 : tk0 + tk_r] = np.maximum(
                    base_env[tk0 : tk0 + tk_r],
                    amb_lin + (1.0 - amb_lin) * ramp,
                )
                base_env[tk0 + tk_r :] = 1.0

        duck_lin = 10.0 ** (duck_db / 20.0)
        ramp_n = max(1, int(round(ramp_s * sr)))
        for ws, we in speech_wins:
            a = max(0, int(round((ws - start_s) * sr)))
            b = min(n_bgm, int(round((we - start_s) * sr)))
            if b <= a:
                continue
            # Smoothly duck BGM and restore full voice volume on [a, b]
            bgm_env[a:b] = np.float32(gain_lin * duck_lin)
            base_env[a:b] = 1.0
            # Left ramp
            rl = min(ramp_n, a)
            if rl > 0:
                c = 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, rl, dtype=np.float32))
                bgm_env[a - rl : a] = np.minimum(
                    bgm_env[a - rl : a],
                    np.float32(gain_lin) * (1.0 - (1.0 - duck_lin) * c),
                )
                base_env[a - rl : a] = np.maximum(
                    base_env[a - rl : a],
                    amb_lin + (1.0 - amb_lin) * c,
                )
            # Right ramp
            rr = min(ramp_n, n_bgm - b)
            if rr > 0:
                c = 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, rr, dtype=np.float32))
                bgm_env[b : b + rr] = np.minimum(
                    bgm_env[b : b + rr],
                    np.float32(gain_lin) * (duck_lin + (1.0 - duck_lin) * c),
                )
                base_env[b : b + rr] = np.maximum(
                    base_env[b : b + rr],
                    1.0 - (1.0 - amb_lin) * c,
                )

        if n_bgm > 0:
            seg = base[i0 : i0 + n_bgm] * base_env[:, None] + bgm[:n_bgm] * bgm_env[:, None]
            # Soft-knee peak limiter at -1.2 dBFS (0.87); leaves normal voice levels untouched
            base[i0 : i0 + n_bgm] = _soft_knee_limit(seg, knee=0.78, ceiling=0.87)

        tmp_out = Path(tmp) / "bgm.wav"
        base.astype(np.float32, copy=False).tofile(str(out_f32))
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-v", "error", "-nostdin",
                "-f", "f32le", "-ar", str(sr), "-ac", "2", "-i", str(out_f32),
                "-c:a", "pcm_s24le", str(tmp_out),
            ],
            check=True,
        )
        _atomic_move(tmp_out, out_wav)

    return StageResult(
        name="bgm",
        output_path=out_wav,
        cached=False,
        elapsed_s=round(time.monotonic() - t0, 2),
        metrics={
            "path": str(bgm_path),
            "mode": "segment",
            "start_s": round(start_s, 3),
            "bgm_dur_s": round(bgm_dur_s, 3),
            "in_lufs": round(in_lufs, 2) if math.isfinite(in_lufs) else None,
            "target_lufs": target_lufs,
            "gain_db": round(gain_db, 2),
            "duck_windows": len(speech_wins),
        },
    )


def _measure_lufs(wav_path: Path) -> float:
    import math

    meas = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-i", str(wav_path),
            "-af", "loudnorm=I=-16:TP=-1.5:LRA=7:print_format=json",
            "-f", "null", "-",
        ],
        capture_output=True, text=True, check=True,
    )
    info = _parse_loudnorm_json(meas.stderr)
    try:
        val = float(info["input_i"])
    except (KeyError, ValueError):
        return float("-inf")
    return val if math.isfinite(val) else float("-inf")


def _prepare_segment_bgm_wav(
    seg: dict[str, Any],
    *,
    seg_dur_s: float,
    sr: int,
    tmp_dir: Path,
    idx: int,
    default_hp: float,
    default_lp: float,
    default_scoop_hz: float,
    default_scoop_db: float,
) -> tuple[Path, bool]:
    """Build EQ'd & loop/tail-stitched stereo WAV for one BGM segment. Returns (wav_path, used_tail)."""
    bgm_path = Path(str(seg["path"])).expanduser().resolve()
    if not bgm_path.is_file():
        raise FileNotFoundError(f"BGM segment #{idx} file not found: {bgm_path}")

    hp = float(seg.get("highpass_hz", default_hp))
    lp = float(seg.get("lowpass_hz", default_lp))
    scoop_hz = float(seg.get("voice_scoop_hz", default_scoop_hz))
    scoop_db = float(seg.get("voice_scoop_db", default_scoop_db))
    eq_chain = (
        f"highpass=f={hp:g},lowpass=f={lp:g},"
        f"equalizer=f={scoop_hz:g}:t=q:w=0.8:g={scoop_db:g}"
    )
    out_seg = tmp_dir / f"seg-{idx:02d}.wav"

    tail_raw = seg.get("tail_path")
    preserve_tail = bool(seg.get("preserve_tail", False))
    tail_path = Path(str(tail_raw)).expanduser().resolve() if tail_raw else None
    if preserve_tail and tail_path is not None and tail_path.is_file():
        try:
            tail_dur = probe_duration_s(tail_path)
        except Exception as exc:
            raise ValueError(f"Unreadable BGM tail file {tail_path}: {exc}") from exc
        loop_bar_s = float(seg.get("loop_bar_s") or 0.0)
        loop_need = seg_dur_s - tail_dur
        can_use_tail = False
        if loop_bar_s > 0:
            # 严格按完整和声循环网格对齐；若区段放不下 1 个完整循环 + Tail，则退回纯循环+柔和淡出，绝不在和弦中途硬切
            if loop_need >= loop_bar_s:
                loop_need = int(loop_need // loop_bar_s) * loop_bar_s
                can_use_tail = loop_need >= 1.0
        elif loop_need >= 1.0:
            can_use_tail = True

        if can_use_tail:
            # 15ms 极短三角交叉淡化消除 Loop 混响尾与 Tail 起点的微咔哒
            xfade_s = 0.015
            loop_trim = loop_need + xfade_s
            fc = (
                f"[0:a]atrim=0:{loop_trim:.6f},asetpts=PTS-STARTPTS,"
                f"aformat=sample_rates={sr}:channel_layouts=stereo[lp];"
                f"[1:a]asetpts=PTS-STARTPTS,"
                f"aformat=sample_rates={sr}:channel_layouts=stereo[tl];"
                f"[lp][tl]acrossfade=d={xfade_s:.3f}:c1=tri:c2=tri,{eq_chain}[out]"
            )
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-v", "error", "-nostdin",
                    "-stream_loop", "-1", "-i", str(bgm_path),
                    "-i", str(tail_path),
                    "-filter_complex", fc,
                    "-map", "[out]",
                    "-ac", "2", "-ar", str(sr), "-c:a", "pcm_s24le",
                    str(out_seg),
                ],
                check=True,
            )
            return out_seg, True

    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-v", "error", "-nostdin",
            "-stream_loop", "-1", "-i", str(bgm_path),
            "-af", f"atrim=0:{seg_dur_s:.6f},asetpts=PTS-STARTPTS,{eq_chain}",
            "-ac", "2", "-ar", str(sr), "-c:a", "pcm_s24le",
            str(out_seg),
        ],
        check=True,
    )
    return out_seg, False


def _run_multi_segment_bgm_stage(
    in_wav: Path,
    out_wav: Path,
    ctx: AudioContext,
    params: dict[str, Any],
    segments: list[dict[str, Any]],
    t0: float,
) -> StageResult:
    """Mix a multi-segment chapter BGM plan with EQ voice scoop, speech ducking, and optional natural tails."""
    import math

    sr = int(ctx.sample_rate)
    default_hp = float(params.get("highpass_hz", 80.0))
    default_lp = float(params.get("lowpass_hz", 9000.0))
    default_scoop_hz = float(params.get("voice_scoop_hz", 1600.0))
    default_scoop_db = float(params.get("voice_scoop_db", -4.0))
    ramp_s = 0.22

    raw_words = getattr(ctx, "words", None)
    if raw_words is None:
        raw_words = load_word_spans(getattr(ctx, "words_path", None))

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    seg_metrics: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="audio-multibgm-") as tmp:
        tmp_dir = Path(tmp)
        base = _decode_f32_stereo(in_wav, sr, tmp_dir, "base").copy()
        n_base = base.shape[0]
        dur_s = n_base / sr if sr > 0 else 0.0
        bgm_mix = np.zeros_like(base, dtype=np.float32)
        base_env = np.ones(n_base, dtype=np.float32)

        for idx, seg in enumerate(segments):
            start_s = max(0.0, float(seg.get("start_s", 0.0)))
            if start_s >= dur_s:
                continue
            raw_end = seg.get("end_s")
            if raw_end is None:
                src_dur = probe_duration_s(Path(str(seg["path"])).expanduser().resolve())
                end_s = min(dur_s, start_s + src_dur)
            else:
                end_s = min(dur_s, float(raw_end))
            seg_dur_s = end_s - start_s
            if seg_dur_s <= 0.1:
                continue

            prepared_wav, used_tail = _prepare_segment_bgm_wav(
                seg,
                seg_dur_s=seg_dur_s,
                sr=sr,
                tmp_dir=tmp_dir,
                idx=idx,
                default_hp=default_hp,
                default_lp=default_lp,
                default_scoop_hz=default_scoop_hz,
                default_scoop_db=default_scoop_db,
            )
            in_lufs = _measure_lufs(prepared_wav)
            target_lufs = float(seg.get("target_lufs", params.get("target_lufs", -28.0)))
            gain_db = max(-40.0, min(24.0, target_lufs - in_lufs)) if math.isfinite(in_lufs) else 0.0
            gain_lin = float(10.0 ** (gain_db / 20.0))

            seg_pcm = _decode_f32_stereo(prepared_wav, sr, tmp_dir, f"seg-{idx:02d}")
            if seg_pcm.shape[0] == 0:
                continue
            actual_start_s = start_s
            if used_tail and bool(seg.get("align_end", False)):
                prep_dur_s = seg_pcm.shape[0] / sr
                if prep_dur_s < seg_dur_s:
                    actual_start_s = max(start_s, end_s - prep_dur_s)
            i0 = max(0, int(round(actual_start_s * sr)))
            i_end_cap = min(n_base, int(round(end_s * sr)))
            n_seg = min(seg_pcm.shape[0], max(0, i_end_cap - i0))
            if n_seg <= 0:
                continue
            actual_dur_s = n_seg / sr

            env = np.ones(n_seg, dtype=np.float32) * np.float32(gain_lin)
            duck_db = min(0.0, float(seg.get("duck_db", -6.0)))
            duck_lin = float(10.0 ** (duck_db / 20.0))
            speech_wins = _merge_speech_windows(raw_words or [], actual_start_s, actual_start_s + actual_dur_s)
            ramp_n = max(1, int(round(ramp_s * sr)))

            # Optional ambient attenuation during non-speaking music moments (smooth fade-in and fade-out)
            amb_db = float(seg.get("ambient_atten_db", 0.0))
            local_base_env = np.ones(n_seg, dtype=np.float32)
            if amb_db < -0.1:
                amb_lin = float(10.0 ** (amb_db / 20.0))
                local_base_env[:] = amb_lin
                edge_n = min(int(round(0.25 * sr)), n_seg // 2)
                if edge_n > 0:
                    c_in = 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, edge_n, dtype=np.float32))
                    local_base_env[:edge_n] = 1.0 - (1.0 - amb_lin) * c_in
                    c_out = 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, edge_n, dtype=np.float32))
                    local_base_env[-edge_n:] = np.maximum(local_base_env[-edge_n:], amb_lin + (1.0 - amb_lin) * c_out)

            for ws, we in speech_wins:
                a = max(0, int(round((ws - actual_start_s) * sr)))
                b = min(n_seg, int(round((we - actual_start_s) * sr)))
                if b <= a:
                    continue
                env[a:b] = np.minimum(env[a:b], np.float32(gain_lin * duck_lin))
                local_base_env[a:b] = 1.0
                rl = min(ramp_n, a)
                if rl > 0:
                    c = 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, rl, dtype=np.float32))
                    env[a - rl : a] = np.minimum(env[a - rl : a], np.float32(gain_lin) * (1.0 - (1.0 - duck_lin) * c))
                    if amb_db < -0.1:
                        amb_lin = float(10.0 ** (amb_db / 20.0))
                        local_base_env[a - rl : a] = np.maximum(local_base_env[a - rl : a], amb_lin + (1.0 - amb_lin) * c)
                rr = min(ramp_n, n_seg - b)
                if rr > 0:
                    c = 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, rr, dtype=np.float32))
                    env[b : b + rr] = np.minimum(env[b : b + rr], np.float32(gain_lin) * (duck_lin + (1.0 - duck_lin) * c))
                    if amb_db < -0.1:
                        amb_lin = float(10.0 ** (amb_db / 20.0))
                        local_base_env[b : b + rr] = np.maximum(local_base_env[b : b + rr], 1.0 - (1.0 - amb_lin) * c)

            # Smooth cosine fade-in and (when no natural tail is used) cosine fade-out
            fade_in_s = max(0.0, float(seg.get("fade_in_s", 1.0)))
            fade_out_s = 0.0 if used_tail else max(0.0, float(seg.get("fade_out_s", 2.0)))
            fi_n = min(int(round(fade_in_s * sr)), n_seg // 2)
            if fi_n > 0:
                env[:fi_n] *= 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, fi_n, dtype=np.float32))
            fo_n = min(int(round(fade_out_s * sr)), n_seg // 2)
            if fo_n > 0:
                env[-fo_n:] *= 0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, fo_n, dtype=np.float32))

            bgm_mix[i0 : i0 + n_seg] += seg_pcm[:n_seg] * env[:, None]
            if amb_db < -0.1:
                base_env[i0 : i0 + n_seg] = np.minimum(base_env[i0 : i0 + n_seg], local_base_env)

            seg_metrics.append(
                {
                    "label": str(seg.get("label") or Path(str(seg["path"])).stem),
                    "path": str(seg["path"]),
                    "start_s": round(actual_start_s, 3),
                    "end_s": round(actual_start_s + actual_dur_s, 3),
                    "target_lufs": target_lufs,
                    "in_lufs": round(in_lufs, 2) if math.isfinite(in_lufs) else None,
                    "gain_db": round(gain_db, 2),
                    "duck_db": duck_db,
                    "duck_windows": len(speech_wins),
                    "used_tail": used_tail,
                }
            )

        mixed = _soft_knee_limit(base * base_env[:, None] + bgm_mix, knee=0.78, ceiling=0.87)
        _write_f32_to_wav24(mixed, sr, out_wav, tmp_dir)

    return StageResult(
        name="bgm",
        output_path=out_wav,
        cached=False,
        elapsed_s=round(time.monotonic() - t0, 2),
        metrics={"mode": "multi-segment", "segment_count": len(seg_metrics), "segments": seg_metrics},
    )


def _parse_loudnorm_json(stderr: str) -> dict[str, str]:
    matches = list(re.finditer(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr, re.S))
    if not matches:
        raise RuntimeError("loudnorm pass 1 did not emit JSON summary")
    data = json.loads(matches[-1].group(0))
    return {k: str(v) for k, v in data.items()}


def _parse_loudnorm_summary(stderr: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, pat in (
        ("output_i", r"Output Integrated:\s*([-\d.]+)"),
        ("output_tp", r"Output True Peak:\s*([-\d.]+)"),
        ("output_lra", r"Output LRA:\s*([-\d.]+)"),
    ):
        m = re.search(pat, stderr)
        if m:
            out[key] = m.group(1)
    return out


def run_loudnorm_stage(in_wav: Path, out_m4a: Path, ctx: AudioContext, params: dict[str, Any]) -> StageResult:
    """Two-pass linear loudnorm -> 48 kHz stereo AAC m4a."""
    t0 = time.monotonic()
    target_i = float(params.get("integrated_lufs", -16.0))
    target_tp = float(params.get("true_peak_db", -1.5))
    target_lra = float(params.get("lra", 7.0))

    p1 = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(in_wav),
            "-af",
            f"loudnorm=I={target_i:g}:TP={target_tp:g}:LRA={target_lra:g}:print_format=json",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    measured = _parse_loudnorm_json(p1.stderr)

    ln2 = (
        f"loudnorm=I={target_i:g}:TP={target_tp:g}:LRA={target_lra:g}"
        f":measured_I={measured['input_i']}:measured_TP={measured['input_tp']}"
        f":measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}"
        f":offset={measured['target_offset']}:linear=true:print_format=summary,"
        f"aformat=sample_rates={ctx.sample_rate}:channel_layouts=stereo"
    )
    out_m4a.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="audio-ln-") as tmp:
        tmp_out = Path(tmp) / "program-audio.m4a"
        p2 = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-nostdin",
                "-i",
                str(in_wav),
                "-af",
                ln2,
                "-c:a",
                "aac",
                "-b:a",
                ctx.abitrate,
                "-ar",
                str(ctx.sample_rate),
                "-f",
                "mp4",
                str(tmp_out),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        _atomic_move(tmp_out, out_m4a)

    summary = _parse_loudnorm_summary(p2.stderr)
    return StageResult(
        name="loudnorm",
        output_path=out_m4a,
        cached=False,
        elapsed_s=round(time.monotonic() - t0, 2),
        metrics={"measured": measured, **summary},
    )


STAGE_RUNNERS = {
    "denoise": run_denoise_stage,
    "dynamics": run_dynamics_stage,
    "de_event": run_de_event_stage,
    "sfx": run_sfx_stage,
    "bgm": run_bgm_stage,
    "loudnorm": run_loudnorm_stage,
}
