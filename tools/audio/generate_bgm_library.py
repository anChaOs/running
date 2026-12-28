#!/usr/bin/env python3
"""生成零版权原创器乐 BGM 曲库（48kHz/24-bit WAV Loop + Tail）与 manifest.json，以及 card-pop.wav。

严格遵循 knowledge/production/背景音乐制作流程.md 的声学规范，面向「严肃业余跑者的破三实验室」现代干脆节奏感：
  - 纯器乐、零人声/零黑胶底噪/零刺耳高频沙锤
  - 紧致有弹性的电子底鼓 + 干脆反拍击打 + 切分滤波贝斯 + 利落合成器/电钢拨弦 + 轻微底鼓侧链呼吸感
  - Mid/Side 声场让位（低频居中、和声/拨弦展开两侧），主动避让 1–3.5 kHz 口播核心区
  - 无缝 wrap-around 循环体（零咔哒）+ 独立自然混响尾音（Tail）
  - 统一母带标定至 -15 LUFS / <= -1.5 dBTP（48kHz / 24-bit 立体声 WAV）

用法：
  python tools/audio/generate_bgm_library.py
  python tools/audio/generate_bgm_library.py --bgm-dir ~/Movies/running-content/.bgm --force --write-card-sfx
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from scipy.signal import butter, sosfiltfilt

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from audio.bgm_library import DEFAULT_BGM_DIR, MANIFEST_NAME  # noqa: E402
from audio.context import CARD_SFX_PATH  # noqa: E402
from audio.stages import generate_card_pop_samples  # noqa: E402

SR = 48000
SH = ZoneInfo("Asia/Shanghai")


def _midi_to_hz(midi: float) -> float:
    return 440.0 * (2.0 ** ((midi - 69.0) / 12.0))


def _soft_env(n: int, sr: int, att_s: float, dec_s: float, rel_s: float = 0.02) -> np.ndarray:
    t = np.arange(n, dtype=np.float64) / sr
    env = np.exp(-t / max(dec_s, 1e-3))
    att_n = min(n, max(1, int(round(att_s * sr))))
    env[:att_n] *= 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, att_n))
    rel_n = min(n, max(1, int(round(rel_s * sr))))
    env[-rel_n:] *= 0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, rel_n))
    return env


def _synth_punchy_kick(sr: int, vel: float = 0.78) -> np.ndarray:
    """Tight, punchy modern electronic kick (fast 175Hz->48Hz sweep + subtle click body, zero mud)."""
    dur_s = 0.18
    n = int(round(dur_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    freq = 48.0 + 130.0 * np.exp(-t / 0.014)
    phase = 2.0 * np.pi * np.cumsum(freq) / sr
    body = np.sin(phase) + 0.16 * np.tanh(1.8 * np.sin(phase)) * np.exp(-t / 0.025)
    # Controlled punch transient centered around 240Hz (audible on phone speakers without harsh HF)
    punch = 0.28 * np.sin(2.0 * np.pi * 240.0 * t) * np.exp(-t / 0.008)
    env = _soft_env(n, sr, att_s=0.002, dec_s=0.068, rel_s=0.02)
    return (body + punch) * env * vel * 0.44


def _synth_crisp_backbeat(sr: int, vel: float = 0.42, seed: int = 7) -> np.ndarray:
    """Dry, tight modern rim/clap backbeat (band-limited 480-2400Hz, 55ms, zero long hiss)."""
    dur_s = 0.065
    n = int(round(dur_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    rng = np.random.default_rng(seed)
    noise = rng.standard_normal(n)
    sos_bp = butter(3, [650.0 / (sr / 2.0), 2500.0 / (sr / 2.0)], btype="bandpass", output="sos")
    snap = sosfiltfilt(sos_bp, noise)
    # Subtle micro-double-hit feel (10ms flam) like a restrained studio clap/rim
    flam = int(round(0.009 * sr))
    snap_env = np.exp(-t / 0.015)
    if flam < n:
        snap_env[flam:] += 0.55 * np.exp(-(t[flam:] - 0.009) / 0.018)
    wood = np.sin(2.0 * np.pi * 430.0 * t) * np.exp(-t / 0.012)
    sig = snap * snap_env * 0.55 + wood * 0.45
    att_n = max(1, int(round(0.0015 * sr)))
    sig[:att_n] *= np.linspace(0.0, 1.0, att_n)
    rel_n = max(1, int(round(0.010 * sr)))
    sig[-rel_n:] *= 0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, rel_n))
    peak = float(np.max(np.abs(sig))) + 1e-9
    return (sig / peak) * vel * 0.30


def _synth_tight_tick(sr: int, vel: float = 0.20, bright: bool = False) -> np.ndarray:
    """Short 24ms muted percussive pulse tick (keeps forward motion without metallic shaker hiss)."""
    dur_s = 0.028
    n = int(round(dur_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    f1 = 1180.0 if bright else 760.0
    f2 = 1780.0 if bright else 1140.0
    tone = 0.72 * np.sin(2.0 * np.pi * f1 * t) + 0.28 * np.sin(2.0 * np.pi * f2 * t)
    env = _soft_env(n, sr, att_s=0.0012, dec_s=0.0085, rel_s=0.006)
    return tone * env * vel * 0.24


def _synth_driving_bass(midi: float, dur_s: float, sr: int, vel: float = 0.80, punch: float = 0.8) -> np.ndarray:
    """Tight, bouncy synth pluck bass with harmonic filter sweep (cuts cleanly on phone speakers)."""
    n = max(1, int(round(dur_s * sr)))
    t = np.arange(n, dtype=np.float64) / sr
    f0 = _midi_to_hz(midi)
    # Time-varying harmonic richness emulating resonant lowpass pluck envelope
    filt_env = np.exp(-t / 0.075) * punch
    wave = (
        1.00 * np.sin(2.0 * np.pi * f0 * t)
        + (0.42 + 0.38 * filt_env) * np.sin(2.0 * np.pi * (2.0 * f0) * t)
        + (0.14 + 0.30 * filt_env) * np.sin(2.0 * np.pi * (3.0 * f0) * t)
        + (0.04 + 0.16 * filt_env) * np.sin(2.0 * np.pi * (4.0 * f0) * t)
    )
    wave = np.tanh(wave * 1.15)
    env = _soft_env(n, sr, att_s=0.004, dec_s=max(0.14, dur_s * 0.72), rel_s=min(0.035, dur_s * 0.22))
    return wave * env * vel * 0.30


def _synth_synth_pluck(midi: float, dur_s: float, sr: int, vel: float = 0.62, brightness: float = 0.75) -> np.ndarray:
    """Crisp, modern muted synth pluck / staccato electric keys (rhythmic, energetic, never mushy)."""
    n = max(1, int(round(dur_s * sr)))
    t = np.arange(n, dtype=np.float64) / sr
    f0 = _midi_to_hz(midi)
    br = np.exp(-t / 0.085) * brightness
    # Slight dual-oscillator warmth + crisp harmonic attack
    osc = (
        0.55 * np.sin(2.0 * np.pi * f0 * t)
        + 0.45 * np.sin(2.0 * np.pi * (f0 * 1.0025) * t + 0.4)
        + (0.28 + 0.36 * br) * np.sin(2.0 * np.pi * (2.0 * f0) * t)
        + (0.08 + 0.22 * br) * np.sin(2.0 * np.pi * (3.0 * f0) * t)
        + (0.12 * br) * np.sin(2.0 * np.pi * (4.0 * f0) * t) * np.exp(-t / 0.035)
    )
    env = _soft_env(n, sr, att_s=0.0035, dec_s=max(0.12, dur_s * 0.52), rel_s=min(0.04, dur_s * 0.25))
    return osc * env * vel * 0.24


def _synth_chord_stab(midis: list[float], dur_s: float, sr: int, vel: float = 0.50, brightness: float = 0.7) -> tuple[np.ndarray, np.ndarray]:
    """Rhythmic wide-stereo chord stab (short, springy, keeps center open for voice)."""
    n = max(1, int(round(dur_s * sr)))
    left = np.zeros(n, dtype=np.float64)
    right = np.zeros(n, dtype=np.float64)
    norm = max(1.0, len(midis) * 0.95)
    for idx, m in enumerate(midis):
        voice = _synth_synth_pluck(m, dur_s, sr, vel=vel / norm, brightness=brightness)
        pan = -0.65 if (idx % 2 == 0) else 0.65
        angle = (pan + 1.0) * math.pi / 4.0
        left += voice * math.cos(angle)
        right += voice * math.sin(angle)
    return left, right


def _synth_light_pad(midis: list[float], dur_s: float, sr: int, vel: float = 0.22) -> tuple[np.ndarray, np.ndarray]:
    """Thin, airy side-only warm glue pad (kept quiet so rhythm & plucks stay front-and-center)."""
    n = max(1, int(round(dur_s * sr)))
    t = np.arange(n, dtype=np.float64) / sr
    left = np.zeros(n, dtype=np.float64)
    right = np.zeros(n, dtype=np.float64)
    for idx, m in enumerate(midis):
        f0 = _midi_to_hz(m)
        det = 0.003 * (1.0 if idx % 2 == 0 else -1.0)
        left += np.sin(2.0 * np.pi * f0 * (1.0 + det) * t + idx * 0.8)
        right += np.sin(2.0 * np.pi * f0 * (1.0 - det) * t + idx * 1.5 + 1.1)
    norm = max(1.0, len(midis) * 1.15)
    env = np.ones(n, dtype=np.float64)
    fade_n = min(n // 3, max(1, int(round(0.18 * sr))))
    env[:fade_n] *= 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, fade_n))
    env[-fade_n:] *= 0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, fade_n))
    g = (vel * 0.16 / norm) * env
    return left * g, right * g


def _add_stereo(buf: np.ndarray, start_i: int, sig_l: np.ndarray, sig_r: np.ndarray | None = None, pan: float = 0.0) -> None:
    if start_i >= buf.shape[0]:
        return
    if sig_r is None:
        angle = (pan + 1.0) * math.pi / 4.0
        gl, gr = math.cos(angle), math.sin(angle)
        l_part = sig_l * gl
        r_part = sig_l * gr
    else:
        l_part, r_part = sig_l, sig_r
    end_i = min(buf.shape[0], start_i + len(l_part))
    k = end_i - start_i
    if k <= 0:
        return
    buf[start_i:end_i, 0] += l_part[:k]
    buf[start_i:end_i, 1] += r_part[:k]


def _apply_sidechain_duck(buf: np.ndarray, kick_times_s: list[float], sr: int, depth: float = 0.28, release_s: float = 0.14) -> np.ndarray:
    """Gentle modern sidechain pump on harmonic bus whenever the kick hits (creates forward groove!)."""
    if not kick_times_s or depth <= 0.0:
        return buf
    n = buf.shape[0]
    env = np.ones(n, dtype=np.float64)
    att_n = max(1, int(round(0.006 * sr)))
    rel_n = max(1, int(round(release_s * sr)))
    duck = 1.0 - max(0.0, min(0.75, depth))
    curve = np.concatenate([
        np.linspace(1.0, duck, att_n),
        duck + (1.0 - duck) * (1.0 - np.exp(-np.linspace(0.0, 3.8, rel_n))),
    ])
    c_len = len(curve)
    for kt in kick_times_s:
        i0 = int(round(kt * sr))
        if i0 >= n:
            continue
        k = min(c_len, n - i0)
        env[i0 : i0 + k] = np.minimum(env[i0 : i0 + k], curve[:k])
    return buf * env[:, None]


def _apply_tight_room_reverb(stereo: np.ndarray, sr: int, mix: float = 0.14) -> np.ndarray:
    """Clean, tight studio room reflections (keeps groove crisp and dry)."""
    taps = [
        (0.019, 0.32, 0.14),
        (0.037, 0.14, 0.30),
        (0.061, 0.22, 0.16),
        (0.093, 0.12, 0.18),
        (0.138, 0.11, 0.09),
    ]
    wet = np.zeros_like(stereo)
    n = stereo.shape[0]
    for d_s, gl, gr in taps:
        d = int(round(d_s * sr))
        if d >= n:
            continue
        wet[d:, 0] += stereo[:-d, 0] * gl
        wet[d:, 1] += stereo[:-d, 1] * gr
    sos_lp = butter(2, 2800.0 / (sr / 2.0), btype="lowpass", output="sos")
    wet[:, 0] = sosfiltfilt(sos_lp, wet[:, 0])
    wet[:, 1] = sosfiltfilt(sos_lp, wet[:, 1])
    return stereo + wet * mix


def _render_track_spec(spec: dict[str, Any], sr: int = SR) -> tuple[np.ndarray, np.ndarray]:
    """Render energetic, modern seamless wrap-around loop + natural chord tail for one track spec."""
    bpm = float(spec["bpm"])
    beat_s = 60.0 / bpm
    bar_s = 4.0 * beat_s
    chords: list[tuple[int, list[int]]] = spec["chords"]
    cycles = int(spec["cycles"])
    bars_total = len(chords) * cycles
    loop_dur_s = bars_total * bar_s
    n_loop = int(round(loop_dur_s * sr))
    extra_s = 1.8
    n_ext = n_loop + int(round(extra_s * sr))

    harm_buf = np.zeros((n_ext, 2), dtype=np.float64)
    bass_buf = np.zeros((n_ext, 2), dtype=np.float64)
    drum_buf = np.zeros((n_ext, 2), dtype=np.float64)

    kick = _synth_punchy_kick(sr, vel=float(spec.get("kick_vel", 0.78)))
    backbeat = _synth_crisp_backbeat(sr, vel=float(spec.get("backbeat_vel", 0.42)), seed=int(spec.get("seed", 7)))
    tick_lo = _synth_tight_tick(sr, vel=float(spec.get("tick_vel", 0.22)), bright=False)
    tick_hi = _synth_tight_tick(sr, vel=float(spec.get("tick_vel", 0.22)) * 1.15, bright=True)

    kick_beats: tuple[float, ...] = tuple(spec.get("kick_beats", (0.0, 1.0, 2.0, 3.0)))
    backbeat_beats: tuple[float, ...] = tuple(spec.get("backbeat_beats", (1.0, 3.0)))
    tick_pattern: tuple[tuple[float, bool, float], ...] = tuple(spec.get("tick_pattern", ()))
    # bass_pattern: list of (beat_offset, dur_beats, semitone_offset, vel_scale)
    bass_pattern: tuple[tuple[float, float, int, float], ...] = tuple(spec["bass_pattern"])
    # stab_beats: list of (beat_offset, dur_beats, vel_scale)
    stab_pattern: tuple[tuple[float, float, float], ...] = tuple(spec.get("stab_pattern", ()))
    # arp_pattern: list of (beat_offset, note_index, dur_beats, vel_scale)
    arp_pattern: tuple[tuple[float, int, float, float], ...] = tuple(spec.get("arp_pattern", ()))

    kick_times: list[float] = []
    brightness = float(spec.get("brightness", 0.75))

    for bar_i in range(bars_total):
        root_midi, chord_midis = chords[bar_i % len(chords)]
        bar_t = bar_i * bar_s

        # Very light background pad glue (pushed wide to sides so groove never turns sleepy)
        pad_vel = float(spec.get("pad_vel", 0.20))
        if pad_vel > 0.01:
            pl, pr = _synth_light_pad(chord_midis, bar_s + 0.15, sr, vel=pad_vel)
            _add_stereo(harm_buf, int(round(bar_t * sr)), pl, pr)

        # Rhythmic chord stabs (bouncy syncopation)
        for b_off, dur_b, v_sc in stab_pattern:
            sl, sr_sig = _synth_chord_stab(
                chord_midis, dur_b * beat_s, sr, vel=float(spec.get("stab_vel", 0.56)) * v_sc, brightness=brightness
            )
            _add_stereo(harm_buf, int(round((bar_t + b_off * beat_s) * sr)), sl, sr_sig)

        # Rhythmic synth pluck arpeggio (alternating stereo left/right for lively movement)
        for ai, (a_off, n_idx, dur_b, v_sc) in enumerate(arp_pattern):
            m = chord_midis[(n_idx + (bar_i % 2)) % len(chord_midis)]
            # Subtle octave sparkle on bar 4 turnaround for energy lift
            if bar_i % 4 == 3 and ai == len(arp_pattern) - 1:
                m += 12
            plk = _synth_synth_pluck(
                m, dur_b * beat_s, sr, vel=float(spec.get("arp_vel", 0.54)) * v_sc, brightness=brightness
            )
            pan = -0.48 if (ai % 2 == 0) else 0.48
            _add_stereo(harm_buf, int(round((bar_t + a_off * beat_s) * sr)), plk, pan=pan)

        # Syncopated driving bassline (centered)
        for b_off, dur_b, semi_off, v_sc in bass_pattern:
            bn = _synth_driving_bass(
                root_midi + semi_off,
                dur_b * beat_s,
                sr,
                vel=float(spec.get("bass_vel", 0.78)) * v_sc,
                punch=float(spec.get("bass_punch", 0.85)),
            )
            _add_stereo(bass_buf, int(round((bar_t + b_off * beat_s) * sr)), bn, pan=0.0)

        # Tight drums & rhythmic ticks
        for kb in kick_beats:
            kt = bar_t + kb * beat_s
            kick_times.append(kt)
            _add_stereo(drum_buf, int(round(kt * sr)), kick, pan=0.0)
        for bb in backbeat_beats:
            _add_stereo(drum_buf, int(round((bar_t + bb * beat_s) * sr)), backbeat, pan=0.04)
        for tb, is_bright, v_sc in tick_pattern:
            t_sig = (tick_hi if is_bright else tick_lo) * v_sc
            pan = 0.28 if is_bright else -0.28
            _add_stereo(drum_buf, int(round((bar_t + tb * beat_s) * sr)), t_sig, pan=pan)

    # Apply subtle sidechain pump to harmonic bus + push Mid/Side width for vocal clearance
    harm_buf = _apply_sidechain_duck(
        harm_buf, kick_times, sr, depth=float(spec.get("sidechain_depth", 0.28)), release_s=beat_s * 0.32
    )
    mid = 0.5 * (harm_buf[:, 0] + harm_buf[:, 1])
    side = 0.5 * (harm_buf[:, 0] - harm_buf[:, 1])
    harm_buf[:, 0] = mid * 0.62 + side * 1.38
    harm_buf[:, 1] = mid * 0.62 - side * 1.38
    harm_wet = _apply_tight_room_reverb(harm_buf, sr, mix=float(spec.get("reverb_mix", 0.14)))

    full = harm_wet + bass_buf + drum_buf

    # Seamless wrap-around fold: zero click at loop seam
    loop = full[:n_loop].copy()
    overflow = full[n_loop:]
    ov_n = min(n_loop, overflow.shape[0])
    loop[:ov_n] += overflow[:ov_n]

    # Acoustic hygiene: 65Hz HPF (clean sub) + 7.2kHz LPF (no harsh sibilance/shaker clash)
    sos_hp = butter(2, 65.0 / (sr / 2.0), btype="highpass", output="sos")
    sos_lp = butter(2, 7200.0 / (sr / 2.0), btype="lowpass", output="sos")
    for ch in range(2):
        loop[:, ch] = sosfiltfilt(sos_hp, loop[:, ch])
        loop[:, ch] = sosfiltfilt(sos_lp, loop[:, ch])

    # Crisp natural resolution tail (lands on tonic downbeat with rhythmic button + clean decay)
    tail_dur_s = float(spec.get("tail_s", 4.5))
    n_tail = int(round(tail_dur_s * sr))
    tail_buf = np.zeros((n_tail, 2), dtype=np.float64)
    tonic_root, tonic_chord = chords[0]
    sl, sr_sig = _synth_chord_stab(tonic_chord, min(2.4, tail_dur_s - 1.0), sr, vel=0.68, brightness=brightness)
    _add_stereo(tail_buf, 0, sl, sr_sig)
    tl, tr = _synth_light_pad(tonic_chord, min(3.2, tail_dur_s - 0.8), sr, vel=0.28)
    _add_stereo(tail_buf, 0, tl, tr)
    tbn = _synth_driving_bass(tonic_root, min(1.8, tail_dur_s - 1.2), sr, vel=0.78, punch=0.7)
    _add_stereo(tail_buf, 0, tbn, pan=0.0)
    _add_stereo(tail_buf, 0, kick, pan=0.0)
    # Bright ascending tonic sparkle on beat 0 -> 0.5 -> 1.0
    for idx, m in enumerate(tonic_chord[:3]):
        sp = _synth_synth_pluck(m + (12 if idx == 2 else 0), 1.6, sr, vel=0.42, brightness=brightness)
        _add_stereo(tail_buf, int(round(idx * (beat_s * 0.25) * sr)), sp, pan=-0.35 + 0.35 * idx)
    tail_buf = _apply_tight_room_reverb(tail_buf, sr, mix=0.22)
    fade_out_n = min(n_tail // 2, int(round(1.0 * sr)))
    tail_buf[-fade_out_n:, :] *= (0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, fade_out_n)))[:, None]
    for ch in range(2):
        tail_buf[:, ch] = sosfiltfilt(sos_hp, tail_buf[:, ch])
        tail_buf[:, ch] = sosfiltfilt(sos_lp, tail_buf[:, ch])

    return loop.astype(np.float32), tail_buf.astype(np.float32)


def _atomic_move(src: Path, dst: Path) -> None:
    """Cross-filesystem safe atomic move."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_name(f"{dst.name}.part.{os.getpid()}")
    shutil.copy2(src, part)
    part.replace(dst)
    src.unlink(missing_ok=True)


