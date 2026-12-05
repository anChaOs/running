#!/usr/bin/env python3
"""句间粗剪：明显长于均值的停顿，收到 GAP_SAFETY 与均值的中点。

ingest 阶段剪 open/close（不剪原片 run-*，HUD 时间轴才不会漂）。
HUD preview 出完后再剪 hud-renders/*-hud-preview.mp4。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import media_layout  # noqa: E402
import program_edl as edl  # noqa: E402
import todo_list  # noqa: E402


# 检测做在人声频段上，全频能量会把风和车当成「还在说话」
NOISE_DB = -40.0
SPEECH_HIGHPASS = 280
SPEECH_LOWPASS = 3500
MIN_SILENCE = 0.22
# 短音节也要留下，否则会被并进「超长停顿」从左边剪掉
MIN_SPEECH = 0.08
OUTLIER_RATIO = 1.2
# 离群门槛：max(均值×RATIO, 均值+EXTRA)；EXTRA 默认 0.4（原 1.2 偏保守）
OUTLIER_EXTRA = 0.4
HEAD_TAIL = 0.45
# 离群停顿压短后留下的长度：0.45 与本期均值的中点（mean=0 时退回 GAP_SAFETY）
GAP_SAFETY = 0.45
# 片尾常更轻、更碎，最后几秒整段保留
END_PROTECT = 3.0
# Silero VAD：人声 vs 风/车。时间戳是百分之一秒。
DEFAULT_VAD_MODEL = Path.home() / "Movies/running-content/.models/ggml-silero-v5.1.2.bin"
VAD_MERGE_GAP = 0.25
VAD_SEGMENT_RE = re.compile(
    r"Speech segment \d+: start = ([0-9.]+), end = ([0-9.]+)"
)
SILENCE_RE = re.compile(
    r"silence_(?:start|end):\s*([0-9.]+)(?:\s*\|\s*silence_duration:\s*([0-9.]+))?"
)


def probe_duration(path: Path) -> float:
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


def probe_video_bitrate(path: Path) -> int:
    raw = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=bit_rate",
            "-of",
            "default=nw=1:nk=1",
            str(path),
        ],
        text=True,
    ).strip()
    try:
        return int(raw)
    except ValueError:
        return 12_000_000


def detect_silences(path: Path) -> list[tuple[float, float]]:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-i",
        str(path),
        "-af",
        f"silencedetect=noise={NOISE_DB}dB:d={MIN_SILENCE}",
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    text = proc.stderr
    starts: list[float] = []
    silences: list[tuple[float, float]] = []
    for line in text.splitlines():
        if "silence_start:" in line:
            match = SILENCE_RE.search(line)
            if match:
                starts.append(float(match.group(1)))
        elif "silence_end:" in line:
            match = SILENCE_RE.search(line)
            if match and starts:
                start = starts.pop(0)
                end = float(match.group(1))
                if end > start:
                    silences.append((start, end))
    duration = probe_duration(path)
    if starts:
        silences.append((starts[0], duration))
    return silences


def invert_to_speech(
    silences: list[tuple[float, float]], duration: float
) -> list[tuple[float, float]]:
    speech: list[tuple[float, float]] = []
    cursor = 0.0
    for start, end in silences:
        if start > cursor + 0.01:
            speech.append((cursor, start))
        cursor = max(cursor, end)
    if duration > cursor + 0.01:
        speech.append((cursor, duration))
    return speech


def drop_micro_speech(
    speech: list[tuple[float, float]], min_len: float
) -> list[tuple[float, float]]:
    return [(a, b) for a, b in speech if b - a >= min_len]


def mid_gaps(
    speech: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    gaps: list[tuple[float, float]] = []
    for i in range(len(speech) - 1):
        a = speech[i][1]
        b = speech[i + 1][0]
        if b > a + 0.01:
            gaps.append((a, b))
    return gaps


def parse_protect(specs: list[str]) -> list[tuple[float, float]]:
    """Parse --protect values: repeatable and/or comma-separated START-END seconds."""
    ranges: list[tuple[float, float]] = []
    for spec in specs:
        for part in spec.split(","):
            part = part.strip()
            if not part:
                continue
            if "-" not in part:
                raise SystemExit(
                    f"bad --protect {part!r}: want START-END seconds, e.g. 12.0-18.5"
                )
            left, right = part.split("-", 1)
            try:
                start = float(left.strip())
                end = float(right.strip())
            except ValueError as exc:
                raise SystemExit(
                    f"bad --protect {part!r}: want START-END seconds, e.g. 12.0-18.5"
                ) from exc
            if end <= start:
                raise SystemExit(f"bad --protect {part!r}: end must be > start")
            if start < 0:
                raise SystemExit(f"bad --protect {part!r}: start must be >= 0")
            ranges.append((start, end))
    ranges.sort()
    return ranges


def gap_intersects_protect(
    gap: tuple[float, float], protect: list[tuple[float, float]]
) -> bool:
    """True if mid-gap overlaps any protect range (half-open intersection)."""
    if not protect:
        return False
    a, b = gap
    for p0, p1 in protect:
        if a < p1 and b > p0:
            return True
    return False


def is_outlier(length: float, mean: float) -> bool:
    if mean <= 0:
        return length >= 1.2
    return length >= max(mean * OUTLIER_RATIO, mean + OUTLIER_EXTRA) and length >= 1.2


def extract_wav(src: Path, af: str | None = None) -> Path:
    fd, name = tempfile.mkstemp(suffix=".wav", prefix="trimwav-")
    os.close(fd)
    tmp = Path(name)
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
    ]
    if af:
        cmd.extend(["-af", af])
    cmd.append(str(tmp))
    subprocess.run(cmd, check=True)
    return tmp


def extract_speech_band_wav(src: Path) -> Path:
    """抽 16k 单声道，只留人声频段。能量门限的兜底方案。"""
    return extract_wav(src, af=f"highpass=f={SPEECH_HIGHPASS},lowpass=f={SPEECH_LOWPASS}")


def detect_speech_vad(wav: Path, model: Path) -> list[tuple[float, float]]:
    """whisper.cpp Silero VAD。打印的 start/end 是百分之一秒，要除以 100。"""
    proc = subprocess.run(
        [
            "whisper-vad-speech-segments",
            "--vad-model",
            str(model),
            "--file",
            str(wav),
            "--no-prints",
            "--threads",
            "8",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    speech: list[tuple[float, float]] = []
    for line in proc.stdout.splitlines():
        match = VAD_SEGMENT_RE.search(line)
        if not match:
            continue
        start = float(match.group(1)) / 100.0
        end = float(match.group(2)) / 100.0
        if end > start:
            speech.append((start, end))
    return speech


def merge_speech(
    speech: list[tuple[float, float]], max_gap: float
) -> list[tuple[float, float]]:
    if not speech:
        return []
    merged = [speech[0]]
    for start, end in speech[1:]:
        if start <= merged[-1][1] + max_gap:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def keep_windows(
    speech: list[tuple[float, float]],
    duration: float,
    keep_gap: float,
    cut_gaps: list[tuple[float, float]],
    keep_lead_silence: bool = False,
) -> list[tuple[float, float]]:
    if not speech:
        return [(0.0, duration)]
    cuts = {(round(a, 2), round(b, 2)) for a, b in cut_gaps}
    windows: list[tuple[float, float]] = []
    first = speech[0][0]
    if keep_lead_silence:
        # 开口前静默/呼吸/跑镜全部保留（强度课表现艰难）
        start0 = 0.0
    else:
        lead = min(HEAD_TAIL, first)
        start0 = max(0.0, first - lead)
    windows.append((start0, speech[0][1]))
    for i in range(len(speech) - 1):
        gap_a, gap_b = speech[i][1], speech[i + 1][0]
        gap_len = gap_b - gap_a
        if (round(gap_a, 2), round(gap_b, 2)) in cuts:
            left = min(keep_gap, gap_len)
            right = min(HEAD_TAIL, gap_len)
            if left + right >= gap_len - 0.05:
                windows.append((gap_a, gap_b))
            else:
                windows.append((gap_a, gap_a + left))
                windows.append((gap_b - right, gap_b))
        elif gap_len > 0.01:
            windows.append((gap_a, gap_b))
        windows.append(speech[i + 1])
    last_end = speech[-1][1]
    tail = min(HEAD_TAIL, max(0.0, duration - last_end))
    if tail > 0 and (not windows or windows[-1][1] < last_end + tail):
        windows[-1] = (windows[-1][0], min(duration, last_end + tail))
    protect_from = max(0.0, duration - END_PROTECT)
    if protect_from < duration:
        # 最后一句已在片尾附近时接到片尾，避免句尾落在语音结束和片尾保护段之间的空洞里
        if windows and windows[-1][1] >= protect_from - 2.0:
            windows[-1] = (windows[-1][0], duration)
        else:
            windows.append((protect_from, duration))
    merged: list[tuple[float, float]] = []
    for a, b in windows:
        if b - a < 0.04:
            continue
        if merged and a <= merged[-1][1] + 0.01:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def encode_keep(src: Path, dest: Path, windows: list[tuple[float, float]]) -> None:
    """每段音画用同一起止 trim，再 concat，避免 select/aselect 各切各的导致漂移。"""
    if not windows:
        raise ValueError("no windows to keep")
    bitrate = probe_video_bitrate(src)
    chains: list[str] = []
    pair: list[str] = []
    for i, (start, end) in enumerate(windows):
        chains.append(
            f"[0:v]trim=start={start:.3f}:end={end:.3f},setpts=PTS-STARTPTS[v{i}]"
        )
        chains.append(
            f"[0:a]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS[a{i}]"
        )
        pair.append(f"[v{i}][a{i}]")
    n = len(windows)
    graph = (
        ";".join(chains)
        + ";"
        + "".join(pair)
        + f"concat=n={n}:v=1:a=1[vraw][araw];"
        "[vraw]fps=30,format=yuv420p[v];"
        "[araw]aresample=async=1:first_pts=0[a]"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-i",
        str(src),
        "-filter_complex",
        graph,
        "-map",
        "[v]",
        "-map",
        "[a]",
        "-c:v",
        "hevc_videotoolbox",
        "-b:v",
        str(bitrate),
        "-tag:v",
        "hvc1",
        "-pix_fmt",
        "yuv420p",
        "-r",
        "30",
        "-fps_mode",
        "cfr",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        str(dest),
    ]
    subprocess.run(cmd, check=True)


def plan_clip(
    path: Path,
    speech_detect: str = "vad",
    vad_model: Path | None = None,
    keep_lead_silence: bool = False,
    protect: list[tuple[float, float]] | None = None,
) -> dict:
    protect = list(protect or [])
    duration = probe_duration(path)
    if speech_detect == "vad":
        model = vad_model or DEFAULT_VAD_MODEL
        if not model.is_file():
            raise SystemExit(f"VAD model not found: {model}")
        wav = extract_wav(path)
        try:
            speech = detect_speech_vad(wav, model)
        finally:
            wav.unlink(missing_ok=True)
        speech = merge_speech(speech, VAD_MERGE_GAP)
        speech = drop_micro_speech(speech, MIN_SPEECH)
    else:
        wav = extract_speech_band_wav(path)
        try:
            silences = detect_silences(wav)
        finally:
            wav.unlink(missing_ok=True)
        speech = drop_micro_speech(invert_to_speech(silences, duration), MIN_SPEECH)
    gaps = mid_gaps(speech)
    # Gaps overlapping --protect are kept in full and excluded from mean/outlier.
    scored = [g for g in gaps if not gap_intersects_protect(g, protect)]
    protected_gaps = [g for g in gaps if gap_intersects_protect(g, protect)]
    lengths = [b - a for a, b in scored]
    mean = statistics.mean(lengths) if lengths else 0.0
    keep_gap = (GAP_SAFETY + mean) / 2 if mean else GAP_SAFETY
    outliers = [(a, b) for a, b in scored if is_outlier(b - a, mean)]
    windows = keep_windows(
        speech, duration, keep_gap, outliers, keep_lead_silence=keep_lead_silence
    )
    kept = sum(b - a for a, b in windows)
    return {
        "path": path,
        "duration": duration,
        "gap_count": len(gaps),
        "scored_gap_count": len(scored),
        "protected_gap_count": len(protected_gaps),
        "mean": mean,
        "keep_gap": keep_gap,
        "outliers": outliers,
        "windows": windows,
        "kept": kept,
        "saved": duration - kept,
        "speech_detect": speech_detect,
        "speech_count": len(speech),
        "keep_lead_silence": keep_lead_silence,
        "protect": protect,
        "speech": speech,
    }


def find_talk_clips(media_dir: Path, targets: set[str]) -> list[Path]:
    found: list[Path] = []
    if "open" in targets:
        seen_open: set[Path] = set()
        for pat in ("*-open.mp4", "*-open-*.mp4"):
            for p in sorted(media_layout.glob_media(media_dir, pat, subdirs=(media_layout.RAW_DIR,))):
                if (
                    p in seen_open
                    or "hud" in p.name.lower()
                    or "preview" in p.name.lower()
                    or "final" in p.name.lower()
                    or "trimtmp" in p.stem.lower()
                    or p.stem.endswith("-raw")
                ):
                    continue
                seen_open.add(p)
                found.append(p)
    if "close" in targets:
        matches = sorted(
            p
            for p in media_layout.glob_media(media_dir, "*-close.mp4", subdirs=(media_layout.RAW_DIR,))
            if "hud" not in p.name.lower() and "raw" not in p.stem and "trimtmp" not in p.stem.lower()
        )
        if matches:
            found.append(matches[0])
    if "run" in targets:
        found.extend(
            sorted(
                p
                for p in media_layout.glob_media(media_dir, "*-run-*.mp4", subdirs=(media_layout.RAW_DIR,))
                if "hud" not in p.name.lower()
                and "preview" not in p.name.lower()
                and "final" not in p.name.lower()
                and "trimtmp" not in p.stem.lower()
                and not p.stem.endswith("-raw")
            )
        )
    if "preview" in targets:
        hud_dir = media_dir / "hud-renders"
        if hud_dir.is_dir():
            found.extend(
                sorted(
                    p
                    for p in hud_dir.glob("*-hud-preview.mp4")
                    if not p.stem.endswith("-raw") and "trimtmp" not in p.stem
                )
            )
    return found


def raw_path(clip: Path) -> Path:
    return clip.with_name(clip.stem + "-raw" + clip.suffix)


CUTS_TXT = "pause-cuts.txt"
CUTS_JSON = "pause-cuts.json"


def cuts_txt_path(media_dir: Path) -> Path:
    return media_dir / "logs" / CUTS_TXT


def cuts_json_path(media_dir: Path) -> Path:
    return media_dir / "logs" / CUTS_JSON


def gap_key(clip: str, start: float, end: float) -> tuple[str, float, float]:
    return (clip, round(float(start), 2), round(float(end), 2))


def render_cut_list(rows: list[tuple[str, float, float, str]]) -> str:
    """人可以改的句间刀清单。只把 cut 改成 keep，不在这里新造刀。"""
    lines = [
        "# 句间刀。第一版由脚本写出。要留下某段停顿，把行末的 cut 改成 keep。",
        "# 冻结时间表之前改，再跑：",
        "#   .venv/bin/python tools/ingest/trim_talk_pauses.py --media-dir <媒体目录> --apply-cuts",
        "# 不改就当没这张表，继续往下走。这不是清单上的等待点。",
        "# 再跑 --record 会保留同一原片、同一时间、已经写成 keep 的行。对不上的回到 cut。",
        "# 删行仍按 cut。只认 cut 和 keep。",
        "# clip	start	end	seconds	decision",
    ]
    if not rows:
        lines.append("# 没有明显长于均值的句间停顿。")
    for clip, start, end, decision in rows:
        lines.append(f"{clip}\t{start:.2f}\t{end:.2f}\t{end - start:.2f}\t{decision}")
    return "\n".join(lines) + "\n"


def parse_cut_list(text: str) -> dict[tuple[str, float, float], str]:
    out: dict[tuple[str, float, float], str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t") if "\t" in line else line.split()
        if len(parts) < 5:
            raise SystemExit(f"句间刀清单有一行对不上：{raw}")
        clip, start_s, end_s, _seconds, decision = parts[:5]
        decision = decision.strip().lower()
        if decision not in {"cut", "keep"}:
            raise SystemExit(f"句间刀只能标 cut 或 keep：{raw}")
        out[gap_key(clip, float(start_s), float(end_s))] = decision
    return out


def windows_from_saved(clip: dict, decisions: dict[tuple[str, float, float], str]) -> list[tuple[float, float]]:
    """按清单把离群停顿留全或压短。不重新检测人声。"""
    speech = [(float(a), float(b)) for a, b in clip["speech"]]
    outliers: list[tuple[float, float]] = []
    for start, end in clip["outliers"]:
        if decisions.get(gap_key(clip["clip"], start, end), "cut") != "keep":
            outliers.append((float(start), float(end)))
    return keep_windows(
        speech,
        float(clip["duration"]),
        float(clip["keep_gap"]),
        outliers,
        keep_lead_silence=bool(clip["keep_lead_silence"]),
    )


def prior_keep_keys(media_dir: Path) -> set[tuple[str, float, float]]:
    """再跑 --record 时，保留清单里已经写成 keep、且原片时间没变的刀。"""
    path = cuts_txt_path(media_dir)
    if not path.is_file():
        return set()
    try:
        decisions = parse_cut_list(path.read_text(encoding="utf-8"))
    except SystemExit:
        return set()
    return {key for key, decision in decisions.items() if decision == "keep"}


def save_cut_list(media_dir: Path, plans: list[dict]) -> Path:
    logs = media_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    prior = prior_keep_keys(media_dir)
    payload_clips = []
    rows: list[tuple[str, float, float, str]] = []
    for plan in plans:
        clip: Path = plan["path"]
        rel = media_layout.rel_media_path(clip, media_dir)
        payload_clips.append(
            {
                "clip": rel,
                "duration": plan["duration"],
                "speech": [[round(a, 3), round(b, 3)] for a, b in plan["speech"]],
                "keep_lead_silence": bool(plan["keep_lead_silence"]),
                "mean": plan["mean"],
                "keep_gap": plan["keep_gap"],
                "outliers": [[round(a, 3), round(b, 3)] for a, b in plan["outliers"]],
            }
        )
        for start, end in plan["outliers"]:
            decision = "keep" if gap_key(rel, float(start), float(end)) in prior else "cut"
            rows.append((rel, float(start), float(end), decision))
    cuts_json_path(media_dir).write_text(
        json.dumps({"version": 1, "clips": payload_clips}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    path = cuts_txt_path(media_dir)
    path.write_text(render_cut_list(rows), encoding="utf-8")
    print(f"句间刀清单：{len(rows)} 处可改（{path.name}）。冻结前把 cut 改成 keep 再 --apply-cuts；不改就继续。")
    return path


def apply_saved_cuts(media_dir: Path) -> int:
    txt = cuts_txt_path(media_dir)
    js = cuts_json_path(media_dir)
    if not txt.is_file() or not js.is_file():
        raise SystemExit("没有 logs/pause-cuts.txt 或 pause-cuts.json。先跑 --record。")
    decisions = parse_cut_list(txt.read_text(encoding="utf-8"))
    payload = json.loads(js.read_text(encoding="utf-8"))
    known = {
        gap_key(clip["clip"], start, end)
        for clip in payload["clips"]
        for start, end in clip["outliers"]
    }
    unknown = [key for key in decisions if key not in known]
    if unknown:
        shown = ", ".join(f"{clip} {start:.2f}-{end:.2f}" for clip, start, end in unknown)
        raise SystemExit(f"这些行对不上清单里的刀：{shown}")
    table = edl.load_or_init(media_dir, media_dir.name)
    if table.get("frozen"):
        raise SystemExit("时间表已冻结。句间刀要在冻结前改完。冻结后再跑这条命令会停。")
    plans = []
    rows: list[tuple[str, float, float, str]] = []
    for clip in payload["clips"]:
        source = media_dir / clip["clip"]
        plans.append({"source": source, "path": source, "windows": windows_from_saved(clip, decisions)})
        for start, end in clip["outliers"]:
            decision = decisions.get(gap_key(clip["clip"], start, end), "cut")
            rows.append((clip["clip"], float(start), float(end), decision))
    record_keeps(media_dir, plans)
    txt.write_text(render_cut_list(rows), encoding="utf-8")
    kept = sum(1 for decision in decisions.values() if decision == "keep")
    print(f"applied pause cuts, keep={kept}")
    refresh_preview_audio(media_dir)
    return 0


def _keep_signature(table: dict) -> tuple:
    return tuple(
        (
            str(row.get("clip")),
            round(float(row["src_start_s"]), 3),
            round(float(row["src_end_s"]), 3),
        )
        for row in table.get("keeps") or []
    )


def subtitle_draft_exists(media_dir: Path) -> bool:
    """字幕初稿还没出现时，改句间刀不能把时间表标成字幕过期。

    初稿指 todo 里 subs 已经离开 pending，或本期 episodes 目录里已有字幕正文。
    """
    todo_file = Path(media_dir) / "logs" / "todo.md"
    if todo_file.is_file():
        state = str(todo_list.load(media_dir).get("subs") or "pending")
        if state != "pending":
            return True
    episode = Path(media_dir).name
    subs = Path(__file__).resolve().parents[2] / "episodes" / episode / "subtitles.txt"
    if not subs.is_file():
        return False
    for line in subs.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return True
    return False


def _sync_subs_todo(media_dir: Path, *, stale: bool) -> None:
    """清单上的 subs 和 program.json 的 subs_stale 保持一致。"""
    current = str(todo_list.load(media_dir).get("subs") or "pending")
    if stale:
        if current == "stale":
            return
        try:
            todo_list.mark(media_dir, "subs", "stale")
        except ValueError as exc:
            print(f"todo subs not marked stale: {exc}")
        return
    if current != "stale":
        return
    restore = "pending" if not subtitle_draft_exists(media_dir) else "waiting-review"
    try:
        todo_list.mark(media_dir, "subs", restore)
    except ValueError as exc:
        print(f"todo subs left stale: {exc}")


def refresh_preview_audio(media_dir: Path) -> None:
    """审片清单已经写过时，按新的 program.json 重写清单并重抽 wav。还没有清单就不动。"""
    try:
        table = edl.load_media(media_dir)
    except (FileNotFoundError, ValueError):
        return
    episode = str(table.get("episode") or media_dir.name)
    if not any(
        path.suffix.lower() == ".edl"
        for path in media_layout.existing_preview_files(media_dir, episode)
    ):
        return
    assemble = Path(__file__).resolve().parents[1] / "assemble"
    subs = Path(__file__).resolve().parents[1] / "subs"
    for entry in (str(assemble), str(subs)):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    import preview_episode
    import subs_core

    # 不走 preview 命令的完整检查：贴图签名对不上新刀时，那条命令会在
    # program.json 已经写完之后退出，清单和 wav 还停在旧刀上。
    args = argparse.Namespace(out=None, dry_run=False, subtitles=None, play=False)
    rc = preview_episode._preview_from_program(args, media_dir, check_overlays=False)
    if rc not in (0, None):
        raise SystemExit(f"句间刀已写入，但审片清单没有重写（exit {rc}）")
    for path in media_layout.existing_preview_files(media_dir, episode):
        if path.suffix.lower() == ".edl":
            subs_core.ensure_wav(path)
    current = edl.layout_signature(table)
    stale = [
        str(ov.get("asset"))
        for ov in table.get("overlays") or []
        if not edl.signatures_match(ov.get("authored_signature"), current)
    ]
    if stale:
        print("贴图已对不上新刀点，导出前要重贴：" + ", ".join(stale))


def commit_recorded_plans(media_dir: Path, plans: list[dict]) -> int:
    """--record：先保住已有的 keep，再按清单把保留区间写进时间表。不编码。"""
    table = edl.load_or_init(media_dir, media_dir.name)
    if table.get("frozen"):
        raise SystemExit("时间表已冻结。句间刀要在冻结前改完。冻结后再跑这条命令会停。")
    save_cut_list(media_dir, plans)
    return apply_saved_cuts(media_dir)


def record_keeps(media_dir: Path, plans: list[dict]) -> None:
    """把句间刀写进时间表。不编码。"""
    table = edl.load_or_init(media_dir, media_dir.name)
    rows = []
    for plan in plans:
        clip: Path = plan["source"]
        clip_rel = media_layout.rel_media_path(clip, media_dir)
        for start, end in plan["windows"]:
            rows.append({"clip": clip_rel, "src_start_s": float(start), "src_end_s": float(end)})
    if not rows:
        print("no keep windows to record")
        return
    was_stale = bool(table.get("subs_stale"))
    before = _keep_signature(table)
    table = edl.upsert_keeps(table, rows)
    changed = _keep_signature(table) != before
    draft = subtitle_draft_exists(media_dir)
    # upsert 只要已有成片就会把 subs_stale 打上。
    # 没有初稿：清掉，冻结和并行准备不被挡住。
    # 有初稿：只清掉这次写入刚刚打上、而且刀没变的标记。
    # 进来之前已经过期的，空跑也必须留着，否则 freeze 会放行旧字幕。
    if not draft:
        table["subs_stale"] = False
    elif table.get("subs_stale") and not changed and not was_stale:
        table["subs_stale"] = False
    path = edl.save(media_dir, table)
    print(f"recorded {len(rows)} keep range(s) -> {path}")
    _sync_subs_todo(media_dir, stale=bool(table.get("subs_stale")))
    todo_list.clear_prep(media_dir)
    try:
        todo_list.mark(media_dir, "edl", "done")
    except ValueError as exc:
        raise SystemExit(f"keeps recorded but todo was not updated: {exc}") from None


def apply_clip(plan: dict, dry_run: bool) -> None:
    clip: Path = plan["path"]
    outliers: list[tuple[float, float]] = plan["outliers"]
    raw = raw_path(clip)
    if not outliers:
        print(
            f"{clip.name}: 检测 {plan.get('speech_detect', '?')}，"
            f"没有明显长于均值的句间停顿，不剪"
        )
        if dry_run:
            return
        if raw.exists():
            shutil.copy2(raw, clip)
            print(f"  已从 {raw.name} 恢复")
        return
    protect = plan.get("protect") or []
    protect_note = ""
    if protect:
        ranges = ",".join(f"{a:.2f}-{b:.2f}" for a, b in protect)
        protect_note = (
            f"，protect {ranges}"
            f"（护住句间 {plan.get('protected_gap_count', 0)} 个）"
        )
    print(
        f"{clip.name}: 检测 {plan.get('speech_detect', '?')}，"
        f"时长 {plan['duration']:.2f}s，"
        f"句间 {plan['gap_count']} 个，均值 {plan['mean']:.2f}s，"
        f"超长 {len(outliers)} 个，约省 {plan['saved']:.2f}s"
        f"{protect_note}"
    )
    for a, b in outliers:
        print(f"  剪 {a:.2f}-{b:.2f}s ({b - a:.2f}s -> {plan['keep_gap']:.2f}s)")
    if dry_run:
        return
    if not raw.exists():
        shutil.move(str(clip), str(raw))
    src = raw if raw.exists() else clip
    tmp = clip.with_name(clip.stem + "-trimtmp" + clip.suffix)
    encode_keep(src, tmp, plan["windows"])
    tmp.replace(clip)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Shorten outlier pauses in open/close or HUD preview clips."
    )
    parser.add_argument("--media-dir", required=True)
    parser.add_argument(
        "--targets",
        default="open,close",
        help="Comma list: open,close,preview. preview = hud-renders/*-hud-preview.mp4",
    )
    parser.add_argument("--apply", action="store_true", help="Encode the trimmed file. Prefer --record")
    parser.add_argument(
        "--record",
        action="store_true",
        help="Write keep ranges into logs/program.json and do not encode",
    )
    parser.add_argument(
        "--apply-cuts",
        action="store_true",
        help="Re-record keeps from logs/pause-cuts.txt. Does not re-detect speech or encode",
    )
    parser.add_argument(
        "--speech-detect",
        choices=("vad", "band"),
        default="vad",
        help="vad=Silero 人声检测（默认）；band=人声频段能量门限",
    )
    parser.add_argument(
        "--vad-model",
        default=str(DEFAULT_VAD_MODEL),
        help="whisper.cpp ggml Silero VAD model",
    )
    parser.add_argument(
        "--keep-lead-silence",
        action="store_true",
        help="Keep silence/breathing before first speech (start0=0). "
        "Default ON for all targets (open/close/preview). Use --no-keep-lead-silence to crop lead.",
    )
    parser.add_argument(
        "--no-keep-lead-silence",
        action="store_true",
        help="Force trimming lead silence even for preview targets.",
    )
    parser.add_argument(
        "--protect",
        action="append",
        default=[],
        metavar="START-END",
        help=(
            "Protect mid-gaps that intersect START-END (seconds). "
            "Repeatable, or comma-separated (e.g. 12.0-18.5 or 12-18,40-55). "
            "Intersecting gaps are excluded from mean/outlier scoring and never shortened; "
            "they stay fully in the keep windows."
        ),
    )
    args = parser.parse_args()
    media_dir = Path(args.media_dir).expanduser().resolve()
    if args.apply_cuts:
        if args.record or args.apply:
            raise SystemExit("--apply-cuts 不重新检测、也不编码")
        return apply_saved_cuts(media_dir)
    targets = {part.strip() for part in args.targets.split(",") if part.strip()}
    clips = find_talk_clips(media_dir, targets)
    if not clips:
        print(f"No clips for targets {sorted(targets)} in {media_dir}")
        return 0
    # 默认保留开口前静默/短句（open/close/preview  alike）。
    # 事故 2026-11-04-rain-feel：VAD 漏检 close 片头「完了」+ open/close 旧默认
    # keep_lead=False → start0=2.27s 把第一句裁掉。需要掐片头再用 --no-keep-lead-silence。
    if args.no_keep_lead_silence:
        keep_lead = False
    elif args.keep_lead_silence:
        keep_lead = True
    else:
        keep_lead = True
    if args.record and args.apply:
        raise SystemExit("--record and --apply are mutually exclusive; recording does not encode")
    dry_run = not args.apply and not args.record
    print(
        f"Mode: {'RECORD' if args.record else 'APPLY' if args.apply else 'DRY-RUN'}  "
        f"detect={args.speech_detect}  "
        f"keep_lead_silence={keep_lead}"
    )
    vad_model = Path(args.vad_model).expanduser()
    protect = parse_protect(args.protect)
    if protect:
        print(
            "protect: "
            + ", ".join(f"{a:.3f}-{b:.3f}" for a, b in protect)
            + " (intersecting mid-gaps skipped for mean/outlier, kept in full)"
        )
    plans = []
    for clip in clips:
        source = raw_path(clip) if raw_path(clip).exists() else clip
        plan = plan_clip(
            source,
            speech_detect=args.speech_detect,
            vad_model=vad_model,
            keep_lead_silence=keep_lead,
            protect=protect,
        )
        plan["path"] = clip
        plan["source"] = source
        plans.append(plan)
    if args.record:
        for plan in plans:
            source = Path(plan["source"])
            named = Path(plan["path"])
            if source != named:
                raise SystemExit(
                    f"{named.name} has {source.name} beside it. "
                    "--record keeps the named file's clock; a -raw next to it would point HUD at the wrong clip. "
                    "Move the raw aside, or record from the file source sync already names."
                )
            apply_clip(plan, dry_run=True)
        return commit_recorded_plans(media_dir, plans)
    for plan in plans:
        apply_clip(plan, dry_run=dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
