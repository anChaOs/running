"""公共零版权器乐 BGM 曲库清单加载与按章节自动多段编排。

默认曲库目录：~/Movies/running-content/.bgm/（可用环境变量 RUNNING_BGM_DIR 或 --bgm-dir 覆盖）。
清单文件：<bgm-dir>/manifest.json。
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import program_edl as edl  # noqa: E402

DEFAULT_BGM_DIR = Path.home() / "Movies" / "running-content" / ".bgm"
MANIFEST_NAME = "manifest.json"
RECIPES = ("story", "steady", "interval")


@dataclass(frozen=True)
class BgmTrack:
    id: str
    mood: str
    title: str
    path: Path
    tail_path: Path | None = None
    bpm: float | None = None
    key: str = ""
    loop_bar_s: float | None = None
    license: str = "original-royalty-free"
    source: str = ""
    attribution: str = ""


def resolve_bgm_dir(bgm_dir: Path | str | None = None) -> Path:
    if bgm_dir is not None:
        return Path(bgm_dir).expanduser().resolve()
    env = os.environ.get("RUNNING_BGM_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return DEFAULT_BGM_DIR.expanduser().resolve()


def _resolve_asset(base_dir: Path, raw: str | None) -> Path | None:
    if not raw:
        return None
    p = Path(str(raw)).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return p.resolve()


def load_manifest(bgm_dir: Path | str | None = None) -> list[BgmTrack]:
    """读取 <bgm-dir>/manifest.json 并返回可用曲目清单。"""
    root = resolve_bgm_dir(bgm_dir)
    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        raise FileNotFoundError(
            f"BGM manifest not found: {manifest_path} "
            f"(run `python tools/audio/generate_bgm_library.py` or set --bgm-dir)"
        )
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    items = raw.get("tracks") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError(f"Invalid BGM manifest format in {manifest_path}: expected tracks list")
    tracks: list[BgmTrack] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("file"):
            continue
        track_path = _resolve_asset(root, str(item["file"]))
        assert track_path is not None
        tail_path = _resolve_asset(root, item.get("tail_file"))
        tracks.append(
            BgmTrack(
                id=str(item.get("id") or track_path.stem),
                mood=str(item.get("mood") or "").strip(),
                title=str(item.get("title") or item.get("id") or track_path.stem),
                path=track_path,
                tail_path=tail_path,
                bpm=float(item["bpm"]) if item.get("bpm") is not None else None,
                key=str(item.get("key") or ""),
                loop_bar_s=float(item["loop_bar_s"]) if item.get("loop_bar_s") is not None else None,
                license=str(item.get("license") or "original-royalty-free"),
                source=str(item.get("source") or ""),
                attribution=str(item.get("attribution") or ""),
            )
        )
    return tracks


def select_track(query: str, bgm_dir: Path | str | None = None) -> BgmTrack:
    """按曲目 id 或氛围标签（如 easy-run / deep-talk / interval-race / outro-uplift）检索曲目。"""
    key = query.strip().lower()
    tracks = load_manifest(bgm_dir)
    for tr in tracks:
        if tr.id.lower() == key:
            return tr
    for tr in tracks:
        if tr.mood.lower() == key:
            return tr
    avail = ", ".join(f"{t.id}({t.mood})" for t in tracks) or "none"
    raise ValueError(f"Unknown BGM track/mood {query!r}; available: {avail}")


def _segment_entry(
    track: BgmTrack,
    *,
    label: str,
    start_s: float,
    end_s: float,
    target_lufs: float,
    duck_db: float,
    fade_in_s: float,
    fade_out_s: float,
    voice_scoop_db: float = -4.0,
    preserve_tail: bool = False,
    align_end: bool = False,
) -> dict[str, Any]:
    seg: dict[str, Any] = {
        "label": label,
        "track": track.id,
        "mood": track.mood,
        "path": str(track.path),
        "start_s": round(float(start_s), 3),
        "end_s": round(float(end_s), 3),
        "target_lufs": float(target_lufs),
        "duck_db": float(duck_db),
        "fade_in_s": float(fade_in_s),
        "fade_out_s": float(fade_out_s),
        "voice_scoop_db": float(voice_scoop_db),
        "preserve_tail": bool(preserve_tail and track.tail_path is not None and track.tail_path.is_file()),
        "align_end": bool(align_end),
    }
    if track.tail_path is not None and track.tail_path.is_file():
        seg["tail_path"] = str(track.tail_path)
    if track.loop_bar_s is not None and track.loop_bar_s > 0:
        seg["loop_bar_s"] = float(track.loop_bar_s)
    return seg


def _clip_type_spans(table: dict[str, Any], fps: int = 30) -> dict[str, tuple[float, float]]:
    """从 program.json 的整数帧时间轴汇总各类分段（lead/open/run/close）的 [first_start, last_end]。"""
    spans: dict[str, list[float]] = {}
    for sl in edl.frame_timeline(table, fps):
        seg_type = str(sl.get("type") or "")
        if not seg_type:
            continue
        s = int(sl["program_start_frame"]) / fps
        e = (int(sl["program_start_frame"]) + int(sl["frames"])) / fps
        if seg_type not in spans:
            spans[seg_type] = [s, e]
        else:
            spans[seg_type][0] = min(spans[seg_type][0], s)
            spans[seg_type][1] = max(spans[seg_type][1], e)
    return {k: (v[0], v[1]) for k, v in spans.items()}


def build_chapter_bgm_plan(
    table: dict[str, Any],
    *,
    recipe: str = "story",
    bgm_dir: Path | str | None = None,
    fps: int = 30,
    intro_mood: str = "easy-run",
    body_mood: str = "deep-talk",
    interval_mood: str = "interval-race",
    outro_mood: str = "outro-uplift",
) -> list[dict[str, Any]]:
    """按 program.json 章节自动生成多段 BGM 编排方案。

    配方：
      - story    : 开场轻律动 (<=45s) -> 中段干声留白 -> 收尾渐入收束
      - steady   : 开场轻律动 -> 中段极轻铺底 (-34 LUFS + 中频挖槽) -> 收尾渐入收束
      - interval : 开场轻律动 -> 跑中推进段 (interval-race) -> 收尾渐入收束
    """
    chosen = recipe.strip().lower()
    if chosen not in RECIPES:
        raise ValueError(f"Unknown BGM recipe {recipe!r}; expected one of {RECIPES}")

    total_s = edl.frame_program_duration(table, fps)
    if total_s < 3.0:
        return []

    spans = _clip_type_spans(table, fps=fps)
    intro_track = select_track(intro_mood, bgm_dir=bgm_dir)

    # 极短视频 (<25s)：单一柔和铺底避免频繁进出
    if total_s < 25.0:
        return [
            _segment_entry(
                intro_track,
                label="short-bed",
                start_s=0.0,
                end_s=total_s,
                target_lufs=-29.0,
                duck_db=-6.0,
                fade_in_s=min(0.8, total_s * 0.15),
                fade_out_s=min(1.8, total_s * 0.25),
            )
        ]

    outro_track = select_track(outro_mood, bgm_dir=bgm_dir)

    # 1. 开场轻律动：若有 cold_open/open 则贴合其末尾（上限 45s），否则取片头 min(45s, 22%总长)
    open_span = spans.get("cold_open") or spans.get("open")
    if open_span is not None:
        open_s, open_e = open_span
        intro_start = open_s
        intro_end = min(open_e, intro_start + 45.0)
    else:
        intro_start = 0.0
        intro_end = min(45.0, total_s * 0.22)
    intro_end = min(intro_end, total_s - 10.0)

    # 2. 末段收尾：优先对齐 close 段（上限 90s），否则取片尾最后 min(45s, 20%总长)
    if "close" in spans:
        close_s, close_e = spans["close"]
        outro_start = max(close_s, close_e - 90.0)
        outro_end = close_e
    else:
        outro_end = total_s
        outro_start = max(intro_end + 4.0, total_s - min(45.0, total_s * 0.20))

    if outro_start < intro_end + 2.0:
        mid = (intro_end + outro_start) / 2.0
        intro_end = max(intro_start + 3.0, mid - 1.0)
        outro_start = min(outro_end - 3.0, mid + 1.0)

    segments: list[dict[str, Any]] = []
    if intro_end - intro_start >= 3.0:
        segments.append(
            _segment_entry(
                intro_track,
                label="intro",
                start_s=intro_start,
                end_s=intro_end,
                target_lufs=-28.0,
                duck_db=-6.0,
                fade_in_s=0.8,
                fade_out_s=2.5,
                voice_scoop_db=-4.0,
            )
        )

    # 3. 中段主体（story 留白；steady 极轻铺底；interval 推进段）
    body_start = intro_end + 2.0
    body_end = outro_start - 2.0
    if body_end - body_start >= 8.0:
        if chosen == "steady":
            body_track = select_track(body_mood, bgm_dir=bgm_dir)
            segments.append(
                _segment_entry(
                    body_track,
                    label="body-bed",
                    start_s=body_start,
                    end_s=body_end,
                    target_lufs=-34.0,
                    duck_db=-4.0,
                    fade_in_s=2.0,
                    fade_out_s=2.5,
                    voice_scoop_db=-5.0,
                )
            )
        elif chosen == "interval":
            int_track = select_track(interval_mood, bgm_dir=bgm_dir)
            segments.append(
                _segment_entry(
                    int_track,
                    label="interval-drive",
                    start_s=body_start,
                    end_s=body_end,
                    target_lufs=-25.0,
                    duck_db=-7.5,
                    fade_in_s=1.0,
                    fade_out_s=2.0,
                    voice_scoop_db=-4.0,
                    preserve_tail=True,
                )
            )

    if outro_end - outro_start >= 3.0:
        segments.append(
            _segment_entry(
                outro_track,
                label="outro",
                start_s=outro_start,
                end_s=outro_end,
                target_lufs=-27.0,
                duck_db=-6.0,
                fade_in_s=1.8,
                fade_out_s=2.2,
                voice_scoop_db=-4.0,
                preserve_tail=True,
                align_end=True,
            )
        )

    return segments


def resolve_bgm_plan(
    plan_source: Path | str | list[dict[str, Any]] | dict[str, Any],
    *,
    bgm_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """解析 JSON 文件或内存字典中的多段 BGM 计划，将 track/mood 解析为真实绝对路径并校验区间。"""
    base_dir: Path | None = None
    if isinstance(plan_source, (Path, str)):
        p = Path(plan_source).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"BGM plan file not found: {p}")
        base_dir = p.parent
        raw = json.loads(p.read_text(encoding="utf-8"))
    else:
        raw = plan_source

    items = raw.get("segments") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("Invalid BGM plan: expected list or {'segments': [...]}")

    resolved: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"Invalid BGM segment #{idx}: expected object")
        start_s = float(item.get("start_s", 0.0))
        end_s = item.get("end_s")
        end_f = float(end_s) if end_s is not None else None
        if start_s < 0.0:
            raise ValueError(f"BGM segment #{idx} start_s must be >= 0 (got {start_s})")
        if end_f is not None and end_f <= start_s:
            raise ValueError(f"BGM segment #{idx} end_s ({end_f}) must be > start_s ({start_s})")

        track_ref = item.get("track") or item.get("mood")
        raw_path = item.get("path")
        tail_path: Path | None = None
        loop_bar_s = float(item["loop_bar_s"]) if item.get("loop_bar_s") is not None else None
        if raw_path:
            p = Path(str(raw_path)).expanduser()
            if not p.is_absolute() and base_dir is not None:
                p = base_dir / p
            wav_path = p.resolve()
            if item.get("tail_path"):
                tp = Path(str(item["tail_path"])).expanduser()
                if not tp.is_absolute() and base_dir is not None:
                    tp = base_dir / tp
                tail_path = tp.resolve()
        elif track_ref:
            tr = select_track(str(track_ref), bgm_dir=bgm_dir)
            wav_path = tr.path
            tail_path = tr.tail_path
            if loop_bar_s is None:
                loop_bar_s = tr.loop_bar_s
        else:
            raise ValueError(f"BGM segment #{idx} must specify either 'path' or 'track'/'mood'")

        if not wav_path.is_file():
            raise FileNotFoundError(f"BGM segment #{idx} file not found: {wav_path}")

        duck_db = float(item.get("duck_db", -6.0))
        if duck_db > 0.0:
            raise ValueError(f"BGM segment #{idx} duck_db must be <= 0 (got {duck_db})")

        entry: dict[str, Any] = {
            "label": str(item.get("label") or track_ref or wav_path.stem),
            "path": str(wav_path),
            "start_s": round(start_s, 3),
            "end_s": round(end_f, 3) if end_f is not None else None,
            "target_lufs": float(item.get("target_lufs", -28.0)),
            "duck_db": duck_db,
            "fade_in_s": float(item.get("fade_in_s", 1.0)),
            "fade_out_s": float(item.get("fade_out_s", 2.0)),
            "highpass_hz": float(item.get("highpass_hz", 80.0)),
            "lowpass_hz": float(item.get("lowpass_hz", 9000.0)),
            "voice_scoop_hz": float(item.get("voice_scoop_hz", 1600.0)),
            "voice_scoop_db": float(item.get("voice_scoop_db", -4.0)),
            "ambient_atten_db": float(item.get("ambient_atten_db", 0.0)),
            "preserve_tail": bool(item.get("preserve_tail", False)),
            "align_end": bool(item.get("align_end", False)),
        }
        if tail_path is not None and tail_path.is_file():
            entry["tail_path"] = str(tail_path)
        if loop_bar_s is not None and loop_bar_s > 0:
            entry["loop_bar_s"] = float(loop_bar_s)
        resolved.append(entry)
    resolved.sort(key=lambda s: float(s["start_s"]))
    for prev, cur in zip(resolved, resolved[1:]):
        prev_end = prev.get("end_s")
        if prev_end is not None and float(prev_end) > float(cur["start_s"]) + 1e-6:
            raise ValueError(
                f"Overlapping BGM segments: {prev['label']!r} ends at {prev_end}s "
                f"but {cur['label']!r} starts at {cur['start_s']}s"
            )
    return resolved