def _probe_wav_metrics(wav_path: Path) -> dict[str, Any]:
    dur = float(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(wav_path)],
            text=True,
        ).strip()
    )
    ver = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-i", str(wav_path),
            "-af", "loudnorm=I=-16:TP=-1.5:LRA=7:print_format=json",
            "-f", "null", "-",
        ],
        capture_output=True, text=True, check=True,
    )
    matches = list(re.finditer(r"\{[^{}]*\"input_i\"[^{}]*\}", ver.stderr, re.S))
    vinfo = json.loads(matches[-1].group(0)) if matches else {}
    return {
        "duration_s": round(dur, 3),
        "lufs": round(float(vinfo["input_i"]), 2) if "input_i" in vinfo else None,
        "true_peak_db": round(float(vinfo["input_tp"]), 2) if "input_tp" in vinfo else None,
    }


def _master_to_wav24(samples: np.ndarray, out_wav: Path, *, target_lufs: float = -15.0, voice_scoop_db: float = -3.0) -> dict[str, Any]:
    """Master stereo float32 buffer to 48kHz/24-bit WAV at standardized -15 LUFS / <= -1.5 dBTP."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bgm-master-") as tmp:
        td = Path(tmp)
        raw = td / "raw.f32"
        pre = td / "pre.wav"
        samples.astype(np.float32, copy=False).tofile(str(raw))
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-v", "error", "-nostdin",
                "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", str(raw),
                "-af", (
                    f"equalizer=f=1600:t=q:w=0.85:g={voice_scoop_db:g},"
                    "acompressor=threshold=-16dB:ratio=2.4:attack=8:release=90:makeup=1.5"
                ),
                "-c:a", "pcm_s24le", str(pre),
            ],
            check=True,
        )
        meas = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-nostdin", "-i", str(pre),
                "-af", f"loudnorm=I={target_lufs:g}:TP=-1.5:LRA=7:print_format=json",
                "-f", "null", "-",
            ],
            capture_output=True, text=True, check=True,
        )
        matches = list(re.finditer(r"\{[^{}]*\"input_i\"[^{}]*\}", meas.stderr, re.S))
        if not matches:
            raise RuntimeError(f"loudnorm pass 1 failed on {out_wav.name}")
        info = json.loads(matches[-1].group(0))
        in_i = float(info["input_i"])
        in_tp = float(info["input_tp"])
        # Allow transparent limiter to catch up to ~2.5 dB of transient kick peaks so integrated loudness hits -15 LUFS cleanly
        gain_db = target_lufs - in_i
        if in_tp + gain_db > 1.0:
            gain_db = 1.0 - in_tp
        tmp_out = td / "master.wav"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-v", "error", "-nostdin",
                "-i", str(pre),
                "-af", f"volume={gain_db:.3f}dB,alimiter=limit=-1.6dB:attack=5:release=50:level=false",
                "-ar", str(SR), "-ac", "2", "-c:a", "pcm_s24le",
                str(tmp_out),
            ],
            check=True,
        )
        _atomic_move(tmp_out, out_wav)
        return _probe_wav_metrics(out_wav)


LIBRARY_SPECS: list[dict[str, Any]] = [
    {
        "id": "easy-run-118bpm",
        "mood": "easy-run",
        "title": "晨跑轻快律动（118 BPM · D 大调）",
        "bpm": 118.0,
        "key": "D major",
        "cycles": 4,
        "tail_s": 4.5,
        "seed": 11,
        # Dmaj7 -> Bm7 -> Gmaj7 -> A6 (bright, crisp morning stride)
        "chords": [
            (38, [50, 57, 61, 66]),
            (35, [47, 54, 57, 62]),
            (43, [55, 59, 62, 66]),
            (45, [57, 61, 64, 66]),
        ],
        "kick_beats": (0.0, 1.0, 2.0, 3.0),
        "backbeat_beats": (1.0, 3.0),
        "tick_pattern": (
            (0.5, True, 0.9), (1.5, True, 0.9), (2.5, True, 0.9), (3.5, True, 1.0),
            (1.75, False, 0.55), (3.75, False, 0.65),
        ),
        "bass_pattern": (
            (0.0, 0.75, 0, 1.0), (0.75, 0.5, 0, 0.75), (1.5, 0.5, 7, 0.85),
            (2.0, 0.75, 0, 0.95), (2.75, 0.5, 12, 0.80), (3.5, 0.5, 7, 0.85),
        ),
        "stab_pattern": ((0.0, 0.45, 0.95), (1.5, 0.45, 0.85), (2.75, 0.45, 0.80)),
        "arp_pattern": ((0.5, 1, 0.45, 0.85), (1.0, 2, 0.45, 0.70), (2.0, 3, 0.45, 0.85), (3.0, 2, 0.45, 0.75), (3.5, 3, 0.45, 0.95)),
        "kick_vel": 0.72,
        "backbeat_vel": 0.36,
        "tick_vel": 0.22,
        "bass_vel": 0.76,
        "bass_punch": 0.85,
        "stab_vel": 0.56,
        "arp_vel": 0.54,
        "pad_vel": 0.16,
        "brightness": 0.80,
        "sidechain_depth": 0.26,
        "voice_scoop_db": -3.5,
    },
    {
        "id": "deep-talk-122bpm",
        "mood": "deep-talk",
        "title": "科技实验室脉动（122 BPM · A 多利亚）",
        "bpm": 122.0,
        "key": "A dorian",
        "cycles": 4,
        "tail_s": 4.5,
        "seed": 23,
        # Am9 -> Fmaj7 -> Dm9 -> Em7 (tight tech/lab pulse: energetic forward clock, zero sleepy pad)
        "chords": [
            (45, [57, 60, 64, 71]),
            (41, [53, 57, 60, 64]),
            (38, [50, 53, 57, 64]),
            (40, [52, 55, 59, 62]),
        ],
        "kick_beats": (0.0, 1.0, 2.0, 3.0),
        "backbeat_beats": (1.0, 3.0),
        "tick_pattern": (
            (0.25, False, 0.5), (0.5, True, 0.85), (1.25, False, 0.5), (1.5, True, 0.85),
            (2.25, False, 0.5), (2.5, True, 0.85), (3.25, False, 0.5), (3.5, True, 0.90),
        ),
        "bass_pattern": (
            (0.0, 0.65, 0, 0.95), (1.0, 0.65, 0, 0.80), (1.75, 0.5, 7, 0.85),
            (2.5, 0.65, 0, 0.90), (3.5, 0.45, 12, 0.75),
        ),
        "stab_pattern": ((0.0, 0.35, 0.75), (2.0, 0.35, 0.70)),
        "arp_pattern": (
            (0.0, 0, 0.35, 0.70), (0.5, 1, 0.35, 0.80), (1.0, 2, 0.35, 0.72), (1.5, 1, 0.35, 0.78),
            (2.0, 3, 0.35, 0.82), (2.5, 2, 0.35, 0.74), (3.0, 1, 0.35, 0.72), (3.5, 2, 0.35, 0.85),
        ),
        "kick_vel": 0.62,
        "backbeat_vel": 0.28,
        "tick_vel": 0.20,
        "bass_vel": 0.72,
        "bass_punch": 0.80,
        "stab_vel": 0.42,
        "arp_vel": 0.48,
        "pad_vel": 0.12,
        "brightness": 0.70,
        "sidechain_depth": 0.24,
        "voice_scoop_db": -5.0,
    },
    {
        "id": "interval-race-140bpm",
        "mood": "interval-race",
        "title": "阈值与间歇加速（140 BPM · F 多利亚）",
        "bpm": 140.0,
        "key": "F dorian",
        "cycles": 4,
        "tail_s": 4.5,
        "seed": 37,
        # Fm7 -> DbMaj7 -> Eb6 -> Cm7 (high-drive rolling 16th bass + punchy 4-on-the-floor)
        "chords": [
            (41, [53, 56, 60, 63]),
            (37, [49, 53, 56, 60]),
            (39, [51, 55, 58, 60]),
            (36, [48, 51, 55, 58]),
        ],
        "kick_beats": (0.0, 1.0, 2.0, 3.0),
        "backbeat_beats": (1.0, 3.0),
        "tick_pattern": (
            (0.25, False, 0.65), (0.5, True, 1.0), (0.75, False, 0.65),
            (1.25, False, 0.65), (1.5, True, 1.0), (1.75, False, 0.70),
            (2.25, False, 0.65), (2.5, True, 1.0), (2.75, False, 0.65),
            (3.25, False, 0.65), (3.5, True, 1.0), (3.75, True, 0.85),
        ),
        "bass_pattern": (
            (0.0, 0.45, 0, 1.0), (0.5, 0.45, 12, 0.85), (1.0, 0.45, 0, 0.95), (1.5, 0.45, 7, 0.90),
            (2.0, 0.45, 0, 1.0), (2.5, 0.45, 12, 0.88), (3.0, 0.45, 0, 0.95), (3.5, 0.45, 7, 0.92),
        ),
        "stab_pattern": ((0.0, 0.35, 1.0), (0.75, 0.35, 0.85), (1.5, 0.35, 0.90), (2.5, 0.35, 0.90), (3.25, 0.35, 0.85)),
        "arp_pattern": (
            (0.0, 0, 0.32, 0.85), (0.5, 2, 0.32, 0.90), (1.0, 3, 0.32, 0.95), (1.5, 1, 0.32, 0.85),
            (2.0, 2, 0.32, 0.90), (2.5, 3, 0.32, 0.95), (3.0, 1, 0.32, 0.85), (3.5, 3, 0.32, 1.0),
        ),
        "kick_vel": 0.86,
        "backbeat_vel": 0.48,
        "tick_vel": 0.28,
        "bass_vel": 0.84,
        "bass_punch": 1.00,
        "stab_vel": 0.62,
        "arp_vel": 0.62,
        "pad_vel": 0.14,
        "brightness": 0.92,
        "sidechain_depth": 0.36,
        "voice_scoop_db": -3.0,
    },
    {
        "id": "outro-uplift-120bpm",
        "mood": "outro-uplift",
        "title": "达标明快收束（120 BPM · G 大调）",
        "bpm": 120.0,
        "key": "G major",
        "cycles": 4,
        "tail_s": 4.8,
        "seed": 53,
        # Gmaj7 -> Em9 -> Cmaj7 -> D6 (upbeat, crisp finish-line groove)
        "chords": [
            (43, [55, 59, 62, 66]),
            (40, [52, 55, 59, 66]),
            (36, [48, 52, 55, 59]),
            (38, [50, 54, 57, 59]),
        ],
        "kick_beats": (0.0, 1.0, 2.0, 3.0),
        "backbeat_beats": (1.0, 3.0),
        "tick_pattern": (
            (0.5, True, 0.95), (1.5, True, 0.95), (2.5, True, 0.95), (3.5, True, 1.0),
            (0.75, False, 0.55), (2.75, False, 0.60),
        ),
        "bass_pattern": (
            (0.0, 0.65, 0, 1.0), (0.75, 0.45, 12, 0.82), (1.5, 0.5, 7, 0.88),
            (2.0, 0.65, 0, 0.95), (2.75, 0.45, 7, 0.85), (3.5, 0.45, 12, 0.90),
        ),
        "stab_pattern": ((0.0, 0.45, 0.95), (1.5, 0.45, 0.90), (2.5, 0.45, 0.85), (3.5, 0.40, 0.88)),
        "arp_pattern": (
            (0.0, 0, 0.42, 0.80), (0.5, 2, 0.42, 0.90), (1.0, 3, 0.42, 0.85),
            (2.0, 1, 0.42, 0.82), (2.5, 2, 0.42, 0.92), (3.0, 3, 0.42, 0.95), (3.5, 2, 0.42, 0.88),
        ),
        "kick_vel": 0.74,
        "backbeat_vel": 0.40,
        "tick_vel": 0.24,
        "bass_vel": 0.78,
        "bass_punch": 0.90,
        "stab_vel": 0.60,
        "arp_vel": 0.58,
        "pad_vel": 0.18,
        "brightness": 0.88,
        "sidechain_depth": 0.30,
        "voice_scoop_db": -3.5,
    },
]


def write_card_sfx(out_path: Path = CARD_SFX_PATH) -> Path:
    samples = generate_card_pop_samples(SR)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="card-sfx-") as tmp:
        td = Path(tmp)
        raw = td / "pop.f32"
        tmp_wav = td / "card-pop.wav"
        samples.astype(np.float32, copy=False).tofile(str(raw))
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-v", "error", "-nostdin",
                "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", str(raw),
                "-c:a", "pcm_s24le", str(tmp_wav),
            ],
            check=True,
        )
        _atomic_move(tmp_wav, out_path)
    return out_path


def generate_library(bgm_dir: Path, *, force: bool = False) -> Path:
    bgm_dir = bgm_dir.expanduser().resolve()
    bgm_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = bgm_dir / MANIFEST_NAME
    existing_by_id: dict[str, dict[str, Any]] = {}
    if manifest_path.is_file():
        try:
            old = json.loads(manifest_path.read_text(encoding="utf-8"))
            for item in old.get("tracks") or []:
                if isinstance(item, dict) and item.get("id"):
                    existing_by_id[str(item["id"])] = item
        except (OSError, json.JSONDecodeError):
            pass

    manifest_tracks: list[dict[str, Any]] = []

    for spec in LIBRARY_SPECS:
        tid = spec["id"]
        loop_file = f"{tid}-loop.wav"
        tail_file = f"{tid}-tail.wav"
        loop_path = bgm_dir / loop_file
        tail_path = bgm_dir / tail_file
        loop_bar_s = round(4.0 * 4.0 * 60.0 / float(spec["bpm"]), 6)

        if force or not (loop_path.is_file() and tail_path.is_file()):
            loop_pcm, tail_pcm = _render_track_spec(spec, sr=SR)
            loop_meta = _master_to_wav24(
                loop_pcm, loop_path, target_lufs=-15.0, voice_scoop_db=float(spec["voice_scoop_db"])
            )
            tail_meta = _master_to_wav24(
                tail_pcm, tail_path, target_lufs=-16.5, voice_scoop_db=float(spec["voice_scoop_db"])
            )
            print(
                f"[bgm] {tid}: loop={loop_meta['duration_s']}s ({loop_meta['lufs']} LUFS, TP={loop_meta['true_peak_db']} dB) "
                f"tail={tail_meta['duration_s']}s ({tail_meta['lufs']} LUFS)"
            )
        else:
            prev = existing_by_id.get(tid)
            if prev and prev.get("duration_s") is not None and prev.get("master_lufs") is not None:
                loop_meta = {
                    "duration_s": prev.get("duration_s"),
                    "lufs": prev.get("master_lufs"),
                    "true_peak_db": prev.get("master_true_peak_db"),
                }
                tail_meta = {"duration_s": prev.get("tail_duration_s")}
            else:
                loop_meta = _probe_wav_metrics(loop_path)
                tail_meta = _probe_wav_metrics(tail_path)
            print(f"[bgm] {tid}: reuse existing WAVs (pass --force to regenerate)")

        manifest_tracks.append(
            {
                "id": tid,
                "mood": spec["mood"],
                "title": spec["title"],
                "file": loop_file,
                "tail_file": tail_file,
                "bpm": spec["bpm"],
                "key": spec["key"],
                "loop_bar_s": loop_bar_s,
                "duration_s": loop_meta.get("duration_s"),
                "tail_duration_s": tail_meta.get("duration_s"),
                "master_lufs": loop_meta.get("lufs"),
                "master_true_peak_db": loop_meta.get("true_peak_db"),
                "license": "original-royalty-free",
                "source": "tools/audio/generate_bgm_library.py (procedural synthesizer, 48kHz/24-bit WAV)",
                "attribution": "",
            }
        )

    manifest = {
        "version": 1,
        "updated_at": datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S"),
        "notes": "零版权原创器乐曲库（可随时替换为同规格 48kHz/24-bit WAV 并更新此清单）。",
        "tracks": manifest_tracks,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[manifest] {manifest_path} ({len(manifest_tracks)} tracks)")
    return manifest_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bgm-dir", default=str(DEFAULT_BGM_DIR), help=f"BGM 曲库目录（默认 {DEFAULT_BGM_DIR}）")
    ap.add_argument("--force", action="store_true", help="强制重新生成已有 WAV")
    ap.add_argument("--write-card-sfx", action="store_true", help="同时生成 tools/assemble/sfx/card-pop.wav")
    args = ap.parse_args(argv)

    generate_library(Path(args.bgm_dir), force=args.force)
    if args.write_card_sfx:
        out = write_card_sfx()
        print(f"[sfx] {out} ({out.stat().st_size / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
