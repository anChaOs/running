"""Shared read-only context and content-hash signatures for audio pipeline stages."""

from __future__ import annotations

import hashlib
import json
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


def audio_renders_dir(media_dir: Path | str) -> Path:
    return Path(media_dir).expanduser().resolve() / AUDIO_RENDERS_DIR


def _snap_frames(seconds: float, fps: int) -> int:
    return max(0, int(round(float(seconds) * fps)))


def program_audio_signature(table: dict[str, Any], fps: int = 30) -> str:
    """Stable hash of the program audio cuts + wind transition seams.

    Does NOT depend on HUD overlays, image overlays, or subtitle text.
    Any cut, cold open, insert, or wind-seam change invalidates the signature.
    """
    segs = [
        [
            str(seg.get("id", "")),
            str(seg.get("clip", "")),
            _snap_frames(seg["src_start_s"], fps),
            _snap_frames(seg["src_end_s"], fps),
        ]
        for seg in table.get("program", [])
    ]
    winds = sorted(
        str(t.get("before_id", ""))
        for t in table.get("transitions", [])
        if t.get("type") == "wind"
    )
    payload = {"fps": fps, "segments": segs, "winds": winds}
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
            program_sig=program_audio_signature(tbl, fps=fps),
            words_path=wp,
            words_sig=words_signature(wp),
        )

    def whoosh_seam_frames(self) -> list[int]:
        wind_before_ids = {
            t["before_id"]
            for t in self.table.get("transitions", [])
            if t.get("type") == "wind"
        }
        seams: list[int] = []
        total_frames = 0
        for seg in self.table.get("program", []):
            if seg.get("id") in wind_before_ids:
                seams.append(total_frames)
            f0 = _snap_frames(seg["src_start_s"], self.fps)
            f1 = _snap_frames(seg["src_end_s"], self.fps)
            total_frames += max(1, f1 - f0)
        return seams

    def total_frames(self) -> int:
        total = 0
        for seg in self.table.get("program", []):
            f0 = _snap_frames(seg["src_start_s"], self.fps)
            f1 = _snap_frames(seg["src_end_s"], self.fps)
            total += max(1, f1 - f0)
        return total
