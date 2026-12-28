#!/usr/bin/env python3
"""成片时间表：原片时钟先锁，成片时钟后排。

预览和 final_export 只读这一份。句间刀、冷开场、插入段改的是成片时间，
不改 HUD 取样用的原片时间。文件在媒体目录 logs/program.json。

schema version 1
----------------
- source_sync[]: clip、fit、offset_s。原片第 0 秒对应 FIT 开始后再过 offset_s 秒。锁死后不随成片改动。
- keeps[]: 句间刀留下的原片区间（含 open / run / close）。
- program[]: 成片片段。program_start_s 是这段第一帧在成片上的时间。
  hud 为真时，成片时间 t 的数据取样在 src_start_s + (t - program_start_s)，
  再加上 source_sync.offset_s 才是 FIT 时间。绝不拿 program 时间去查 FIT。
- overlays[]: 贴图。asset、program_start_s、program_end_s，可带 x/y/width/opacity/fade_in/fade_out/hold_last。
  手写的图必须带上量取时的成片时长；对不上，或之后时间表变了，就拒绝导出。
- transitions[]: 只在导出时做。
  wind（默认唯一转场）：换原片或冷开场进正片的接缝（lead→open、open→run、run→run、run→close）。
  不重叠、不缩短总时长。duration_s 默认 0.23s（30fps 下单侧 7 帧、总 14 帧零黑边无缝甩镜），
  并在接缝中心对齐 whoosh 峰值。同一条原片上的句间刀和插入段默认硬切；insert.transition 为 wind 或 xfade 才过渡。
  xfade（仅兼容旧表或显式指定 xfade_s > 0 / insert.transition=xfade 时生效）：两段重叠 duration_s，成片变短。
- transition_overrides{}: 可选，默认 {}。key 是接缝后段的 before_id。
  "cut" 抑制自动 wind，强制硬切；"wind" 或 {"type": "wind", "duration_s": <秒>} 在该接缝生成 wind，
  同原片也允许。没写 duration_s 时用 wind_s。这两种覆盖都不改变成片时长，也不把 subs_stale 设为 true。
- inserts[]: 外部视频或图文。不套跑步 HUD，只把后面的成片时间往后推。
- lead: 可选。冷开场若取自某段跑步原片，写在这里，用那段自己的原片时间画 HUD。
- hud: 记录鞋、天气、透明层规格。recorded=true 表示只记了数据，还没渲。
- frozen: 对口型前必须为 true。改刀点会清掉 frozen 并把 subs_stale 设为 true。
"""

from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path

import media_layout
import todo_list

VERSION = 1
PROGRAM_FILENAME = "program.json"
XFADE_S = 0.0
WIND_S = 0.23
DEFAULT_OVERLAY_PROFILE = "qtrle"
# 手写贴图允许的成片时长误差。小于一次 0.2s xfade，大于容器时长的零头。
OVERLAY_DURATION_TOLERANCE_S = 0.15
# 自动按 FIT 起止切分 HUD 时，丢弃短于 1.5 帧（30fps）的零头，避免 banker's rounding 切出 0 帧片段。
MIN_HUD_SLIVER_S = 0.05
ROLE_ORDER = {"cold_open": 0, "run": 1, "close": 2}
OPEN_STEM_RE = re.compile(r"(?:^|-)open(?:-(?!(?:hud|preview|final|trimtmp|stats)(?:-|$))[a-z0-9]+)?$")


def program_path(media_dir: Path | str) -> Path:
    return Path(media_dir).expanduser().resolve() / "logs" / PROGRAM_FILENAME


def empty_program(episode: str) -> dict:
    return {
        "version": VERSION,
        "episode": episode,
        "frozen": False,
        "subs_stale": False,
        "clock_offset_s": 0.0,
        "source_sync": [],
        "keeps": [],
        "program": [],
        "overlays": [],
        "transitions": [],
        "transition_overrides": {},
        "inserts": [],
        "lead": None,
        "xfade_s": XFADE_S,
        "wind_s": WIND_S,
        "hud": {"recorded": False, "overlay_profile": DEFAULT_OVERLAY_PROFILE},
    }


def clock_offset(table: dict) -> float:
    """相机时钟相对 FIT GPS 时间的偏差（秒）：FIT_time - camera_clock。正数=相机慢。"""
    raw = table.get("clock_offset_s")
    return 0.0 if raw is None else _finite(raw, "clock_offset_s")


