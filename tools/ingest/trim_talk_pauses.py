#!/usr/bin/env python3
"""句间粗剪：明显长于均值的停顿，收到 GAP_SAFETY 与均值的中点。

ingest 阶段剪 open/close（不剪原片 run-*，HUD 时间轴才不会漂）。
HUD preview 出完后再剪 hud-renders/*-hud-preview.mp4。
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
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

TOOLS_DIR = Path(__file__).resolve().parents[1]
DEFAULT_FONT = TOOLS_DIR / "hud/fonts/SourceHanSansSC-Heavy.otf"
DEFAULT_LONG_CUT_MIN_S = 2.5
SHEET_TILE_W = 640
SHEET_TILE_H = 360
SHEET_BANNER_H = 52
SHEET_PAD = 14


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


def parse_protect_scoped(specs: list[str]) -> tuple[list[tuple[float, float]], list[tuple[str, float, float]]]:
    """Parse --protect values: global START-END or clip-scoped CLIP:START-END seconds."""
    global_ranges: list[tuple[float, float]] = []
    scoped_ranges: list[tuple[str, float, float]] = []
    for spec in specs:
        for part in spec.split(","):
            part = part.strip()
            if not part:
                continue
            scope: str | None = None
            range_part = part
            if ":" in part:
                maybe_scope, rest = part.rsplit(":", 1)
                if "-" in rest:
                    scope = maybe_scope.strip()
                    range_part = rest.strip()
            if "-" not in range_part:
                raise SystemExit(
                    f"bad --protect {part!r}: want START-END or CLIP:START-END seconds, e.g. 12.0-18.5"
                )
            left, right = range_part.split("-", 1)
            try:
                start = float(left.strip())
                end = float(right.strip())
            except ValueError as exc:
                raise SystemExit(
                    f"bad --protect {part!r}: want START-END or CLIP:START-END seconds, e.g. 12.0-18.5"
                ) from exc
            if end <= start:
                raise SystemExit(f"bad --protect {part!r}: end must be > start")
            if start < 0:
                raise SystemExit(f"bad --protect {part!r}: start must be >= 0")
            if scope:
                scoped_ranges.append((scope, start, end))
            else:
                global_ranges.append((start, end))
    global_ranges.sort()
    scoped_ranges.sort()
    return global_ranges, scoped_ranges


def parse_protect(specs: list[str]) -> list[tuple[float, float]]:
    """Parse --protect values: repeatable and/or comma-separated START-END seconds."""
    global_ranges, _scoped = parse_protect_scoped(specs)
    return global_ranges


def protect_for_clip(
    clip: Path,
    global_ranges: list[tuple[float, float]],
    scoped_ranges: list[tuple[str, float, float]],
) -> list[tuple[float, float]]:
    """Return effective protect ranges for a single clip (global + matching clip-scoped)."""
    out = list(global_ranges)
    name_l = clip.name.lower()
    stem_l = clip.stem.lower()
    for scope, start, end in scoped_ranges:
        sc_l = scope.lower()
        if sc_l in (name_l, stem_l) or stem_l.endswith(f"-{sc_l}"):
            out.append((start, end))
    out.sort()
    return out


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
    table = edl.upsert_keeps(table, rows)
    path = edl.save(media_dir, table)
    print(f"recorded {len(rows)} keep range(s) -> {path}")
    if table.get("subs_stale"):
        try:
            todo_list.mark(media_dir, "subs", "stale")
        except ValueError as exc:
            print(f"todo subs not marked stale: {exc}")
    todo_list.clear_prep(media_dir)
    try:
        todo_list.mark(media_dir, "edl", "done")
    except ValueError as exc:
        raise SystemExit(f"keeps recorded but todo was not updated: {exc}") from None


@dataclass(frozen=True)
class LongCut:
    clip: str
    source: str
    gap_start_s: float
    gap_end_s: float
    cut_start_s: float
    cut_end_s: float
    mid_s: float
    gap_dur_s: float
    removed_s: float
    protect_arg: str


def _fmt_clock(t: float) -> str:
    t = max(0.0, float(t))
    m, s = divmod(t, 60.0)
    return f"{int(m):02d}:{s:05.2f}"


def collect_long_cuts(plans: list[dict], *, min_gap_s: float = DEFAULT_LONG_CUT_MIN_S) -> list[LongCut]:
    """从各 clip 剪辑计划中筛出达到门槛且实际裁去画面的长停顿，按片名与时间排序。"""
    cuts: list[LongCut] = []
    for plan in plans:
        clip_path = Path(plan["path"])
        src_path = Path(plan.get("source") or plan["path"])
        keep_gap = float(plan.get("keep_gap", GAP_SAFETY))
        for a, b in plan.get("outliers") or []:
            gap_dur = float(b) - float(a)
            if gap_dur < min_gap_s:
                continue
            left = min(keep_gap, gap_dur)
            right = min(HEAD_TAIL, gap_dur)
            if left + right >= gap_dur - 0.05:
                continue
            cut_a = float(a) + left
            cut_b = float(b) - right
            removed = cut_b - cut_a
            if removed <= 0.05:
                continue
            cuts.append(
                LongCut(
                    clip=clip_path.name,
                    source=str(src_path),
                    gap_start_s=round(float(a), 3),
                    gap_end_s=round(float(b), 3),
                    cut_start_s=round(cut_a, 3),
                    cut_end_s=round(cut_b, 3),
                    mid_s=round((cut_a + cut_b) / 2.0, 3),
                    gap_dur_s=round(gap_dur, 3),
                    removed_s=round(removed, 3),
                    protect_arg=f"{clip_path.stem}:{float(a):.1f}-{float(b):.1f}",
                )
            )
    return cuts


def extract_long_cut_frames(cuts: list[LongCut], out_dir: Path) -> list[tuple[LongCut, Path]]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("找不到 ffmpeg，无法抽长停顿帧")
    out_dir.mkdir(parents=True, exist_ok=True)
    items: list[tuple[LongCut, Path]] = []
    for idx, cut in enumerate(cuts, 1):
        stem = Path(cut.clip).stem
        dst = out_dir / f"longcut-{idx:02d}-{stem}-{int(cut.mid_s):04d}s.jpg"
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{cut.mid_s:.3f}",
                "-i",
                cut.source,
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(dst),
            ],
            check=True,
        )
        if not dst.is_file():
            raise RuntimeError(f"ffmpeg did not output frame for {cut.clip} at {cut.mid_s:.3f}s")
        items.append((cut, dst))
    return items


def build_long_cuts_sheet(
    items: list[tuple[LongCut, Path]],
    out_path: Path,
    *,
    cols: int = 2,
    tile_w: int = SHEET_TILE_W,
    tile_h: int = SHEET_TILE_H,
) -> Path:
    if not items:
        raise ValueError("no long cuts to build contact sheet")
    from PIL import Image, ImageDraw, ImageFont

    def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        if DEFAULT_FONT.is_file():
            return ImageFont.truetype(str(DEFAULT_FONT), size)
        return ImageFont.load_default()

    n_cols = max(1, min(cols, len(items)))
    n_rows = (len(items) + n_cols - 1) // n_cols
    cell_h = SHEET_BANNER_H + tile_h
    sheet_w = SHEET_PAD + n_cols * (tile_w + SHEET_PAD)
    sheet_h = SHEET_PAD + n_rows * (cell_h + SHEET_PAD)
    sheet = Image.new("RGB", (sheet_w, sheet_h), (18, 20, 24))
    f_head = _font(16)
    f_sub = _font(13)

    for idx, (cut, img_path) in enumerate(items):
        r, c = divmod(idx, n_cols)
        x = SHEET_PAD + c * (tile_w + SHEET_PAD)
        y = SHEET_PAD + r * (cell_h + SHEET_PAD)
        tile = Image.new("RGB", (tile_w, cell_h), (34, 38, 46))
        td = ImageDraw.Draw(tile)
        head = f"#{idx + 1:02d} {cut.clip} [{_fmt_clock(cut.gap_start_s)}–{_fmt_clock(cut.gap_end_s)}]"
        sub = f"停顿 {cut.gap_dur_s:.2f}s（裁去 {cut.removed_s:.2f}s，中点 {_fmt_clock(cut.mid_s)}）· --protect {cut.protect_arg}"
        td.text((10, 6), head, font=f_head, fill=(246, 239, 228))
        td.text((10, 29), sub, font=f_sub, fill=(224, 198, 166))
        with Image.open(img_path) as raw_frame:
            frame = raw_frame.convert("RGB").resize((tile_w, tile_h), Image.Resampling.LANCZOS)
        tile.paste(frame, (0, SHEET_BANNER_H))
        sheet.paste(tile, (x, y))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.suffix.lower() in {".jpg", ".jpeg"}:
        sheet.save(out_path, quality=90, subsampling=0)
    else:
        sheet.save(out_path)
    return out_path


def _validate_inspect_out(sheet_path: Path) -> None:
    if sheet_path.exists() and sheet_path.is_dir():
        raise SystemExit(f"--inspect-out 不能是目录：{sheet_path}")
    if sheet_path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
        raise SystemExit(f"--inspect-out 需要图片后缀（.jpg/.png/.webp）：{sheet_path}")


def inspect_long_cuts(
    media_dir: Path,
    plans: list[dict],
    *,
    min_gap_s: float = DEFAULT_LONG_CUT_MIN_S,
    out_path: Path | None = None,
) -> Path | None:
    sheet_path = out_path.expanduser().resolve() if out_path else (media_dir / "qc" / "long-cuts-sheet.jpg")
    _validate_inspect_out(sheet_path)
    frames_dir = sheet_path.with_name(f"{sheet_path.stem}-frames")
    plan_json = sheet_path.with_name(f"{sheet_path.stem}-plan.json")

    cuts = collect_long_cuts(plans, min_gap_s=min_gap_s)
    if not cuts:
        # 清理上次遗留的旧图/旧帧，避免复跑 --protect 后误读旧审校结果
        sheet_path.unlink(missing_ok=True)
        plan_json.unlink(missing_ok=True)
        if frames_dir.is_dir():
            shutil.rmtree(frames_dir, ignore_errors=True)
        print(f"long-cuts: 没有 >= {min_gap_s:.2f}s 的被切长停顿，无需抽帧审校")
        return None
    try:
        import PIL  # noqa: F401
    except ImportError as exc:
        raise SystemExit("缺少 Pillow（PIL），无法生成长停顿审校拼图，请用项目 venv Python 运行") from exc

    if frames_dir.is_dir():
        shutil.rmtree(frames_dir, ignore_errors=True)
    extracted = extract_long_cut_frames(cuts, frames_dir)
    build_long_cuts_sheet(extracted, sheet_path)
    plan_json.write_text(
        json.dumps([asdict(c) for c in cuts], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"long-cuts: 抽帧 {len(cuts)} 处（>= {min_gap_s:.2f}s）-> {sheet_path}")
    for idx, c in enumerate(cuts, 1):
        print(
            f"  #{idx:02d} {c.clip}  {_fmt_clock(c.gap_start_s)}–{_fmt_clock(c.gap_end_s)}"
            f"  (停顿 {c.gap_dur_s:.2f}s / 裁去 {c.removed_s:.2f}s)  --protect {c.protect_arg}"
        )
    return sheet_path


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
    plan["source"] = src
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
    parser.add_argument(
        "--inspect-long-cuts",
        action="store_true",
        help=(
            f"Extract midpoint frames of cut pauses >= --long-cut-min (default {DEFAULT_LONG_CUT_MIN_S}s) "
            "into a labeled contact sheet for visual review (e.g. spotting gel/watch/scenery pauses)."
        ),
    )
    parser.add_argument(
        "--long-cut-min",
        type=float,
        default=DEFAULT_LONG_CUT_MIN_S,
        help=f"Minimum pause length in seconds for --inspect-long-cuts (default {DEFAULT_LONG_CUT_MIN_S}).",
    )
    parser.add_argument(
        "--inspect-out",
        default=None,
        help="Optional output path for --inspect-long-cuts contact sheet (default <media-dir>/qc/long-cuts-sheet.jpg).",
    )
    args = parser.parse_args()
    media_dir = Path(args.media_dir).expanduser().resolve()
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
    global_protect, scoped_protect = parse_protect_scoped(args.protect)
    if global_protect or scoped_protect:
        parts_desc = [f"{a:.3f}-{b:.3f}" for a, b in global_protect] + [
            f"{sc}:{a:.3f}-{b:.3f}" for sc, a, b in scoped_protect
        ]
        print(
            "protect: "
            + ", ".join(parts_desc)
            + " (intersecting mid-gaps skipped for mean/outlier, kept in full)"
        )
    plans = []
    for clip in clips:
        source = raw_path(clip) if raw_path(clip).exists() else clip
        clip_protect = protect_for_clip(clip, global_protect, scoped_protect)
        plan = plan_clip(
            source,
            speech_detect=args.speech_detect,
            vad_model=vad_model,
            keep_lead_silence=keep_lead,
            protect=clip_protect,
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
        record_keeps(media_dir, plans)
        if args.inspect_long_cuts:
            inspect_long_cuts(
                media_dir,
                plans,
                min_gap_s=args.long_cut_min,
                out_path=Path(args.inspect_out) if args.inspect_out else None,
            )
        return 0
    for plan in plans:
        apply_clip(plan, dry_run=dry_run)
    if args.inspect_long_cuts:
        inspect_long_cuts(
            media_dir,
            plans,
            min_gap_s=args.long_cut_min,
            out_path=Path(args.inspect_out) if args.inspect_out else None,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
