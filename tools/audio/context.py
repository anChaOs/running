"""Shared read-only context and content-hash signatures for audio pipeline stages."""

from __future__ import annotations

import hashlib
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(TOOLS_DIR / "assemble") not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR / "assemble"))

import media_layout  # noqa: E402
import program_edl as edl  # noqa: E402

AUDIO_RENDERS_DIR = "audio-renders"
WHOOSH_PEAK_RATIO = 0.42
WHOOSH_PATH = TOOLS_DIR / "assemble" / "sfx" / "whoosh.wav"
CARD_SFX_PATH = TOOLS_DIR / "assemble" / "sfx" / "card-pop.wav"
STILL_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp"})


def is_still_image(clip: str) -> bool:
    return Path(clip).suffix.lower() in STILL_EXTS


def audio_renders_dir(media_dir: Path | str) -> Path:
    return Path(media_dir).expanduser().resolve() / AUDIO_RENDERS_DIR


def _snap_frames(seconds: float, fps: int) -> int:
    return max(0, int(round(float(seconds) * fps)))


def program_audio_signature(
    table: dict[str, Any],
    fps: int = 30,
    *,
    media_dir: Path | str | None = None,
    whoosh_path: Path | None = WHOOSH_PATH,
) -> str:
    """Stable hash of program audio timeline (via frame_timeline), wind/xfade seams, and source identity.

    Does NOT depend on HUD overlays, image overlays, or subtitle text.
    Any cut, cold open, insert, xfade/wind change, or replaced source file invalidates the signature.
    """
    timeline = edl.frame_timeline(table, fps)
    segs = [
        [
            str(sl.get("id", "")),
            str(sl.get("clip", "")),
            int(sl["src_start_frame"]),
            int(sl["src_end_frame"]),
            int(sl["fade_frames"]),
        ]
        for sl in timeline
    ]
    winds = sorted(
        str(t.get("before_id", ""))
        for t in edl.wind_transitions(table)
    )
    sources: list[list[Any]] = []
    if media_dir is not None:
        md = Path(media_dir).expanduser().resolve()
        seen_clips: set[str] = set()
        for sl in timeline:
            clip = str(sl["clip"])
            if clip in seen_clips:
                continue
            seen_clips.add(clip)
            p = resolve_clip_path(md, clip)
            if p.is_file():
                st = p.stat()
                sources.append([clip, st.st_size, st.st_mtime_ns])
    whoosh_sig: list[int] | None = None
    if winds and whoosh_path is not None and whoosh_path.is_file():
        wst = whoosh_path.stat()
        whoosh_sig = [wst.st_size, wst.st_mtime_ns]
    payload = {
        "fps": fps,
        "segments": segs,
        "winds": winds,
        "sources": sources,
        "whoosh": whoosh_sig,
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def find_words_json(media_dir: Path) -> Path | None:
    """Locate the word-timestamp cache produced by force_align.py in asr/."""
    asr_dir = media_dir / "asr"
    if not asr_dir.is_dir():
        return None
    candidates = sorted(
        asr_dir.glob("*.words.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def load_word_spans(words_path: Path | None) -> list[tuple[float, float]]:
    """Read word-level [start, end] spans from faster-whisper words.json."""
    if words_path is None or not words_path.is_file():
        return []
    raw = json.loads(words_path.read_text(encoding="utf-8"))
    items = raw.get("words", []) if isinstance(raw, dict) else raw
    spans: list[tuple[float, float]] = []
    for item in items:
        if isinstance(item, dict):
            s = item.get("start", item.get("s"))
            e = item.get("end", item.get("e"))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            s, e = item[0], item[1]
        else:
            continue
        if s is None or e is None:
            continue
        sf, ef = float(s), float(e)
        if ef > sf >= 0.0:
            spans.append((sf, ef))
    return spans


def words_signature(words_path: Path | None) -> str:
    if words_path is None or not words_path.is_file():
        return "none"
    return hashlib.sha256(words_path.read_bytes()).hexdigest()[:12]


def resolve_clip_path(media_dir: Path, clip: str) -> Path:
    return media_layout.resolve_media_path(
        media_dir,
        clip,
        subdirs=(media_layout.RAW_DIR, media_layout.STILLS_DIR, media_layout.DATA_DIR),
    )


@dataclass
class AudioContext:
    media_dir: Path
    table: dict[str, Any]
    fps: int
    sample_rate: int
    abitrate: str
    cache_dir: Path
    program_sig: str
    words_path: Path | None
    words_sig: str
    whoosh_path: Path = WHOOSH_PATH
    card_sfx_path: Path = CARD_SFX_PATH

    @classmethod
    def from_media_dir(
        cls,
        media_dir: Path | str,
        *,
        fps: int = 30,
        sample_rate: int = 48000,
        abitrate: str = "192k",
        words_path: Path | str | None = None,
        table: dict[str, Any] | None = None,
    ) -> AudioContext:
        md = Path(media_dir).expanduser().resolve()
        tbl = table if table is not None else edl.load_media(md)
        wp = Path(words_path).expanduser().resolve() if words_path else find_words_json(md)
        cdir = audio_renders_dir(md)
        return cls(
            media_dir=md,
            table=tbl,
            fps=fps,
            sample_rate=sample_rate,
            abitrate=abitrate,
            cache_dir=cdir,
            program_sig=program_audio_signature(tbl, fps=fps, media_dir=md),
            words_path=wp,
            words_sig=words_signature(wp),
        )

    def whoosh_seam_frames(self) -> list[int]:
        wind_before_ids = {str(t["before_id"]) for t in edl.wind_transitions(self.table)}
        if not wind_before_ids:
            return []
        timeline = edl.frame_timeline(self.table, self.fps)
        return [
            int(sl["program_start_frame"])
            for sl in timeline[1:]
            if str(sl["id"]) in wind_before_ids and not int(sl["fade_frames"])
        ]

    def card_cue_times_s(self) -> list[float]:
        """Return deduplicated program timestamps (sec) for graphic overlays that want a subtle UI pop."""
        overlays = self.table.get("overlays") or []
        raw_times: list[float] = []
        for ov in overlays:
            if not isinstance(ov, dict):
                continue
            role = str(ov.get("role") or "").strip().lower()
            if role != "graphic":
                continue
            if ov.get("sfx") is False:
                continue
            start_val = ov.get("program_start_s", ov.get("start_s"))
            if start_val is None:
                continue
            t = float(start_val)
            if math.isfinite(t) and t >= 0.0:
                raw_times.append(round(t, 3))
        raw_times.sort()
        deduped: list[float] = []
        for t in raw_times:
            if not deduped or t - deduped[-1] >= 0.15:
                deduped.append(t)
        return deduped

    def total_frames(self) -> int:
        timeline = edl.frame_timeline(self.table, self.fps)
        if not timeline:
            return 0
        last = timeline[-1]
        return int(last["program_start_frame"]) + int(last["frames"])