def load(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("program timeline must be a JSON object")
    return data


def load_media(media_dir: Path | str) -> dict:
    path = program_path(media_dir)
    if not path.is_file():
        raise ValueError(f"program timeline not found: {path}")
    return load(path)


def save(media_dir: Path | str, table: dict) -> Path:
    path = program_path(media_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(table, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def load_or_init(media_dir: Path | str, episode: str) -> dict:
    path = program_path(media_dir)
    if path.is_file():
        return load(path)
    return empty_program(episode)


def classify_clip(name: str) -> str:
    stem = Path(name).stem
    if OPEN_STEM_RE.search(stem):
        return "cold_open"
    if "-close" in stem:
        return "close"
    if "-run-" in stem:
        return "run"
    raise ValueError(f"cannot classify clip role: {name}")


def seg_duration(seg: dict) -> float:
    return float(seg["src_end_s"]) - float(seg["src_start_s"])


def program_duration(table: dict) -> float:
    if not table["program"]:
        return 0.0
    last = table["program"][-1]
    return float(last["program_start_s"]) + seg_duration(last)


def _finite(value: object, label: str) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


def _check_range(start: float, end: float, label: str) -> None:
    if end <= start:
        raise ValueError(f"{label} end must be greater than start")
    if start < 0:
        raise ValueError(f"{label} start must be >= 0")


def _refuse_if_frozen(table: dict) -> None:
    if table.get("frozen"):
        raise ValueError("program is frozen; cuts, cold open, and inserts cannot change")


def _mark_stale_if_needed(table: dict, *, had_program: bool) -> None:
    if had_program:
        table["subs_stale"] = True
        table["frozen"] = False


def set_source_sync(table: dict, rows: list[dict]) -> dict:
    """锁原片 ↔ FIT。已有成片片段时不允许改 offset，避免 HUD 取样被悄悄换掉。"""
    _refuse_if_frozen(table)
    if table.get("program"):
        raise ValueError("source sync is locked once the program timeline exists")
    cleaned = []
    seen: set[str] = set()
    for row in rows:
        clip = str(row["clip"])
        if clip in seen:
            raise ValueError(f"duplicate source sync clip: {clip}")
        seen.add(clip)
        entry = {
            "clip": clip,
            "fit": str(row["fit"]),
            "offset_s": _finite(row.get("offset_s", 0.0), f"{clip} offset_s"),
        }
        if row.get("fit_duration_s") is not None:
            dur = _finite(row["fit_duration_s"], f"{clip} fit_duration_s")
            if dur <= 0:
                raise ValueError(f"{clip} fit_duration_s must be > 0")
            entry["fit_duration_s"] = dur
        if row.get("shoe_km_after") is not None:
            km = _finite(row["shoe_km_after"], f"{clip} shoe_km_after")
            if km < 0:
                raise ValueError(f"{clip} shoe_km_after must be >= 0")
            entry["shoe_km_after"] = km
        cleaned.append(entry)
    table["source_sync"] = cleaned
    return table


def record_hud(
    table: dict,
    *,
    shoe_name: str,
    shoe_km_after: float,
    weather_city: str | None,
    overlay_profile: str = DEFAULT_OVERLAY_PROFILE,
    video_end_time_mode: str = "file-modified",
) -> dict:
    """只记录 HUD 要用的数据，不渲染。"""
    if overlay_profile not in {"qtrle", "png", "prores4444"}:
        raise ValueError(f"unsupported overlay profile: {overlay_profile}")
    table["hud"] = {
        "recorded": True,
        "shoe_name": shoe_name,
        "shoe_km_after": _finite(shoe_km_after, "shoe_km_after"),
        "weather_city": weather_city,
        "overlay_profile": overlay_profile,
        "video_end_time_mode": video_end_time_mode,
    }
    return table


def _keep(clip: str, start: float, end: float) -> dict:
    _check_range(start, end, clip)
    return {"clip": clip, "src_start_s": start, "src_end_s": end}


def _sort_keeps(keeps: list[dict]) -> list[dict]:
    def key(row: dict) -> tuple:
        return (ROLE_ORDER[classify_clip(row["clip"])], row["clip"], float(row["src_start_s"]))

    ordered = sorted(keeps, key=key)
    by_clip: dict[str, float] = {}
    for row in ordered:
        prev = by_clip.get(row["clip"])
        if prev is not None and float(row["src_start_s"]) < prev:
            raise ValueError(f"overlapping keeps on {row['clip']}")
        by_clip[row["clip"]] = float(row["src_end_s"])
    return ordered


def upsert_keeps(table: dict, rows: list[dict]) -> dict:
    """按片段替换句间刀。不编码。已有成片时把字幕标成过期。"""
    _refuse_if_frozen(table)
    had = bool(table.get("program"))
    incoming = [_keep(str(r["clip"]), _finite(r["src_start_s"], "src_start_s"), _finite(r["src_end_s"], "src_end_s")) for r in rows]
    clips = {row["clip"] for row in incoming}
    kept = [row for row in table.get("keeps", []) if row["clip"] not in clips]
    table["keeps"] = _sort_keeps(kept + incoming)
    _rebuild(table)
    _mark_stale_if_needed(table, had_program=had)
    return table


def set_lead(table: dict, lead: dict | None) -> dict:
    """冷开场取自跑步原片时用。hud 取样走这段自己的原片时间，不是成片第 0 秒。"""
    _refuse_if_frozen(table)
    had = bool(table.get("program"))
    if lead is None:
        table["lead"] = None
    else:
        start = _finite(lead["src_start_s"], "lead src_start_s")
        end = _finite(lead["src_end_s"], "lead src_end_s")
        _check_range(start, end, "lead")
        table["lead"] = {
            "id": str(lead.get("id") or "lead"),
            "clip": str(lead["clip"]),
            "src_start_s": start,
            "src_end_s": end,
            "hud": bool(lead.get("hud", False)),
        }
    _rebuild(table)
    _mark_stale_if_needed(table, had_program=had)
    return table


def locate_program_span(table: dict, start_s: float, end_s: float, *, fps: int = 30) -> list[dict]:
    """把成片时间窗 [start_s, end_s] 按整数帧时间轴反查回原片片段，供冷开场提案生成 lead 命令。"""
    s0 = _finite(start_s, "start_s")
    s1 = _finite(end_s, "end_s")
    _check_range(s0, s1, "program span")
    timeline = frame_timeline(table, fps=fps)
    if not timeline:
        raise ValueError("program timeline is empty")
    total = frame_program_duration(table, fps=fps)
    if s0 >= total:
        raise ValueError(f"start_s ({s0:.3f}s) exceeds program duration ({total:.3f}s)")
    if s1 > total + 0.1:
        raise ValueError(f"end_s ({s1:.3f}s) exceeds program duration ({total:.3f}s)")
    matches: list[dict] = []
    for sl in timeline:
        p0 = sl["program_start_frame"] / fps
        p1 = (sl["program_start_frame"] + sl["frames"]) / fps
        ov0 = max(s0, p0)
        ov1 = min(s1, p1)
        if ov1 - ov0 < 0.001:
            continue
        src0 = round(float(sl["src_start_s"]) + (ov0 - p0), 3)
        src1 = round(float(sl["src_start_s"]) + (ov1 - p0), 3)
        if src1 <= src0:
            continue
        matches.append(
            {
                "seg_id": str(sl["id"]),
                "type": str(sl["type"]),
                "clip": str(sl["clip"]),
                "hud": bool(sl.get("hud")),
                "program_start_s": round(ov0, 3),
                "program_end_s": round(ov1, 3),
                "src_start_s": src0,
                "src_end_s": src1,
                "duration_s": round(src1 - src0, 3),
            }
        )
    if not matches:
        raise ValueError(f"no program segment overlaps [{s0:.3f}s, {s1:.3f}s]")
    return matches


def format_lead_command(
    media_dir: Path | str,
    match: dict,
    *,
    hud: bool | None = None,
) -> str:
    """将反查到的原片区间拼成可直接执行的 program_edl.py lead 命令。"""
    import shlex

    use_hud = bool(match.get("hud")) if hud is None else bool(hud)
    parts = [
        "python",
        "tools/program_edl.py",
        "--media-dir",
        str(media_dir),
        "lead",
        "--clip",
        str(match["clip"]),
        "--start",
        f"{float(match['src_start_s']):.3f}",
        "--end",
        f"{float(match['src_end_s']):.3f}",
    ]
    if use_hud:
        parts.append("--hud")
    return " ".join(shlex.quote(p) for p in parts)


def add_insert(table: dict, insert: dict) -> dict:
    _refuse_if_frozen(table)
    had = bool(table.get("program"))
    start = _finite(insert["src_start_s"], "insert src_start_s")
    end = _finite(insert["src_end_s"], "insert src_end_s")
    _check_range(start, end, "insert")
    transition = insert.get("transition") or "cut"
    if transition not in {"cut", "wind", "xfade"}:
        raise ValueError(f"insert transition must be cut, wind, or xfade, not {transition}")
    row = {
        "id": str(insert["id"]),
        "clip": str(insert["clip"]),
        "src_start_s": start,
        "src_end_s": end,
        "after_id": str(insert["after_id"]),
        "transition": transition,
    }
    inserts = [item for item in table.get("inserts", []) if item["id"] != row["id"]]
    inserts.append(row)
    table["inserts"] = inserts
    _rebuild(table)
    _mark_stale_if_needed(table, had_program=had)
    return table


def layout_signature(table: dict) -> list[list]:
    """贴图落笔时的成片分段。之后刀点、冷开场或插入一变，这张签名就对不上。"""
    signature = []
    for seg in table.get("program", []):
        signature.append(
            [
                str(seg["id"]),
                round(float(seg["program_start_s"]), 3),
                round(float(seg["src_start_s"]), 3),
                round(float(seg["src_end_s"]), 3),
            ]
        )
    return signature


def _normalize_signature(signature: object) -> list[list]:
    if not isinstance(signature, list):
        return []
    normalized = []
    for row in signature:
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            return []
        try:
            normalized.append(
                [
                    str(row[0]),
                    round(float(row[1]), 3),
                    round(float(row[2]), 3),
                    round(float(row[3]), 3),
                ]
            )
        except (TypeError, ValueError):
            return []
    return normalized


def signatures_match(got: object, want: object) -> bool:
    return _normalize_signature(got) == _normalize_signature(want)


def add_close_stats(table: dict, assets: list[str]) -> dict:
    """把数据图按 close 在成片上的时长均分，写进 overlays。不改刀点。

    句间刀会把 close 切成多段。数据图覆盖整块 close，不是只盖第一段。
    """
    program = table.get("program") or []
    idxs = [i for i, seg in enumerate(program) if seg["type"] == "close"]
    if not idxs:
        raise ValueError("close stats need a close segment")
    if idxs != list(range(idxs[0], idxs[-1] + 1)):
        raise ValueError("close stats need one contiguous close block")
    if not assets:
        raise ValueError("close stats need at least one image")
    table["overlays"] = [ov for ov in table.get("overlays", []) if ov.get("role") != "stats"]
    first = program[idxs[0]]
    last = program[idxs[-1]]
    start = float(first["program_start_s"])
    end = float(last["program_start_s"]) + seg_duration(last)
    step = (end - start) / len(assets)
    for index, asset in enumerate(assets):
        ov_end = end if index == len(assets) - 1 else start + (index + 1) * step
        add_overlay(
            table,
            {
                "asset": asset,
                "program_start_s": start + index * step,
                "program_end_s": ov_end,
                "role": "stats",
                "x": "40",
                "y": "(H-h)/2",
            },
        )
    return table


def add_overlay(table: dict, overlay: dict, *, expect_duration_s: float | None = None) -> dict:
    """贴图只占成片时间，不改刀点，也不把字幕标过期。

    手写的图（不是按 close 算出来的数据图）必须声明量取时的成片时长。
    和当前表差过容差就拒绝写入，避免把另一条成片的秒数套过来。
    """
    start = _finite(overlay["program_start_s"], "overlay program_start_s")
    end = _finite(overlay["program_end_s"], "overlay program_end_s")
    _check_range(start, end, "overlay")
    role = overlay.get("role")
    if role != "stats" and expect_duration_s is None:
        raise ValueError("graphic overlay requires expect_duration_s from the cut it was measured on")
    if expect_duration_s is not None:
        got = program_duration(table)
        want = _finite(expect_duration_s, "expect_duration_s")
        if abs(got - want) > OVERLAY_DURATION_TOLERANCE_S:
            raise ValueError(
                f"overlay {overlay.get('asset')} was measured on a {want:.3f}s cut "
                f"but this program is {got:.3f}s; refusing a misplaced graphic"
            )
    row = {
        "asset": str(overlay["asset"]),
        "program_start_s": start,
        "program_end_s": end,
        "authored_signature": layout_signature(table),
    }
    fade_in = overlay.get("fade_in")
    fade_out = overlay.get("fade_out")
    fi_val = _finite(fade_in, "overlay fade_in") if fade_in is not None else 0.0
    fo_val = _finite(fade_out, "overlay fade_out") if fade_out is not None else 0.0
    if fi_val < 0 or fo_val < 0:
        raise ValueError("overlay fade_in and fade_out must be non-negative")
    if fi_val + fo_val > (end - start) + 1e-6:
        raise ValueError(
            f"overlay fade_in ({fi_val:.3f}s) + fade_out ({fo_val:.3f}s) "
            f"exceeds overlay duration ({end - start:.3f}s)"
        )
    hold_last = overlay.get("hold_last")
    if hold_last is not None and not isinstance(hold_last, bool):
        raise ValueError("overlay hold_last must be a boolean")
    sfx = overlay.get("sfx")
    if sfx is not None and not isinstance(sfx, bool):
        raise ValueError("overlay sfx must be a boolean")
    for key in ("x", "y", "width", "opacity", "role"):
        if overlay.get(key) is not None:
            row[key] = overlay[key]
    if fade_in is not None:
        row["fade_in"] = fi_val
    if fade_out is not None:
        row["fade_out"] = fo_val
    if hold_last:
        row["hold_last"] = True
    if sfx is not None:
        row["sfx"] = sfx
    overlays = [ov for ov in table.get("overlays", []) if ov.get("asset") != row["asset"]]
    overlays.append(row)
    table["overlays"] = overlays
    return table


def _has_frame(start: float, end: float, fps: int = 30) -> bool:
    return (end - start) >= MIN_HUD_SLIVER_S and int(round(end * fps)) > int(round(start * fps))


def _segments_from_keep(keep: dict, sync_map: dict[str, dict], counts: dict[str, int]) -> list[dict]:
    """把一条保留区间转成成片片段；若跨 FIT 起止（如 open 里喊「开表」），自动按 FIT 窗口切开 HUD。"""
    clip = keep["clip"]
    role = classify_clip(clip)
    stem = Path(clip).stem
    s0 = float(keep["src_start_s"])
    s1 = float(keep["src_end_s"])
    sync = sync_map.get(clip)

    pieces: list[tuple[float, float, bool]]
    if role == "close":
        pieces = [(s0, s1, False)]
    elif sync is None:
        pieces = [(s0, s1, role == "run")]
    else:
        offset_s = float(sync["offset_s"])
        fit_start_src = -offset_s
        fit_dur = sync.get("fit_duration_s")
        fit_end_src = (float(fit_dur) - offset_s) if fit_dur is not None else math.inf
        active_start = max(s0, fit_start_src)
        active_end = min(s1, fit_end_src)
        if not _has_frame(active_start, active_end):
            pieces = [(s0, s1, False)]
        else:
            has_pre = _has_frame(s0, active_start)
            has_post = _has_frame(active_end, s1)
            hud_start = active_start if has_pre else s0
            hud_end = active_end if has_post else s1
            pieces = []
            if has_pre:
                pieces.append((s0, hud_start, False))
            pieces.append((hud_start, hud_end, True))
            if has_post:
                pieces.append((hud_end, s1, False))

    segments: list[dict] = []
    for start, end, hud_on in pieces:
        counts[stem] = counts.get(stem, 0) + 1
        segments.append(
            {
                "id": f"{stem}-{counts[stem]}",
                "type": role,
                "clip": clip,
                "src_start_s": start,
                "src_end_s": end,
                "program_start_s": 0.0,
                "hud": hud_on,
            }
        )
    return segments


def default_fades(segments: list[dict], xfade: float) -> list[float]:
    """冷开场进第一段跑、最后一段跑进 close，以及明确要求 xfade 的插入段，才重叠。

    跑步段之间的风刮不在这里。风刮不缩短成片。
    """
    fades = [0.0] * len(segments)
    run_idx = [i for i, seg in enumerate(segments) if seg["type"] == "run"]
    if run_idx and xfade > 0:
        first = run_idx[0]
        last = run_idx[-1]
        if first > 0 and segments[first - 1]["type"] == "cold_open":
            fades[first] = xfade
        if last + 1 < len(segments) and segments[last + 1]["type"] == "close":
            fades[last + 1] = xfade
    if xfade > 0:
        for index, seg in enumerate(segments):
            if seg["type"] == "insert" and seg.get("transition") == "xfade":
                fades[index] = xfade
    return fades


def _parse_transition_override(value: object) -> tuple[str, float | None]:
    """把一条覆盖读成 ("cut", None) 或 ("wind", duration_s | None)。"""
    if value == "cut":
        return "cut", None
    if value == "wind":
        return "wind", None
    if isinstance(value, dict) and value.get("type") == "wind":
        if set(value) - {"type", "duration_s"}:
            raise ValueError(f"invalid transition override: {value!r}")
        if "duration_s" not in value:
            return "wind", None
        duration = _finite(value["duration_s"], "duration_s")
        if duration <= 0:
            raise ValueError("duration_s must be > 0")
        return "wind", duration
    raise ValueError(f"invalid transition override: {value!r}")


def wind_seams(
    placed: list[dict],
    wind_s: float,
    *,
    lead_id: str | None = None,
    exclude_ids: set[str] | None = None,
    overrides: dict | None = None,
) -> list[dict]:
    """换原片或冷开场进正片的接缝统一记风刮。同原片句间刀及未指定转场的插入段保持硬切。

    overrides 按 before_id 覆盖：cut 抑制这条接缝的 wind；wind，或带 duration_s 的 wind，
    在这条接缝生成风刮，同原片也允许。没写 duration_s 时用 wind_s。
    """
    chosen = overrides or {}
    if wind_s <= 0 and not chosen:
        return []
    excluded = exclude_ids or set()
    seams = []
    for index in range(1, len(placed)):
        prev, seg = placed[index - 1], placed[index]
        if seg["id"] in excluded:
            continue
        forced: tuple[str, float | None] | None = None
        if seg["id"] in chosen:
            try:
                forced = _parse_transition_override(chosen[seg["id"]])
            except ValueError:
                forced = None
        if forced is not None and forced[0] == "cut":
            continue
        duration = float(wind_s if forced is None or forced[1] is None else forced[1])
        if duration <= 0:
            continue
        if forced is None:
            explicit = seg["type"] == "insert" and seg.get("transition") == "wind"
            not_insert = prev["type"] != "insert" and seg["type"] != "insert"
            lead_boundary = lead_id is not None and prev["id"] == lead_id
            auto = not_insert and (prev["clip"] != seg["clip"] or lead_boundary)
            if not explicit and not auto:
                continue
        seams.append(
            {
                "type": "wind",
                "at_program_s": float(seg["program_start_s"]),
                "duration_s": duration,
                "before_id": seg["id"],
            }
        )
    return seams


def reflow(segments: list[dict], fades: list[float]) -> tuple[list[dict], list[dict]]:
    if len(fades) != len(segments):
        raise ValueError("fade list does not match segments")
    placed: list[dict] = []
    transitions: list[dict] = []
    for index, seg in enumerate(segments):
        fade = float(fades[index])
        if index == 0:
            if fade:
                raise ValueError("the first segment cannot start with a transition")
            start = 0.0
        else:
            prev = placed[-1]
            start = float(prev["program_start_s"]) + seg_duration(prev) - fade
        if start < -1e-9:
            raise ValueError("transition is longer than the previous segment")
        placed.append({**seg, "program_start_s": start})
        if fade > 0:
            transitions.append(
                {
                    "type": "xfade",
                    "at_program_s": start,
                    "duration_s": fade,
                    "before_id": seg["id"],
                }
            )
    return placed, transitions


def _rebuild(table: dict) -> dict:
    counts: dict[str, int] = {}
    segments: list[dict] = []
    lead = table.get("lead")
    if lead:
        segments.append(
            {
                "id": lead["id"],
                "type": "cold_open",
                "clip": lead["clip"],
                "src_start_s": float(lead["src_start_s"]),
                "src_end_s": float(lead["src_end_s"]),
                "program_start_s": 0.0,
                "hud": bool(lead.get("hud")),
            }
        )
    sync_map = {row["clip"]: row for row in table.get("source_sync", [])}
    for keep in table.get("keeps", []):
        segments.extend(_segments_from_keep(keep, sync_map, counts))
    ids = {seg["id"] for seg in segments}
    for insert in table.get("inserts", []):
        if insert["after_id"] not in ids:
            raise ValueError(f"insert {insert['id']} after_id {insert['after_id']} is not in the program")
        if any(item["id"] == insert["id"] for item in segments):
            raise ValueError(f"duplicate segment id: {insert['id']}")
        at = next(i for i, seg in enumerate(segments) if seg["id"] == insert["after_id"])
        segments.insert(
            at + 1,
            {
                "id": insert["id"],
                "type": "insert",
                "clip": insert["clip"],
                "src_start_s": float(insert["src_start_s"]),
                "src_end_s": float(insert["src_end_s"]),
                "program_start_s": 0.0,
                "hud": False,
                "transition": insert.get("transition") or "cut",
            },
        )
        ids.add(insert["id"])
    xfade = float(table.get("xfade_s") if table.get("xfade_s") is not None else XFADE_S)
    wind_s = float(table.get("wind_s") if table.get("wind_s") is not None else WIND_S)
    placed, overlaps = reflow(segments, default_fades(segments, xfade))
    table["program"] = placed
    if table.get("transition_overrides") is None:
        table["transition_overrides"] = {}
    overrides = table.get("transition_overrides") or {}
    if not isinstance(overrides, dict):
        overrides = {}
    overlap_ids = {item["before_id"] for item in overlaps}
    lead_id = (table.get("lead") or {}).get("id")
    table["transitions"] = overlaps + wind_seams(
        placed, wind_s, lead_id=lead_id, exclude_ids=overlap_ids, overrides=overrides
    )
    return table


def set_transition_override(
    table: dict,
    before_id: str,
    kind: str | None,
    duration_s: float | None = None,
) -> dict:
    """覆盖一条接缝。kind 为 None 时清掉该 before_id 的覆盖，并重算 transitions。

    wind 与 cut 都不改变成片时长，所以不把 subs_stale 设为 True。
    before_id 必须是 program 里除第一段以外的片段。
    """
    program = list(table.get("program") or [])
    ids = [seg["id"] for seg in program]
    if before_id not in ids:
        raise ValueError(f"before_id {before_id} is not in the program")
    if ids[0] == before_id:
        raise ValueError(f"before_id {before_id} is the first segment and has no seam")
    raw = table.get("transition_overrides")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("transition_overrides must be an object")
    overrides = dict(raw)
    if kind is None:
        if duration_s is not None:
            raise ValueError("clearing a transition override does not take duration_s")
        overrides.pop(before_id, None)
    elif kind == "cut":
        if duration_s is not None:
            raise ValueError("cut override does not take duration_s")
        overrides[before_id] = "cut"
    elif kind == "wind":
        if duration_s is None:
            overrides[before_id] = "wind"
        else:
            duration = _finite(duration_s, "duration_s")
            if duration <= 0:
                raise ValueError("duration_s must be > 0")
            overrides[before_id] = {"type": "wind", "duration_s": duration}
    else:
        raise ValueError(f"unknown transition override: {kind}")
    table["transition_overrides"] = overrides
    _rebuild(table)
    return table


def sync_runs_from_disk(table: dict, media_dir: Path) -> dict:
    """按 HUD 的口径锁偏移：mtime 是原片结束，开始 = 结束 − 时长 + clock_offset_s，再减 FIT 开始。"""
    import ingest_run_media as ingest

    if table.get("program"):
        raise ValueError("source sync is locked once the program timeline exists")
    fits = media_layout.find_fits(media_dir)
    if len(fits) != 1:
        raise ValueError("need exactly one *-run-data.fit to lock source sync")
    fit_start, fit_end, _ = ingest.fit_window(fits[0])
    if fit_start is None:
        raise ValueError(f"FIT has no start time: {fits[0].name}")
    fit_duration_s = (fit_end - fit_start).total_seconds() if fit_end is not None else None
    fit_rel = media_layout.rel_media_path(fits[0], media_dir)
    drift = clock_offset(table)
    rows = []
    seen: set[Path] = set()
    has_run = False
    joined_closes = {
        p.stem for p in media_layout.glob_media(media_dir, "*-close.mp4", subdirs=(media_layout.RAW_DIR,))
        if not any(part in p.stem for part in ("hud", "raw", "preview", "final", "stats", "trimtmp"))
    }
    for pattern in ("*-open.mp4", "*-open-*.mp4", "*-run-*.mp4", "*-close.mp4", "*-close-*.mp4"):
        for path in media_layout.glob_media(media_dir, pattern, subdirs=(media_layout.RAW_DIR,)):
            if path in seen:
                continue
            if any(part in path.stem for part in ("hud", "raw", "preview", "final", "stats", "trimtmp")):
                continue
            if joined_closes and re.search(r"-close-\d+$", path.stem):
                continue
            seen.add(path)
            duration = ingest.run_ffprobe_duration(path)
            if not duration:
                raise ValueError(f"cannot read duration: {path.name}")
            video_start = ingest.video_window(path, duration)[0]
            clip_rel = media_layout.rel_media_path(path, media_dir)
            if classify_clip(clip_rel) == "run":
                has_run = True
            entry: dict = {
                "clip": clip_rel,
                "fit": fit_rel,
                "offset_s": (video_start - fit_start).total_seconds() + drift,
            }
            if fit_duration_s is not None:
                entry["fit_duration_s"] = fit_duration_s
            rows.append(entry)
    if not rows or not has_run:
        raise ValueError("no run clips to lock")
    return set_source_sync(table, rows)


def ensure_clip_source_sync(table: dict, media_dir: Path, clip_rel: str) -> dict:
    """若旧时间表的 source_sync 还没收录某个原片（如 open），从磁盘探测补进。"""
    if any(row["clip"] == clip_rel for row in table.get("source_sync", [])):
        return table
    import sys
    ingest_dir = str(Path(__file__).resolve().parent / "ingest")
    if ingest_dir not in sys.path:
        sys.path.insert(0, ingest_dir)
    import ingest_run_media as ingest

    fits = media_layout.find_fits(media_dir)
    if len(fits) != 1:
        raise ValueError("need exactly one *-run-data.fit to add clip to source_sync")
    fit_start, fit_end, _ = ingest.fit_window(fits[0])
    if fit_start is None:
        raise ValueError(f"FIT has no start time: {fits[0].name}")
    clip_path = media_layout.resolve_media_path(media_dir, clip_rel, subdirs=(media_layout.RAW_DIR,))
    if not clip_path.is_file():
        raise ValueError(f"clip not found: {clip_path}")
    duration = ingest.run_ffprobe_duration(clip_path)
    if not duration:
        raise ValueError(f"cannot read duration: {clip_path.name}")
    video_start = ingest.video_window(clip_path, duration)[0]
    entry: dict = {
        "clip": clip_rel,
        "fit": media_layout.rel_media_path(fits[0], media_dir),
        "offset_s": (video_start - fit_start).total_seconds() + clock_offset(table),
    }
    if fit_end is not None:
        entry["fit_duration_s"] = (fit_end - fit_start).total_seconds()
    table.setdefault("source_sync", []).append(entry)
    return table


def calibrate_clock(
    table: dict,
    *,
    clock_offset_s: float,
    anchor: dict | None = None,
) -> dict:
    """校准全片相机时钟偏移（FIT_time - camera_clock），平移 source_sync 并重算 HUD 切分。"""
    _refuse_if_frozen(table)
    if table.get("inserts"):
        raise ValueError(
            "cannot calibrate clock after inserts are placed; calibrate before layout or remove inserts first"
        )
    new_offset = round(_finite(clock_offset_s, "clock_offset_s"), 4)
    old_offset = clock_offset(table)
    delta = new_offset - old_offset
    for row in table.get("source_sync", []):
        row["offset_s"] = round(float(row["offset_s"]) + delta, 6)
    table["clock_offset_s"] = new_offset
    if anchor is not None:
        table["clock_calibration"] = dict(anchor)
    had = bool(table.get("program"))
    before_dur = program_duration(table) if had else 0.0
    if table.get("keeps") or table.get("lead"):
        _rebuild(table)
        after_dur = program_duration(table)
        if had and abs(after_dur - before_dur) > 1e-4:
            table["subs_stale"] = True
            table["frozen"] = False
        elif had and table.get("overlays"):
            # 同一原片切分 HUD 不改变成片总长与任意画面时刻，刷新贴图签名避免误判过期。
            sig = layout_signature(table)
            for ov in table["overlays"]:
                if "authored_signature" in ov:
                    ov["authored_signature"] = sig
    return table


def calibrate_clock_from_clip(
    table: dict,
    clip: str,
    src_s: float,
    *,
    source: str = "manual",
) -> dict:
    """以某段原片上的「开表」时刻 src_s 对齐 FIT_start（fit_time=0），反推全片 clock_offset_s。"""
    _refuse_if_frozen(table)
    at = _finite(src_s, "src_s")
    if at < 0:
        raise ValueError("src_s must be >= 0")
    row = next((r for r in table.get("source_sync", []) if r["clip"] == clip), None)
    if row is None:
        raise ValueError(f"no source sync for {clip}")
    # 目标：new_row_offset + at == 0  =>  delta = -(old_row_offset + at)
    new_clock_offset = clock_offset(table) - (float(row["offset_s"]) + at)
    return calibrate_clock(
        table,
        clock_offset_s=new_clock_offset,
        anchor={"clip": clip, "src_s": round(at, 3), "source": source},
    )


def adopt_full_clips(table: dict, clips: list[dict]) -> dict:
    """把现成工作片整段记成保留区间。不探测、不重编码。用于字幕已经对准当前成片的试跑。"""
    rows = []
    for clip in clips:
        rows.append(
            {
                "clip": clip["clip"],
                "src_start_s": 0.0,
                "src_end_s": _finite(clip["duration_s"], f"{clip['clip']} duration"),
            }
        )
    return upsert_keeps(table, rows)


def freeze(table: dict) -> dict:
    problems = validate(table, require_frozen=False)
    if problems:
        raise ValueError("; ".join(problems))
    if not table.get("hud", {}).get("recorded"):
        raise ValueError("cannot freeze before HUD data is recorded")
    if not any(seg["type"] == "run" or seg.get("hud") for seg in table["program"]):
        raise ValueError("cannot freeze without a run segment")
    table["frozen"] = True
    return table


def validate(table: dict, *, require_frozen: bool = False, check_subs_stale: bool = True) -> list[str]:
    """返回问题列表。空列表表示时间表自洽。"""
    problems: list[str] = []
    if table.get("version") != VERSION:
        problems.append(f"unsupported version {table.get('version')}")
        return problems
    if table.get("clock_offset_s") is not None:
        try:
            _finite(table["clock_offset_s"], "clock_offset_s")
        except ValueError as exc:
            problems.append(str(exc))
    sync = {row["clip"]: row for row in table.get("source_sync", [])}
    if len(sync) != len(table.get("source_sync", [])):
        problems.append("duplicate source_sync clip")
    for row in table.get("source_sync", []):
        try:
            _finite(row["offset_s"], "offset_s")
        except ValueError as exc:
            problems.append(str(exc))
    try:
        ordered = _sort_keeps(list(table.get("keeps", [])))
    except ValueError as exc:
        problems.append(str(exc))
        ordered = list(table.get("keeps", []))
    if ordered != list(table.get("keeps", [])):
        problems.append("keeps are not in program order")
    expected_segments, expected_transitions = _expected_layout(table)
    program = table.get("program", [])
    if len(program) != len(expected_segments):
        problems.append("program does not match keeps, lead, and inserts")
    else:
        for got, want in zip(program, expected_segments, strict=True):
            for key in ("id", "type", "clip", "hud"):
                if got.get(key) != want.get(key):
                    problems.append(f"segment {want['id']} {key} drifted")
                    break
            if abs(float(got["src_start_s"]) - float(want["src_start_s"])) > 1e-6:
                problems.append(f"segment {got['id']} source start drifted")
            if abs(float(got["src_end_s"]) - float(want["src_end_s"])) > 1e-6:
                problems.append(f"segment {got['id']} source end drifted")
            if abs(float(got["program_start_s"]) - float(want["program_start_s"])) > 1e-4:
                problems.append(f"segment {got['id']} program_start drifted")
    if table.get("transitions") != expected_transitions and _transitions_close(table.get("transitions", []), expected_transitions):
        pass
    elif not _transitions_close(table.get("transitions", []), expected_transitions):
        problems.append("transitions do not match the program layout")
    problems.extend(_transition_override_problems(table))
    for seg in program:
        if seg["type"] == "insert" and seg.get("hud"):
            problems.append(f"insert {seg['id']} cannot carry a running HUD")
        if seg.get("hud") and seg["clip"] not in sync:
            problems.append(f"{seg['id']} HUD clip is not in source_sync")
        if seg["type"] == "run" and seg["clip"] not in sync:
            problems.append(f"run clip {seg['clip']} has no source sync")
    _check_keep_partition(table, problems)
    total = program_duration(table) if program else 0.0
    current_signature = layout_signature(table)
    for ov in table.get("overlays", []):
        if "authored_signature" not in ov:
            problems.append(f"overlay {ov.get('asset')} has no timeline signature; place it again before export")
        elif not signatures_match(ov.get("authored_signature"), current_signature):
            problems.append(f"overlay {ov.get('asset')} no longer matches the program timeline; refusing export")
        try:
            start = _finite(ov["program_start_s"], "overlay start")
            end = _finite(ov["program_end_s"], "overlay end")
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if end <= start:
            problems.append(f"overlay {ov.get('asset')} ends before it starts")
        elif program and end > total + 1e-3:
            problems.append(f"overlay {ov.get('asset')} extends past the program")
        try:
            fi_val = _finite(ov["fade_in"], "overlay fade_in") if ov.get("fade_in") is not None else 0.0
            fo_val = _finite(ov["fade_out"], "overlay fade_out") if ov.get("fade_out") is not None else 0.0
        except ValueError as exc:
            problems.append(str(exc))
        else:
            if fi_val < 0 or fo_val < 0:
                problems.append(f"overlay {ov.get('asset')} has negative fade_in/fade_out")
            elif end > start and fi_val + fo_val > (end - start) + 1e-6:
                problems.append(f"overlay {ov.get('asset')} fade_in + fade_out exceeds duration")
        if "hold_last" in ov and not isinstance(ov["hold_last"], bool):
            problems.append(f"overlay {ov.get('asset')} hold_last must be a boolean")
    try:
        frame_timeline(table)
    except ValueError as exc:
        problems.append(str(exc))
    if require_frozen and not table.get("frozen"):
        problems.append("program is not frozen")
    if check_subs_stale and table.get("subs_stale"):
        problems.append("subtitles are stale; realign them to this timeline")
    return problems


def _transition_override_problems(table: dict) -> list[str]:
    raw = table.get("transition_overrides", {})
    if raw is None:
        return []
    if not isinstance(raw, dict):
        return ["transition_overrides must be an object"]
    ids = [seg.get("id") for seg in table.get("program", [])]
    found: list[str] = []
    for key, value in raw.items():
        if not ids or key not in ids or key == ids[0]:
            found.append(f"transition override {key} does not sit on a seam")
            continue
        try:
            _parse_transition_override(value)
        except ValueError as exc:
            found.append(str(exc))
    return found


def _expected_layout(table: dict) -> tuple[list[dict], list[dict]]:
    raw_overrides = table.get("transition_overrides") or {}
    scratch = {
        "source_sync": table.get("source_sync", []),
        "keeps": table.get("keeps", []),
        "lead": table.get("lead"),
        "inserts": table.get("inserts", []),
        "xfade_s": table.get("xfade_s", XFADE_S),
        "wind_s": table.get("wind_s", WIND_S),
        "transition_overrides": raw_overrides if isinstance(raw_overrides, dict) else {},
        "program": [],
        "transitions": [],
    }
    try:
        _rebuild(scratch)
    except ValueError:
        return [], []
    return scratch["program"], scratch["transitions"]


def _transitions_close(got: list[dict], want: list[dict]) -> bool:
    if len(got) != len(want):
        return False
    for left, right in zip(got, want, strict=True):
        if left.get("type") != right.get("type") or left.get("before_id") != right.get("before_id"):
            return False
        if abs(float(left["duration_s"]) - float(right["duration_s"])) > 1e-6:
            return False
        if abs(float(left["at_program_s"]) - float(right["at_program_s"])) > 1e-4:
            return False
    return True


def _coalesce_ranges(ranges: list[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for start, end in ranges:
        if merged and abs(start - merged[-1][1]) <= 1e-6:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _check_keep_partition(table: dict, problems: list[str]) -> None:
    """open / run / close 的成片片段必须刚好盖住 keeps。lead 和插入段不参与对账。"""
    lead_id = (table.get("lead") or {}).get("id")
    from_program: dict[str, list[tuple[float, float]]] = {}
    for seg in table.get("program", []):
        if seg["type"] == "insert" or seg["id"] == lead_id:
            continue
        from_program.setdefault(seg["clip"], []).append((float(seg["src_start_s"]), float(seg["src_end_s"])))
    keep_map: dict[str, list[tuple[float, float]]] = {}
    for keep in table.get("keeps", []):
        keep_map.setdefault(keep["clip"], []).append((float(keep["src_start_s"]), float(keep["src_end_s"])))
    if set(from_program) != set(keep_map):
        problems.append("program clips do not match keeps")
        return
    for clip, want in keep_map.items():
        got = _coalesce_ranges(from_program.get(clip, []))
        expected = _coalesce_ranges(want)
        if len(got) != len(expected) or any(
            abs(a[0] - b[0]) > 1e-6 or abs(a[1] - b[1]) > 1e-6
            for a, b in zip(got, expected, strict=True)
        ):
            problems.append(f"program ranges for {clip} do not match keeps")


def layers_at(table: dict, program_t: float) -> list[dict]:
    """这个成片时间上还露着的片段。xfade 重叠时两段都在，后一段在上面。"""
    hits = []
    for seg in table.get("program", []):
        end = float(seg["program_start_s"]) + seg_duration(seg)
        if float(seg["program_start_s"]) <= program_t < end:
            src = float(seg["src_start_s"]) + (program_t - float(seg["program_start_s"]))
            hits.append({**seg, "src_s": src})
    return hits


def hud_source_time(table: dict, program_t: float) -> tuple[str, float] | None:
    """成片时间 → 最上面那层的原片时间。没有 HUD 就返回 None。"""
    hits = [layer for layer in layers_at(table, program_t) if layer.get("hud")]
    if not hits:
        return None
    top = hits[-1]
    return top["clip"], top["src_s"]


def fit_time(table: dict, clip: str, src_s: float) -> float:
    for row in table.get("source_sync", []):
        if row["clip"] == clip:
            return float(row["offset_s"]) + src_s
    raise ValueError(f"no source sync for {clip}")


def source_to_program(table: dict, clip: str, src_s: float) -> float | None:
    """原片时间 → 成片时间。被剪掉的秒返回 None。"""
    for seg in table.get("program", []):
        if seg["clip"] != clip:
            continue
        if float(seg["src_start_s"]) <= src_s < float(seg["src_end_s"]):
            return float(seg["program_start_s"]) + (src_s - float(seg["src_start_s"]))
    return None


def program_slices(table: dict) -> list[dict]:
    """预览和导出共用的切片。只含原片区间和成片起点，不含第二套刀法。"""
    return [
        {
            "id": seg["id"],
            "type": seg["type"],
            "clip": seg["clip"],
            "src_start_s": float(seg["src_start_s"]),
            "src_end_s": float(seg["src_end_s"]),
            "program_start_s": float(seg["program_start_s"]),
            "hud": bool(seg.get("hud")),
        }
        for seg in table.get("program", [])
    ]


def preview_presentation(table: dict, fps: int = 30) -> list[dict]:
    """预览不做叠化，只把 xfade 的时长从非跑步那一侧剪掉，让成片时长和导出一致。

    跑步段的原片区间不动。窗口和 xfade 都落到和导出同一组整数帧上。
    若 cold_open/close 末尾（如 open 跨开表切出的短尾）短于 xfade，把剩余扣减顺延到相邻同侧段，
    不留下 <=0 秒的空预览项。
    """
    timeline = frame_timeline(table, fps)
    head_trim = [0] * len(timeline)
    tail_trim = [0] * len(timeline)
    for index, sl in enumerate(timeline):
        fade_n = int(sl["fade_frames"])
        if not fade_n:
            continue
        if sl["type"] != "run":
            rem = fade_n
            pos = index
            while rem > 0 and pos < len(timeline) and timeline[pos]["type"] == sl["type"]:
                avail = max(0, int(timeline[pos]["frames"]) - head_trim[pos] - tail_trim[pos])
                take = min(avail, rem)
                head_trim[pos] += take
                rem -= take
                pos += 1
        elif index > 0 and timeline[index - 1]["type"] != "run":
            side_type = timeline[index - 1]["type"]
            rem = fade_n
            pos = index - 1
            while rem > 0 and pos >= 0 and timeline[pos]["type"] == side_type:
                avail = max(0, int(timeline[pos]["frames"]) - head_trim[pos] - tail_trim[pos])
                take = min(avail, rem)
                tail_trim[pos] += take
                rem -= take
                pos -= 1
    out = []
    for index, sl in enumerate(timeline):
        if int(sl["frames"]) - head_trim[index] - tail_trim[index] <= 0:
            continue
        out.append(
            {
                "id": sl["id"],
                "type": sl["type"],
                "clip": sl["clip"],
                "src_start_s": sl["src_start_s"],
                "src_end_s": sl["src_end_s"],
                "program_start_s": sl["program_start_frame"] / fps,
                "hud": bool(sl["hud"]),
                "trim_head_s": head_trim[index] / fps,
                "trim_tail_s": tail_trim[index] / fps,
            }
        )
    return out


def preview_actions(table: dict) -> list[dict]:
    """播放清单用的区间，包括句间刀切开的每一段。

    入点和时长就是落帧后的时间表：xfade 已从非跑步一侧扣掉，风刮不扣。
    不把关键帧前面的预卷算进去。mode 仍是 copy，表示直接播原片、不重编码。
    """
    return [{**sl, "mode": "copy", "reason": ""} for sl in preview_presentation(table)]


def wind_transitions(table: dict) -> list[dict]:
    return [item for item in table.get("transitions", []) if item.get("type") == "wind"]


def export_slices(table: dict, fps: int = 30) -> list[dict]:
    """和预览同一组落帧后的原片区间。"""
    return [
        {
            "id": sl["id"],
            "type": sl["type"],
            "clip": sl["clip"],
            "src_start_s": sl["src_start_s"],
            "src_end_s": sl["src_end_s"],
            "program_start_s": sl["program_start_frame"] / fps,
            "hud": bool(sl["hud"]),
        }
        for sl in frame_timeline(table, fps)
    ]


def hud_jobs(table: dict, fps: int = 30) -> list[dict]:
    """导出时只给留下的、要画 HUD 的区间渲透明层。区间和画面裁切是同一组帧。"""
    profile = table.get("hud", {}).get("overlay_profile") or DEFAULT_OVERLAY_PROFILE
    jobs = []
    for sl in frame_timeline(table, fps):
        if not sl["hud"]:
            continue
        jobs.append(
            {
                "clip": sl["clip"],
                "src_start_s": sl["src_start_s"],
                "src_end_s": sl["src_end_s"],
                "overlay_profile": profile,
            }
        )
    return jobs


def kept_alpha_mtime(original_end: float, duration: float, src_end: float) -> float:
    """裁下来的片段把 mtime 设成这个值，gopro 用「结束减时长」才会对上原片时间。"""
    return float(original_end) - (float(duration) - float(src_end))


def frame_range(start: float, end: float, fps: int = 30) -> tuple[int, int]:
    """预览和导出共用的帧边界。"""
    start_frame = int(round(float(start) * fps))
    end_frame = int(round(float(end) * fps))
    if end_frame <= start_frame:
        raise ValueError("range is shorter than one frame")
    return start_frame, end_frame


def snap_frames(seconds: float, fps: int = 30) -> int:
    return max(0, int(round(float(seconds) * fps)))


def frame_timeline(table: dict, fps: int = 30) -> list[dict]:
    """原片窗口和 xfade 都落到整数帧。

    xfade 的 offset 用这一帧数，不用未对齐的浮点累计。浮点 offset 一旦
    越过 fps 滤镜实际吐出的长度，下一段（常见是 close）会被丢掉。
    """
    if fps <= 0:
        raise ValueError("fps must be positive")
    fades = {
        item["before_id"]: float(item["duration_s"])
        for item in table.get("transitions", [])
        if item.get("type", "xfade") == "xfade"
    }
    placed: list[dict] = []
    acc = 0
    for index, sl in enumerate(program_slices(table)):
        start_f, end_f = frame_range(sl["src_start_s"], sl["src_end_s"], fps)
        count = end_f - start_f
        fade_n = 0
        if index:
            fade = fades.get(sl["id"], 0.0)
            if fade > 0:
                fade_n = max(1, snap_frames(fade, fps))
                if fade_n >= acc:
                    raise ValueError(
                        f"xfade of {fade_n} frames before {sl['id']} is longer than the "
                        f"previous {acc} frames; refusing to drop {sl['id']}"
                    )
        program_start = 0 if index == 0 else acc - fade_n
        placed.append(
            {
                **sl,
                "src_start_s": start_f / fps,
                "src_end_s": end_f / fps,
                "src_start_frame": start_f,
                "src_end_frame": end_f,
                "frames": count,
                "fade_frames": fade_n,
                "program_start_frame": program_start,
            }
        )
        acc = program_start + count
    return placed


def frame_program_duration(table: dict, fps: int = 30) -> float:
    timeline = frame_timeline(table, fps)
    if not timeline:
        return 0.0
    last = timeline[-1]
    return (last["program_start_frame"] + last["frames"]) / fps


def light_video_args(target_codec: str) -> list[str]:
    """单段实在无法 copy 时的轻压上限。预览默认不走这里。禁止靠近原片的 49Mbps。"""
    if target_codec in {"hevc", "h265"}:
        return ["-c:v", "hevc_videotoolbox", "-b:v", "8M", "-tag:v", "hvc1"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"]


def _parse_timecode_arg(value: str) -> float:
    """支持纯秒数（104.35）或 MM:SS / HH:MM:SS（1:44.35）。"""
    text = str(value).strip()
    if not text:
        raise argparse.ArgumentTypeError("empty time value")
    parts = text.split(":")
    if any(p.lstrip().startswith("-") for p in parts):
        raise argparse.ArgumentTypeError(f"timecode must be >= 0: {value}")
    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid timecode: {value}") from exc
    if not all(math.isfinite(n) for n in nums):
        raise argparse.ArgumentTypeError(f"invalid timecode: {value}")
    if len(nums) == 1:
        sec = nums[0]
    elif len(nums) == 2:
        if nums[1] >= 60:
            raise argparse.ArgumentTypeError(f"invalid MM:SS timecode: {value}")
        sec = nums[0] * 60.0 + nums[1]
    elif len(nums) == 3:
        if nums[1] >= 60 or nums[2] >= 60:
            raise argparse.ArgumentTypeError(f"invalid HH:MM:SS timecode: {value}")
        sec = nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]
    else:
        raise argparse.ArgumentTypeError(f"invalid timecode: {value}")
    return sec


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read and update logs/program.json.")
    parser.add_argument("--media-dir", required=True)
    sub = parser.add_subparsers(dest="cmd", required=True)

    init_p = sub.add_parser("init")
    init_p.add_argument("--episode", required=True)

    sub.add_parser("sync-from-disk", help="Lock run clip offsets from mtime and FIT before any program segments exist")

    sync_p = sub.add_parser("sync")
    sync_p.add_argument("--clip", required=True)
    sync_p.add_argument("--fit", required=True)
    sync_p.add_argument("--offset", type=float, required=True)

    cal_p = sub.add_parser(
        "calibrate",
        help="Calibrate camera clock offset (FIT_time - camera_clock) via clip start-watch anchor or explicit seconds",
    )
    cal_p.add_argument("--clip", help="Clip containing the watch-start moment (e.g. raw/YYYY-MM-DD-open.mp4)")
    cal_p.add_argument("--at", type=_parse_timecode_arg, help="Source time in --clip where watch starts (sec or MM:SS)")
    cal_p.add_argument("--offset", type=float, help="Explicit clock_offset_s (= FIT_time - camera_clock)")
    cal_p.add_argument("--source", default="manual", choices=("manual", "beep", "asr"))

    keeps_p = sub.add_parser("keeps")
    keeps_p.add_argument("--clip", required=True)
    keeps_p.add_argument("--windows", required=True, help="start-end,start-end in source seconds")

    adopt_p = sub.add_parser("adopt")
    adopt_p.add_argument("--episode", required=True, help="YYYY-MM-DD-slug；用来初始化时间表")

    hud_p = sub.add_parser("record-hud")
    hud_p.add_argument("-sn", "--shoe-name", required=True)
    hud_p.add_argument("-sk", "--shoe-km-after", type=float, required=True)
    hud_p.add_argument("--weather-city", default="shanghai")
    hud_p.add_argument("--no-weather", action="store_true")
    hud_p.add_argument("--overlay-profile", default=DEFAULT_OVERLAY_PROFILE, choices=("qtrle", "png", "prores4444"))

    lead_p = sub.add_parser("lead")
    lead_p.add_argument("--clip", required=True)
    lead_p.add_argument("--start", type=float, required=True)
    lead_p.add_argument("--end", type=float, required=True)
    lead_p.add_argument("--hud", action="store_true")

    loc_p = sub.add_parser("locate-lead", help="Map a program time span back to source clip and print lead command")
    loc_p.add_argument("--start", type=_parse_timecode_arg, required=True, help="Program start (sec or MM:SS / HH:MM:SS)")
    loc_p.add_argument("--end", type=_parse_timecode_arg, required=True, help="Program end (sec or MM:SS / HH:MM:SS)")
    loc_hud = loc_p.add_mutually_exclusive_group()
    loc_hud.add_argument("--hud", action="store_true", help="Force --hud in generated lead command")
    loc_hud.add_argument("--no-hud", action="store_true", help="Omit --hud in generated lead command")
    loc_p.add_argument("--json", action="store_true", help="Print matches as JSON")

    ins_p = sub.add_parser("insert")
    ins_p.add_argument("--id", required=True)
    ins_p.add_argument("--clip", required=True)
    ins_p.add_argument("--start", type=float, required=True)
    ins_p.add_argument("--end", type=float, required=True)
    ins_p.add_argument("--after-id", required=True)
    ins_p.add_argument("--transition", choices=("cut", "wind", "xfade"), default="cut")

    trans_p = sub.add_parser(
        "transition",
        help="Override one seam (cut or wind) without changing program duration",
    )
    trans_p.add_argument("--before", required=True, help="before_id: the segment this seam leads into")
    trans_p.add_argument("--type", choices=("cut", "wind"))
    trans_p.add_argument("--duration", type=float, help="Wind seconds; only with --type wind")
    trans_p.add_argument("--clear", action="store_true", help="Remove the override for --before")

    ov_p = sub.add_parser("overlay")
    ov_p.add_argument("--asset", required=True)
    ov_p.add_argument("--start", type=float, required=True)
    ov_p.add_argument("--end", type=float, required=True)
    ov_p.add_argument("--x")
    ov_p.add_argument("--y")
    ov_p.add_argument("--width", type=int)
    ov_p.add_argument("--opacity", type=float)
    ov_p.add_argument("--fade-in", type=float, help="Alpha fade-in seconds at overlay start")
    ov_p.add_argument("--fade-out", type=float, help="Alpha fade-out seconds at overlay end")
    ov_p.add_argument(
        "--hold-last",
        action="store_true",
        help="Hold/clone the final frame of a short video overlay across start..end (including 120s segment cuts)",
    )
    ov_p.add_argument("--role", choices=("stats", "graphic"))
    ov_p.add_argument(
        "--expect-duration",
        type=float,
        required=True,
        help="Duration in seconds of the cut these overlay times were measured on. Refuses if this program differs by more than 0.15s",
    )

    stats_p = sub.add_parser("close-stats")
    stats_p.add_argument("--assets", required=True, help="Comma-separated image names, in order")

    sub.add_parser("layout", help="Mark cold open / overlays / inserts as entered. Does not freeze")
    sub.add_parser("freeze")
    sub.add_parser("validate")
    sub.add_parser("show")
    args = parser.parse_args(argv)
    media = Path(args.media_dir)
    try:
        if args.cmd == "init":
            table = empty_program(args.episode)
            save(media, table)
        elif args.cmd == "sync-from-disk":
            table = load_or_init(media, media.name)
            save(media, sync_runs_from_disk(table, media))
            todo_list.mark(media, "ingest", "done")
        elif args.cmd == "sync":
            table = load_media(media)
            rows = [row for row in table["source_sync"] if row["clip"] != args.clip]
            rows.append({"clip": args.clip, "fit": args.fit, "offset_s": args.offset})
            save(media, set_source_sync(table, rows))
            todo_list.mark(media, "ingest", "done")
        elif args.cmd == "calibrate":
            table = load_media(media)
            if args.offset is not None and (args.clip is not None or args.at is not None):
                raise SystemExit("pass either --offset or (--clip and --at), not both")
            # 确保既有 keeps 涉及的原片都在 source_sync 里（兼容旧 program.json 仅收录 run-* 的情况）
            for keep in table.get("keeps", []):
                keep_clip = str(keep["clip"])
                if not any(r["clip"] == keep_clip for r in table.get("source_sync", [])):
                    try:
                        ensure_clip_source_sync(table, media, keep_clip)
                    except ValueError:
                        pass
            if args.offset is not None:
                save(media, calibrate_clock(table, clock_offset_s=args.offset, anchor={"source": args.source}))
            elif args.clip is not None and args.at is not None:
                clip_rel = media_layout.rel_media_path(
                    media_layout.resolve_media_path(media, args.clip, subdirs=(media_layout.RAW_DIR,)),
                    media,
                )
                ensure_clip_source_sync(table, media, clip_rel)
                save(media, calibrate_clock_from_clip(table, clip_rel, args.at, source=args.source))
            else:
                raise SystemExit("calibrate needs --offset <sec> or (--clip <path> --at <sec>)")
            if table.get("subs_stale"):
                todo_list.clear_prep(media)
                try:
                    todo_list.mark(media, "subs", "stale")
                except ValueError:
                    pass
            else:
                todo_list.clear_prep(media, ("hud-render",))
            print(f"clock_offset_s={clock_offset(table):+.3f}s")
        elif args.cmd == "keeps":
            table = load_media(media)
            windows = []
            for part in args.windows.split(","):
                left, right = part.split("-", 1)
                windows.append({"clip": args.clip, "src_start_s": float(left), "src_end_s": float(right)})
            save(media, upsert_keeps(table, windows))
            todo_list.clear_prep(media)
        elif args.cmd == "adopt":
            table = load_or_init(media, args.episode)
            save(media, adopt_clips_on_disk(table, media))
            todo_list.clear_prep(media)
            todo_list.mark(media, "edl", "done")
        elif args.cmd == "close-stats":
            table = load_media(media)
            assets = [
                media_layout.rel_media_path(
                    media_layout.resolve_media_path(media, part.strip(), subdirs=(media_layout.DATA_DIR, media_layout.STILLS_DIR)),
                    media,
                )
                for part in args.assets.split(",")
                if part.strip()
            ]
            save(media, add_close_stats(table, assets))
        elif args.cmd == "layout":
            table = load_media(media)
            if not table.get("frozen"):
                before = [round(float(seg["program_start_s"]), 4) for seg in table.get("program", [])]
                _rebuild(table)
                after = [round(float(seg["program_start_s"]), 4) for seg in table.get("program", [])]
                if before and before != after:
                    table["subs_stale"] = True
                    save(media, table)
                    todo_list.clear_prep(media)
                else:
                    save(media, table)
            if not any(seg["type"] == "run" or seg.get("hud") for seg in table.get("program", [])):
                raise SystemExit("program has no run segment")
            structural = [item for item in validate(table) if "stale" not in item]
            if structural:
                raise SystemExit("program timeline: " + "; ".join(structural))
            todo_list.mark(media, "layout", "done")
        elif args.cmd == "record-hud":
            table = load_media(media)
            city = None if args.no_weather else args.weather_city
            save(media, record_hud(
                table,
                shoe_name=args.shoe_name,
                shoe_km_after=args.shoe_km_after,
                weather_city=city,
                overlay_profile=args.overlay_profile,
            ))
            todo_list.mark(media, "hud-record", "done")
            todo_list.clear_prep(media, ("hud-render",))
        elif args.cmd == "lead":
            table = load_media(media)
            lead_clip = media_layout.rel_media_path(
                media_layout.resolve_media_path(media, args.clip, subdirs=(media_layout.RAW_DIR, media_layout.STILLS_DIR)),
                media,
            )
            save(media, set_lead(table, {
                "clip": lead_clip, "src_start_s": args.start, "src_end_s": args.end, "hud": args.hud,
            }))
            todo_list.clear_prep(media)
        elif args.cmd == "locate-lead":
            table = load_media(media)
            matches = locate_program_span(table, args.start, args.end)
            hud_override = True if args.hud else (False if args.no_hud else None)
            if args.json:
                payload = [
                    {**m, "command": format_lead_command(args.media_dir, m, hud=hud_override)}
                    for m in matches
                ]
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0
            if len(matches) == 1:
                m = matches[0]
                print(
                    f"match: {m['seg_id']} ({m['clip']}) "
                    f"program {m['program_start_s']:.3f}..{m['program_end_s']:.3f}s -> "
                    f"src {m['src_start_s']:.3f}..{m['src_end_s']:.3f}s ({m['duration_s']:.3f}s)"
                )
                print(format_lead_command(args.media_dir, m, hud=hud_override))
            else:
                print(f"span crosses {len(matches)} segments (review before setting lead):")
                for m in matches:
                    print(
                        f"  - {m['seg_id']} [{m['type']}] {m['clip']} "
                        f"program {m['program_start_s']:.3f}..{m['program_end_s']:.3f}s -> "
                        f"src {m['src_start_s']:.3f}..{m['src_end_s']:.3f}s ({m['duration_s']:.3f}s)"
                    )
                primary = max(matches, key=lambda item: item["duration_s"])
                print("suggested (longest segment):")
                print(format_lead_command(args.media_dir, primary, hud=hud_override))
            return 0
        elif args.cmd == "insert":
            table = load_media(media)
            ins_clip = media_layout.rel_media_path(
                media_layout.resolve_media_path(media, args.clip, subdirs=(media_layout.RAW_DIR, media_layout.STILLS_DIR)),
                media,
            )
            save(media, add_insert(table, {
                "id": args.id, "clip": ins_clip, "src_start_s": args.start,
                "src_end_s": args.end, "after_id": args.after_id,
                "transition": args.transition,
            }))
            todo_list.clear_prep(media)
        elif args.cmd == "transition":
            if args.clear and (args.type is not None or args.duration is not None):
                raise SystemExit("transition --clear does not take --type or --duration")
            if not args.clear and args.type is None:
                raise SystemExit("transition needs --type cut|wind or --clear")
            if args.duration is not None and args.type != "wind":
                raise SystemExit("--duration only applies to --type wind")
            table = load_media(media)
            save(media, set_transition_override(
                table,
                args.before,
                None if args.clear else args.type,
                duration_s=None if args.clear else args.duration,
            ))
        elif args.cmd == "overlay":
            table = load_media(media)
            ov_asset = media_layout.rel_media_path(
                media_layout.resolve_media_path(media, args.asset, subdirs=(media_layout.DATA_DIR, media_layout.STILLS_DIR)),
                media,
            )
            save(media, add_overlay(table, {
                "asset": ov_asset, "program_start_s": args.start, "program_end_s": args.end,
                "x": args.x, "y": args.y, "width": args.width, "opacity": args.opacity,
                "fade_in": args.fade_in, "fade_out": args.fade_out,
                "hold_last": True if args.hold_last else None,
                "role": args.role,
            }, expect_duration_s=args.expect_duration))
        elif args.cmd == "freeze":
            table = load_media(media)
            save(media, freeze(table))
            if todo_list.load(media).get("layout") != "done":
                todo_list.mark(media, "layout", "done")
        elif args.cmd == "validate":
            table = load_media(media)
            problems = validate(table, require_frozen=False)
            if problems:
                raise SystemExit("program timeline: " + "; ".join(problems))
            print(f"ok frozen={table.get('frozen')} duration={program_duration(table):.3f}s")
            return 0
        else:
            table = load_media(media)
            print(json.dumps(table, ensure_ascii=False, indent=2))
            return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        raise SystemExit(str(exc)) from None
    print(program_path(media))
    return 0


def adopt_clips_on_disk(table: dict, media_dir: Path) -> dict:
    """把目录里的 open / run / close 整段收进 keeps。给试跑用，不重跑句间检测。"""
    import subprocess

    clips = []
    for pattern in ("*-open.mp4", "*-open-*.mp4", "*-run-*.mp4", "*-close.mp4"):
        for path in media_layout.glob_media(media_dir, pattern, subdirs=(media_layout.RAW_DIR,)):
            if any(part in path.stem for part in ("hud", "raw", "stats", "preview", "final")):
                continue
            raw = subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
                text=True,
            ).strip()
            clips.append({"clip": media_layout.rel_media_path(path, media_dir), "duration_s": float(raw)})
    if not clips:
        raise ValueError(f"no open/run/close clips to adopt in {media_dir}")
    return adopt_full_clips(table, clips)


if __name__ == "__main__":
    raise SystemExit(main())
