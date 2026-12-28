#!/usr/bin/env python3
"""生成零版权原创器乐 BGM 曲库（48kHz/24-bit WAV Loop + Tail）与 manifest.json，以及 card-pop.wav。

严格遵循 knowledge/production/背景音乐制作流程.md 的声学规范：
  - 纯器乐、零人声/零黑胶底噪/零高频密集沙锤
  - 温暖克制脉冲合成器 + 电钢和声 + 闷音贝斯 + 低瞬态软底鼓
  - Mid/Side 声场让位（低频居中、和声展开两侧），主动避让 300Hz–3.5kHz 口播区
  - 无缝 wrap-around 循环体（零咔哒）+ 独立自然混响尾音（Tail）
  - 统一母带标定至 -15 LUFS / <= -1.5 dBTP（48kHz / 24-bit 立体声 WAV）

用法：
  python tools/audio/generate_bgm_library.py
  python tools/audio/generate_bgm_library.py --bgm-dir ~/Movies/running-content/.bgm --write-card-sfx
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


def _soft_env(n: int, sr: int, att_s: float, dec_s: float, rel_s: float = 0.04) -> np.ndarray:
    t = np.arange(n, dtype=np.float64) / sr
    env = np.exp(-t / max(dec_s, 1e-3))
    att_n = min(n, max(1, int(round(att_s * sr))))
    env[:att_n] *= 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, att_n))
    rel_n = min(n, max(1, int(round(rel_s * sr))))
    env[-rel_n:] *= 0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, rel_n))
    return env


def _synth_ep_note(midi: float, dur_s: float, sr: int, vel: float = 0.7) -> np.ndarray:
    """Warm Rhodes-like electric piano note (gentle harmonic decay, zero harsh HF)."""
    n = max(1, int(round(dur_s * sr)))
    t = np.arange(n, dtype=np.float64) / sr
    f0 = _midi_to_hz(midi)
    body = (
        1.00 * np.sin(2.0 * np.pi * f0 * t)
        + 0.24 * np.sin(2.0 * np.pi * (2.0 * f0) * t) * np.exp(-t / 0.45)
        + 0.07 * np.sin(2.0 * np.pi * (3.0 * f0) * t) * np.exp(-t / 0.18)
        + 0.05 * np.sin(2.0 * np.pi * (4.0 * f0) * t) * np.exp(-t / 0.055)
    )
    env = _soft_env(n, sr, att_s=0.012, dec_s=max(0.6, dur_s * 0.65), rel_s=min(0.18, dur_s * 0.2))
    return (body * env * vel * 0.24).astype(np.float64)


def _synth_pad_chord(midis: list[float], dur_s: float, sr: int, vel: float = 0.5, lfo_hz: float = 0.25) -> tuple[np.ndarray, np.ndarray]:
    """Wide stereo warm analog pad with subtle L/R detune (leaves center open for voice)."""
    n = max(1, int(round(dur_s * sr)))
    t = np.arange(n, dtype=np.float64) / sr
    left = np.zeros(n, dtype=np.float64)
    right = np.zeros(n, dtype=np.float64)
    for idx, m in enumerate(midis):
        f0 = _midi_to_hz(m)
        det = 0.0022 * (1.0 if idx % 2 == 0 else -1.0)
        ph_l = 2.0 * np.pi * f0 * (1.0 + det) * t + idx * 0.7
        ph_r = 2.0 * np.pi * f0 * (1.0 - det) * t + idx * 1.3 + 0.9
        # Warm triangle-like soft harmonics
        wl = np.sin(ph_l) + 0.22 * np.sin(2.0 * ph_l) - 0.07 * np.sin(3.0 * ph_l)
        wr = np.sin(ph_r) + 0.22 * np.sin(2.0 * ph_r) - 0.07 * np.sin(3.0 * ph_r)
        left += wl
        right += wr
    norm = max(1.0, len(midis) * 1.1)
    lfo = 0.88 + 0.12 * np.sin(2.0 * np.pi * lfo_hz * t)
    env = np.ones(n, dtype=np.float64)
    fade_n = min(n // 3, max(1, int(round(0.35 * sr))))
    env[:fade_n] *= 0.5 - 0.5 * np.cos(np.linspace(0.0, np.pi, fade_n))
    env[-fade_n:] *= 0.5 + 0.5 * np.cos(np.linspace(0.0, np.pi, fade_n))
    gain = (vel * 0.20 / norm) * lfo * env
    return left * gain, right * gain


def _synth_bass_note(midi: float, dur_s: float, sr: int, vel: float = 0.75) -> np.ndarray:
    """Centered warm muted bass with audible 2nd harmonic contour for phone speakers."""
    n = max(1, int(round(dur_s * sr)))
    t = np.arange(n, dtype=np.float64) / sr
    f0 = _midi_to_hz(midi)
    wave = (
        1.0 * np.sin(2.0 * np.pi * f0 * t)
        + 0.34 * np.sin(2.0 * np.pi * (2.0 * f0) * t) * np.exp(-t / 0.35)
        + 0.08 * np.sin(2.0 * np.pi * (3.0 * f0) * t) * np.exp(-t / 0.14)
    )
    env = _soft_env(n, sr, att_s=0.014, dec_s=max(0.28, dur_s * 0.75), rel_s=min(0.08, dur_s * 0.25))
    return wave * env * vel * 0.30


def _synth_soft_kick(sr: int, vel: float = 0.65) -> np.ndarray:
    """Low-transient soft electronic pulse kick (no sharp click)."""
    dur_s = 0.22
    n = int(round(dur_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    freq = 48.0 + 62.0 * np.exp(-t / 0.024)
    phase = 2.0 * np.pi * np.cumsum(freq) / sr
    env = _soft_env(n, sr, att_s=0.005, dec_s=0.075, rel_s=0.03)
    return np.sin(phase) * env * vel * 0.36


def _synth_warm_pulse(sr: int, vel: float = 0.22) -> np.ndarray:
    """Muted wooden rim/pulse tap centered ~520Hz (zero metallic shaker hiss)."""
    dur_s = 0.065
    n = int(round(dur_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    tone = np.sin(2.0 * np.pi * 520.0 * t) + 0.35 * np.sin(2.0 * np.pi * 880.0 * t)
    env = _soft_env(n, sr, att_s=0.003, dec_s=0.016, rel_s=0.012)
    return tone * env * vel * 0.26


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


def _apply_clean_room_reverb(stereo: np.ndarray, sr: int, mix: float = 0.16) -> np.ndarray:
    """Restrained stereo room reflections (warm LP-damped taps, never muddy)."""
    taps = [
        (0.023, 0.34, 0.16),
        (0.041, 0.15, 0.32),
        (0.067, 0.24, 0.18),
        (0.098, 0.14, 0.22),
        (0.142, 0.16, 0.11),
        (0.195, 0.09, 0.14),
    ]
    wet = np.zeros_like(stereo)
    n = stereo.shape[0]
    for d_s, gl, gr in taps:
        d = int(round(d_s * sr))
        if d >= n:
            continue
        wet[d:, 0] += stereo[:-d, 0] * gl
        wet[d:, 1] += stereo[:-d, 1] * gr
    sos_lp = butter(2, 2200.0 / (sr / 2.0), btype="lowpass", output="sos")
    wet[:, 0] = sosfiltfilt(sos_lp, wet[:, 0])
    wet[:, 1] = sosfiltfilt(sos_lp, wet[:, 1])
    return stereo + wet * mix


def _render_track_spec(spec: dict[str, Any], sr: int = SR) -> tuple[np.ndarray, np.ndarray]:
    """Render seamless wrap-around loop + natural chord tail for one track spec."""
    bpm = float(spec["bpm"])
    beat_s = 60.0 / bpm
    bar_s = 4.0 * beat_s
    chords: list[tuple[int, list[int]]] = spec["chords"]
    cycles = int(spec["cycles"])
    bars_total = len(chords) * cycles
    loop_dur_s = bars_total * bar_s
    n_loop = int(round(loop_dur_s * sr))
    extra_s = 2.5
    n_ext = n_loop + int(round(extra_s * sr))

    pad_buf = np.zeros((n_ext, 2), dtype=np.float64)
    ep_buf = np.zeros((n_ext, 2), dtype=np.float64)
    rhythm_buf = np.zeros((n_ext, 2), dtype=np.float64)

    kick = _synth_soft_kick(sr, vel=float(spec.get("kick_vel", 0.55)))
    pulse = _synth_warm_pulse(sr, vel=float(spec.get("pulse_vel", 0.22)))
    kick_beats: tuple[float, ...] = tuple(spec.get("kick_beats", ()))
    pulse_beats: tuple[float, ...] = tuple(spec.get("pulse_beats", ()))
    arp_beats: tuple[float, ...] = tuple(spec.get("arp_beats", ()))
    bass_beats: tuple[float, ...] = tuple(spec.get("bass_beats", (0.0, 2.0)))

    for bar_i in range(bars_total):
        root_midi, chord_midis = chords[bar_i % len(chords)]
        bar_t = bar_i * bar_s
        # Pad chord across the full bar (pushed to sides)
        pl, pr = _synth_pad_chord(
            chord_midis, bar_s + 0.35, sr, vel=float(spec.get("pad_vel", 0.52)), lfo_hz=float(spec.get("lfo_hz", 0.22))
        )
        _add_stereo(pad_buf, int(round(bar_t * sr)), pl, pr)

        # Bass contour (centered)
        for bi, b_off in enumerate(bass_beats):
            bt = bar_t + b_off * beat_s
            note_m = root_midi if bi == 0 else (root_midi + 7 if (bar_i % 2 == 1 and bi == len(bass_beats) - 1) else root_midi)
            bn = _synth_bass_note(note_m, min(beat_s * 1.6, bar_s * 0.48), sr, vel=float(spec.get("bass_vel", 0.65)))
            _add_stereo(rhythm_buf, int(round(bt * sr)), bn, pan=0.0)

        # Subtle EP harmonic arpeggio/punctuation (panned gently left/right so center voice stays clear)
        for ai, a_off in enumerate(arp_beats):
            at = bar_t + a_off * beat_s
            note_m = chord_midis[(ai + bar_i) % len(chord_midis)]
            ep = _synth_ep_note(note_m, beat_s * 1.9, sr, vel=float(spec.get("ep_vel", 0.45)))
            pan = -0.42 if (ai % 2 == 0) else 0.42
            _add_stereo(ep_buf, int(round(at * sr)), ep, pan=pan)

        # Low-transient rhythm pulse
        for kb in kick_beats:
            _add_stereo(rhythm_buf, int(round((bar_t + kb * beat_s) * sr)), kick, pan=0.0)
        for pb in pulse_beats:
            pan = 0.25 if int(round(pb * 2)) % 2 == 0 else -0.25
            _add_stereo(rhythm_buf, int(round((bar_t + pb * beat_s) * sr)), pulse, pan=pan)

    # Filter pad warmly (< 850Hz) and push stereo width slightly via Mid/Side
    sos_pad_lp = butter(4, float(spec.get("pad_lp_hz", 780.0)) / (sr / 2.0), btype="lowpass", output="sos")
    for ch in range(2):
        pad_buf[:, ch] = sosfiltfilt(sos_pad_lp, pad_buf[:, ch])
    mid = 0.5 * (pad_buf[:, 0] + pad_buf[:, 1])
    side = 0.5 * (pad_buf[:, 0] - pad_buf[:, 1])
    pad_buf[:, 0] = mid * 0.65 + side * 1.35
    pad_buf[:, 1] = mid * 0.65 - side * 1.35

    # Restrained room reverb on EP + pad only (keep bass/kick tight)
    ep_wet = _apply_clean_room_reverb(ep_buf, sr, mix=float(spec.get("reverb_mix", 0.18)))
    full = pad_buf + ep_wet + rhythm_buf

    # Seamless wrap-around fold: overflow tail wraps cleanly into start of loop (zero seam click!)
    loop = full[:n_loop].copy()
    overflow = full[n_loop:]
    ov_n = min(n_loop, overflow.shape[0])
    loop[:ov_n] += overflow[:ov_n]

    # Global acoustic hygiene: 75Hz HPF (avoid road rumble) + gentle 7.5kHz LPF (zero harsh hiss)
    sos_hp = butter(2, 75.0 / (sr / 2.0), btype="highpass", output="sos")
    sos_lp = butter(2, 7200.0 / (sr / 2.0), btype="lowpass", output="sos")
    for ch in range(2):
        loop[:, ch] = sosfiltfilt(sos_hp, loop[:, ch])
        loop[:, ch] = sosfiltfilt(sos_lp, loop[:, ch])

    # Independent natural tail: resolves cleanly to tonic chord and decays naturally to silence
    tail_dur_s = float(spec.get("tail_s", 5.5))
    n_tail = int(round(tail_dur_s * sr))
    tail_buf = np.zeros((n_tail, 2), dtype=np.float64)
    tonic_root, tonic_chord = chords[0]
    tl, tr = _synth_pad_chord(tonic_chord, min(tail_dur_s - 0.6, 4.2), sr, vel=float(spec.get("pad_vel", 0.52)), lfo_hz=0.18)
    _add_stereo(tail_buf, 0, tl, tr)
    tbn = _synth_bass_note(tonic_root, min(tail_dur_s - 1.0, 2.8), sr, vel=float(spec.get("bass_vel", 0.65)))
    _add_stereo(tail_buf, 0, tbn, pan=0.0)
    for idx, m in enumerate(tonic_chord[:3]):
        ep = _synth_ep_note(m, min(tail_dur_s - 0.8, 3.8), sr, vel=float(spec.get("ep_vel", 0.45)) * 0.9)
        _add_stereo(tail_buf, int(round(idx * 0.045 * sr)), ep, pan=-0.3 + 0.3 * idx)
    if kick_beats:
        _add_stereo(tail_buf, 0, kick, pan=0.0)
    tail_buf = _apply_clean_room_reverb(tail_buf, sr, mix=0.24)
    # Smooth exponential release into true silence on final 1.2s
    fade_out_n = min(n_tail // 2, int(round(1.2 * sr)))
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
        # Apply gentle voice-band contour (-3dB @ 1.6kHz) so library tracks sit cleanly beneath speech
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-v", "error", "-nostdin",
                "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", str(raw),
                "-af", f"equalizer=f=1600:t=q:w=0.85:g={voice_scoop_db:g}",
                "-c:a", "pcm_s24le", str(pre),
            ],
            check=True,
        )
        # Measure pass 1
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
        # Constant gain to hit target_lufs while respecting -1.5 dBTP ceiling (preserves loop/tail dynamics!)
        gain_db = target_lufs - in_i
        if in_tp + gain_db > -1.8:
            gain_db = -1.8 - in_tp
        tmp_out = td / "master.wav"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-v", "error", "-nostdin",
                "-i", str(pre),
                "-af", f"volume={gain_db:.3f}dB,alimiter=limit=-1.5dB:attack=5:release=50:level=false",
                "-ar", str(SR), "-ac", "2", "-c:a", "pcm_s24le",
                str(tmp_out),
            ],
            check=True,
        )
        _atomic_move(tmp_out, out_wav)
        return _probe_wav_metrics(out_wav)


LIBRARY_SPECS: list[dict[str, Any]] = [
    {
        "id": "easy-run-90bpm",
        "mood": "easy-run",
        "title": "晨跑轻律动（90 BPM · D 大调）",
        "bpm": 90.0,
        "key": "D major",
        "cycles": 3,
        "tail_s": 5.5,
        # Dmaj7 -> Bm7 -> Gmaj7 -> A6
        "chords": [
            (38, [50, 57, 61, 66]),
            (35, [47, 54, 57, 62]),
            (43, [55, 59, 62, 66]),
            (45, [57, 61, 64, 66]),
        ],
        "kick_beats": (0.0, 2.0),
        "pulse_beats": (1.0, 3.0),
        "bass_beats": (0.0, 2.5),
        "arp_beats": (0.5, 1.5, 3.0),
        "kick_vel": 0.45,
        "pulse_vel": 0.16,
        "pad_vel": 0.50,
        "ep_vel": 0.40,
        "bass_vel": 0.58,
        "pad_lp_hz": 760.0,
        "voice_scoop_db": -3.5,
    },
    {
        "id": "deep-talk-114bpm",
        "mood": "deep-talk",
        "title": "理性思辨铺底（114 BPM · A 多利亚）",
        "bpm": 114.0,
        "key": "A dorian",
        "cycles": 4,
        "tail_s": 5.5,
        # Am9 -> Fmaj7 -> Dm9 -> Em7 (minimal underscore: weak melody, steady warm bed)
        "chords": [
            (45, [57, 60, 64, 71]),
            (41, [53, 57, 60, 64]),
            (38, [50, 53, 57, 64]),
            (40, [52, 55, 59, 62]),
        ],
        "kick_beats": (),
        "pulse_beats": (1.0, 3.0),
        "bass_beats": (0.0,),
        "arp_beats": (0.0, 2.5),
        "pulse_vel": 0.12,
        "pad_vel": 0.56,
        "ep_vel": 0.28,
        "bass_vel": 0.52,
        "pad_lp_hz": 680.0,
        "voice_scoop_db": -5.0,
    },
    {
        "id": "interval-race-134bpm",
        "mood": "interval-race",
        "title": "阈值与间歇推进（134 BPM · F 多利亚）",
        "bpm": 134.0,
        "key": "F dorian",
        "cycles": 4,
        "tail_s": 5.5,
        # Fm7 -> DbMaj7 -> Eb6 -> Cm7
        "chords": [
            (41, [53, 56, 60, 63]),
            (37, [49, 53, 56, 60]),
            (39, [51, 55, 58, 60]),
            (36, [48, 51, 55, 58]),
        ],
        "kick_beats": (0.0, 1.0, 2.0, 3.0),
        "pulse_beats": (0.5, 1.5, 2.5, 3.5),
        "bass_beats": (0.0, 1.5, 2.0, 3.0),
        "arp_beats": (0.0, 1.0, 2.0, 3.0),
        "kick_vel": 0.62,
        "pulse_vel": 0.22,
        "pad_vel": 0.46,
        "ep_vel": 0.44,
        "bass_vel": 0.72,
        "pad_lp_hz": 860.0,
        "voice_scoop_db": -3.0,
    },
    {
        "id": "outro-uplift-96bpm",
        "mood": "outro-uplift",
        "title": "停表复盘收束（96 BPM · G 大调）",
        "bpm": 96.0,
        "key": "G major",
        "cycles": 3,
        "tail_s": 6.0,
        # Gmaj7 -> Em9 -> Cmaj7 -> D6
        "chords": [
            (43, [55, 59, 62, 66]),
            (40, [52, 55, 59, 66]),
            (36, [48, 52, 55, 59]),
            (38, [50, 54, 57, 59]),
        ],
        "kick_beats": (0.0, 2.5),
        "pulse_beats": (1.0, 3.0),
        "bass_beats": (0.0, 2.0),
        "arp_beats": (0.0, 1.0, 2.0, 3.5),
        "kick_vel": 0.36,
        "pulse_vel": 0.14,
        "pad_vel": 0.56,
        "ep_vel": 0.46,
        "bass_vel": 0.55,
        "pad_lp_hz": 820.0,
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
    manifest_path = bgm_dir / MANIFEST_NAME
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
