#!/usr/bin/env python3
"""审片预览。有 logs/program.json 时写 mpv EDL，不拼预览成片。

播放清单按时间表的入点和时长直接播原片。冷开场和 close 的 0.2s xfade
只从非跑步那一侧扣掉，不做叠化；跑步段之间的风刮不扣。不渲 HUD，不重编码，
不烧字幕，不修响度。

没有这张表时，才把已经渲好的 HUD / 数据图片段接成一条 mp4：格式一致则
stream copy，对不上的段才按 preview profile 轻转。缺 HUD preview 就失败，
不会退回原片 + alpha 重压。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(TOOLS_DIR / "assemble"))
sys.path.insert(0, str(TOOLS_DIR / "subs"))

import log_timeline
import media_layout
import program_edl as edl
import todo_list
from export_spec import PREVIEW_SPEC, ExportSpec, video_codec_args
# 和最终导出用同一套 stats 图片判定，这样「有数据图却没有 close-stats」的失败条件和最终会叠的静帧一致。
# XFADE 只用来对齐时间轴，不在这里重压叠化。
from final_export import RAW_CLIP_PARTS, XFADE, _one, _stats_files
from txt_to_subs import parse_txt, write_srt

DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
# Mux slack after the xfade trim is already subtracted. Kept under one 0.2s overlap.
DURATION_SLACK_S = 0.15
# 30/1 and 30000/1001 are both copy-eligible. They are not the same rate.
NTSC_30 = 30000 / 1001
RATE_EPS = 0.001
PREVIEW_PIX_FMTS = {"yuv420p", "yuvj420p"}
H264_PROFILES = {"high", "main", "baseline"}


@dataclass(frozen=True)
class StreamInfo:
    vcodec: str
    width: int
    height: int
    pix_fmt: str
    fps: float
    profile: str | None
    sar: str
    acodec: str | None
    sample_rate: int | None
    channels: int | None
    n_streams: int
    n_video: int
    n_audio: int
    fps_rate: str = "30/1"


@dataclass(frozen=True)
class PreviewCut:
    open_clip: Path | None
    runs: tuple[Path, ...]
    close_clip: Path | None
    date: str

    @property
    def segments(self) -> tuple[Path, ...]:
        return tuple(p for p in (self.open_clip, *self.runs, self.close_clip) if p is not None)


@dataclass(frozen=True)
class SegmentAction:
    source: Path
    mode: str  # copy | remux | transcode
    video: str  # copy | encode
    audio: str  # copy | encode
    reason: str
    trim_start: float = 0.0
    trim_end: float = 0.0


@dataclass(frozen=True)
class PreviewPlan:
    actions: tuple[SegmentAction, ...]
    target: StreamInfo
    durations: tuple[float, ...]

    @property
    def expected_duration(self) -> float:
        total = 0.0
        for duration, action in zip(self.durations, self.actions, strict=True):
            total += duration - action.trim_start - action.trim_end
        return total


def _is_30(fps: float) -> bool:
    """True for integer 30/1 and phone 30000/1001. 60fps is not."""
    return abs(fps - 30.0) <= RATE_EPS or abs(fps - NTSC_30) <= RATE_EPS


def _rates_match(left: float, right: float) -> bool:
    return abs(left - right) <= RATE_EPS


def _rate_key(fps: float) -> str:
    if abs(fps - NTSC_30) <= RATE_EPS:
        return "30000/1001"
    if abs(fps - 30.0) <= RATE_EPS:
        return "30/1"
    return f"{fps:.3f}"


def _parse_rate(value: object) -> float:
    text = str(value or "").strip()
    if not text or text in {"0/0", "N/A"}:
        return 0.0
    if "/" in text:
        num, den = text.split("/", 1)
        denom = float(den)
        return float(num) / denom if denom else 0.0
    return float(text)


def _fps_fields(stream: dict) -> tuple[float, str]:
    fps = _frame_rate(stream)
    for key in ("avg_frame_rate", "r_frame_rate"):
        token = str(stream.get(key) or "")
        if "/" not in token:
            continue
        parsed = _parse_rate(token)
        if parsed <= 0 or abs(parsed - fps) > RATE_EPS:
            continue
        num, den = token.split("/", 1)
        try:
            return fps, f"{int(float(num))}/{int(float(den))}"
        except ValueError:
            continue
    return fps, _rate_key(fps)


def _frame_rate(stream: dict) -> float:
    avg = _parse_rate(stream.get("avg_frame_rate"))
    raw = _parse_rate(stream.get("r_frame_rate"))
    if avg > 0 and raw > 0 and abs(avg - raw) > 0.5:
        # Variable or mismatched rates are not a stable 30fps stream.
        if _is_30(avg) and not _is_30(raw):
            return raw
        if _is_30(raw) and not _is_30(avg):
            return avg
        return raw
    return avg or raw


def _sar(value: object) -> str:
    text = str(value or "").strip()
    if not text or text in {"N/A", "0:1"}:
        return "1:1"
    return text


def _optional_int(value: object) -> int | None:
    if value is None or value == "N/A" or value == "":
        return None
    return int(value)


def _video_matches(left: StreamInfo, right: StreamInfo) -> bool:
    if left.vcodec != right.vcodec or left.pix_fmt != right.pix_fmt or left.sar != right.sar:
        return False
    if (left.width, left.height) != (right.width, right.height):
        return False
    if not _is_30(left.fps) or not _is_30(right.fps) or not _rates_match(left.fps, right.fps):
        return False
    if left.profile and right.profile and left.profile != right.profile:
        return False
    return True


def _audio_matches(left: StreamInfo, right: StreamInfo) -> bool:
    return (
        left.acodec is not None
        and left.acodec == right.acodec
        and left.sample_rate == right.sample_rate
        and left.channels == right.channels
    )


def _clean(info: StreamInfo) -> bool:
    return info.n_video == 1 and info.n_audio == 1 and info.n_streams == 2


def _signature_key(info: StreamInfo) -> tuple:
    return (
        info.vcodec,
        info.width,
        info.height,
        info.pix_fmt,
        info.sar,
        info.profile or "",
        info.acodec,
        info.sample_rate,
        info.channels,
        _rate_key(info.fps),
    )


def classify_segment(info: StreamInfo, target: StreamInfo) -> tuple[str, str, str, str]:
    """Return mode, video action, audio action, and a short reason."""
    video_ok = _video_matches(info, target)
    audio_ok = _audio_matches(info, target)
    if video_ok and audio_ok and _clean(info):
        return "copy", "copy", "copy", ""
    if video_ok and audio_ok:
        return "remux", "copy", "copy", f"extra streams ({info.n_streams})"
    reasons: list[str] = []
    if not video_ok:
        if info.vcodec != target.vcodec:
            reasons.append(f"video {info.vcodec}!={target.vcodec}")
        if (info.width, info.height) != (target.width, target.height):
            reasons.append(f"size {info.width}x{info.height}!={target.width}x{target.height}")
        if info.pix_fmt != target.pix_fmt:
            reasons.append(f"pix_fmt {info.pix_fmt}!={target.pix_fmt}")
        if info.sar != target.sar:
            reasons.append(f"sar {info.sar}!={target.sar}")
        if not _rates_match(info.fps, target.fps) or not _is_30(info.fps) or not _is_30(target.fps):
            reasons.append(f"fps {info.fps:.3f}!={target.fps:.3f}")
        if info.profile and target.profile and info.profile != target.profile:
            reasons.append(f"profile {info.profile}!={target.profile}")
    if not audio_ok:
        reasons.append(
            f"audio {info.acodec}/{info.sample_rate}/{info.channels}"
            f"!={target.acodec}/{target.sample_rate}/{target.channels}"
        )
    return "transcode", "copy" if video_ok else "encode", "copy" if audio_ok else "encode", ", ".join(reasons)


def _is_hud_preview(path: Path) -> bool:
    return path.name.endswith("-hud-preview.mp4") and "hud-renders" in path.parts


def choose_target(
    segments: list[Path] | tuple[Path, ...],
    infos: list[StreamInfo],
    durations: list[float],
) -> StreamInfo:
    """Copy target is the HUD preview group's own pix_fmt and frame rate.

    Only hud-renders/*-hud-preview.mp4 segments vote. A longer h264 open or
    close, even at a different pix_fmt or 30/1 vs 30000/1001, does not outrank
    them. yuvj420p stays distinct from yuv420p. Ineligible HUD previews (for
    example 60fps) do not hand the target to open/close; those outliers are
    transcoded to a 30fps h264 preview profile at the HUD preview's size.
    """
    hud = [index for index, path in enumerate(segments) if _is_hud_preview(path)]
    if not hud:
        raise SystemExit(
            "Review preview has no HUD preview segment to take a copy target from. "
            "Review preview does not restack originals and HUD alpha."
        )
    groups: dict[tuple, list[tuple[StreamInfo, float]]] = {}
    for index in hud:
        info = infos[index]
        if not (_is_30(info.fps) and info.pix_fmt in PREVIEW_PIX_FMTS and info.acodec):
            continue
        groups.setdefault(_signature_key(info), []).append((info, durations[index]))
    if not groups:
        anchor = infos[max(hud, key=lambda index: durations[index])]
        return StreamInfo(
            vcodec="h264",
            width=anchor.width,
            height=anchor.height,
            pix_fmt="yuv420p",
            fps=30.0,
            fps_rate="30/1",
            profile="high",
            sar="1:1",
            acodec="aac",
            sample_rate=anchor.sample_rate or PREVIEW_SPEC.timeline.sample_rate,
            channels=anchor.channels or 2,
            n_streams=2,
            n_video=1,
            n_audio=1,
        )
    h264_groups = {key: members for key, members in groups.items() if key[0] == "h264"}
    pool = h264_groups or groups

    def score(key: tuple) -> tuple:
        members = pool[key]
        pixels = int(key[1]) * int(key[2])
        return (sum(item[1] for item in members), pixels, len(members))

    best = max(pool, key=score)
    return pool[best][0][0]


def _boundary_trims(
    index: int,
    count: int,
    duration: float,
    *,
    has_open: bool,
    has_close: bool,
) -> tuple[float, float]:
    """Match final_export's xfade shortening without restacking the blend.

    The final graph overlaps open into the first run, and the last run into
    close, by XFADE. Joins between runs do not change duration. Trim those
    same seconds off the short boundary clips while they are already being
    lightly transcoded. Leave the long HUD previews untouched.
    """
    if count < 2 or duration <= XFADE + 0.05:
        return 0.0, 0.0
    trim_end = XFADE if index == 0 and has_open else 0.0
    trim_start = XFADE if index == count - 1 and has_close else 0.0
    return trim_start, trim_end


def plan_preview(
    segments: list[Path] | tuple[Path, ...],
    infos: list[StreamInfo],
    durations: list[float],
    spec: ExportSpec = PREVIEW_SPEC,
    *,
    has_open: bool = False,
    has_close: bool = False,
) -> PreviewPlan:
    if spec.assembly != "concat-copy":
        raise SystemExit("Preview spec must use concat-copy assembly. Review preview does not restack.")
    if not segments:
        raise SystemExit("Review preview has no segments to concat.")
    if not (len(segments) == len(infos) == len(durations)):
        raise SystemExit("Preview plan inputs do not line up.")
    if any(duration <= 0 for duration in durations):
        raise SystemExit("A preview segment has no duration.")
    target = choose_target(segments, list(infos), list(durations))
    actions: list[SegmentAction] = []
    count = len(segments)
    for index, (source, info, duration) in enumerate(zip(segments, infos, durations, strict=True)):
        mode, video, audio, reason = classify_segment(info, target)
        trim_start, trim_end = _boundary_trims(
            index, count, duration, has_open=has_open, has_close=has_close,
        )
        if trim_start or trim_end:
            mode = "transcode"
            video = "encode"
            audio = "encode"
            notes: list[str] = []
            if trim_end:
                notes.append(f"xfade trim tail {trim_end:.3f}s")
            if trim_start:
                notes.append(f"xfade trim head {trim_start:.3f}s")
            reason = ", ".join(part for part in (reason, *notes) if part)
        actions.append(
            SegmentAction(source, mode, video, audio, reason, trim_start, trim_end)
        )
    return PreviewPlan(tuple(actions), target, tuple(durations))


def probe_duration(path: Path) -> float:
    raw = subprocess.check_output(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1",
            str(path),
        ],
        text=True,
    ).strip()
    return float(raw)


def probe_streams(path: Path) -> StreamInfo:
    raw = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
        text=True,
    )
    streams = json.loads(raw).get("streams") or []
    videos = [
        stream for stream in streams
        if stream.get("codec_type") == "video" and not (stream.get("disposition") or {}).get("attached_pic")
    ]
    audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if len(videos) != 1:
        raise SystemExit(
            f"{path.name} has {len(videos)} video streams. "
            "Review preview does not restack a replacement."
        )
    if not audios:
        raise SystemExit(
            f"{path.name} has no audio stream. "
            "Review preview keeps each segment's audio and does not restack from originals."
        )
    video = videos[0]
    audio = audios[0]
    profile = video.get("profile")
    fps, fps_rate = _fps_fields(video)
    return StreamInfo(
        vcodec=str(video.get("codec_name") or ""),
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        pix_fmt=str(video.get("pix_fmt") or ""),
        fps=fps,
        fps_rate=fps_rate,
        profile=str(profile).lower() if profile and profile != "N/A" else None,
        sar=_sar(video.get("sample_aspect_ratio")),
        acodec=str(audio.get("codec_name") or "") or None,
        sample_rate=_optional_int(audio.get("sample_rate")),
        channels=_optional_int(audio.get("channels")),
        n_streams=len(streams),
        n_video=len(videos),
        n_audio=len(audios),
    )


def _clip_date(path: Path) -> str:
    match = DATE_RE.match(path.name)
    if not match:
        raise SystemExit(f"Cannot read a YYYY-MM-DD date from {path.name}")
    return match.group(1)


def _original_runs(media_dir: Path) -> tuple[Path, ...]:
    return tuple(
        path for path in media_layout.glob_media(media_dir, "*-run-*.mp4", subdirs=(media_layout.RAW_DIR,))
        if not any(part in path.stem for part in RAW_CLIP_PARTS)
    )


def _preview_for(run: Path, media_dir: Path | None = None) -> Path:
    base = media_dir if media_dir is not None else run.parent
    return base / "hud-renders" / f"{run.stem}-hud-preview.mp4"


def _find_close(media_dir: Path, stats: tuple[Path, ...]) -> Path | None:
    close_stats = _one(
        [path for path in sorted(media_dir.glob("*-close-stats.mp4")) if path.is_file()],
        "close-stats",
    )
    close_raw = _one(
        [
            path for path in media_layout.glob_media(media_dir, "*-close.mp4", subdirs=(media_layout.RAW_DIR,))
            if "stats" not in path.name and "hud" not in path.name
        ],
        "close",
    )
    if stats:
        if close_stats is not None:
            return close_stats
        names = ", ".join(path.name for path in stats)
        if close_raw is None:
            raise SystemExit(
                f"Stats images are present ({names}) but there is no close or close-stats segment. "
                "Review preview does not restack stats onto another clip."
            )
        raise SystemExit(
            f"Stats images are present ({names}) but no rendered close-stats segment. "
            "Render the 数据图 segment with tools/assemble/overlay_close_stats.py first. "
            "Review preview does not restack close and stats."
        )
    if close_raw is not None:
        return close_raw
    if close_stats is not None:
        raise SystemExit(
            f"No stats images, so {close_stats.name} is not a preview segment, "
            "and there is no original close clip. "
            "Review preview does not restack."
        )
    return None


def discover_preview_cut(media_dir: Path) -> PreviewCut:
    """Resolve the review cut from rendered segment previews, never from HUD alpha."""
    runs = _original_runs(media_dir)
    if not runs:
        raise SystemExit(
            f"No original run clips in {media_dir}. "
            "Review preview concatenates HUD previews and does not restack originals."
        )
    missing = [run for run in runs if not _preview_for(run, media_dir).is_file()]
    if missing:
        names = ", ".join(_preview_for(run, media_dir).name for run in missing)
        raise SystemExit(
            f"Missing HUD preview(s): {names}. "
            "Render those segments with tools/hud/render_running_hud.py --overlay-only --preview first. "
            "Review preview does not restack originals and HUD alpha."
        )
    previews = tuple(_preview_for(run, media_dir) for run in runs)
    open_clip = _one(
        media_layout.glob_media(media_dir, "*-open.mp4", subdirs=(media_layout.RAW_DIR,)),
        "open",
    )
    close_clip = _find_close(media_dir, _stats_files(media_dir))
    return PreviewCut(open_clip, previews, close_clip, _clip_date(runs[0]))


def reject_preview_output(output: Path) -> None:
    if output.name.endswith("-run-final.mp4") or "upload" in output.parts:
        raise SystemExit("Review preview cannot be written as run-final or inside upload/")


def duration_slack(segments: int) -> float:
    return min(DURATION_SLACK_S, 0.06 + 0.01 * segments)


# 播放清单的虚拟时长必须贴着时间表。远小于一次 0.2s xfade，更不能吃进关键帧预卷。
PLAYLIST_DURATION_SLACK_S = 0.001
# mpv EDL v0：裸值不能含这些字符。开头的 % # ! 也会被解析成转义、注释或头。
_EDL_BARE_BREAKS = frozenset(",;\n!")


def assert_preview_ready(output: Path, expected_duration: float, segments: int) -> None:
    actual = probe_duration(output)
    slack = duration_slack(segments)
    if abs(actual - expected_duration) > slack:
        raise SystemExit(
            f"Review preview duration {actual:.3f}s != expected cut {expected_duration:.3f}s "
            f"(drift {actual - expected_duration:+.3f}s, slack {slack:.3f}s). "
            "Refusing a drifted preview."
        )
    info = probe_streams(output)
    if not _is_30(info.fps):
        raise SystemExit(
            f"Review preview is {info.fps:.3f} fps; expected 30fps so subtitle timing stays aligned."
        )


def format_plan(plan: PreviewPlan) -> str:
    target = plan.target
    lines = [
        "preview assembly=concat-copy "
        f"segments={len(plan.actions)} "
        f"target={target.vcodec} {target.width}x{target.height} "
        f"{target.fps:.3f}fps {target.pix_fmt} profile={target.profile or '-'} {target.acodec} "
        f"duration={plan.expected_duration:.3f}",
    ]
    for action in plan.actions:
        if action.mode == "copy":
            lines.append(f"copy {action.source}")
        else:
            lines.append(
                f"{action.mode} {action.source} video={action.video} audio={action.audio} ({action.reason})"
            )
    lines.append("concat=-c copy")
    return "\n".join(lines)


def normalized_path(work_dir: Path, index: int, source: Path) -> Path:
    return work_dir / f"{index:02d}-{source.stem}-norm.mp4"


def concat_inputs(plan: PreviewPlan, work_dir: Path) -> list[Path]:
    paths: list[Path] = []
    for index, action in enumerate(plan.actions):
        if action.mode == "copy":
            paths.append(action.source)
        else:
            paths.append(normalized_path(work_dir, index, action.source))
    return paths


def concat_list_text(paths: list[Path]) -> str:
    lines = []
    for path in paths:
        escaped = str(path.resolve()).replace("'", r"'\''")
        lines.append(f"file '{escaped}'\n")
    return "".join(lines)


def _rate_token(target: StreamInfo) -> str:
    return target.fps_rate or _rate_key(target.fps)


def _video_filters(info: StreamInfo, target: StreamInfo, action: SegmentAction, duration: float) -> list[str]:
    filters: list[str] = []
    if action.trim_start or action.trim_end:
        end = duration - action.trim_end
        filters.append(
            f"trim=start={action.trim_start:.6f}:end={end:.6f},setpts=PTS-STARTPTS"
        )
    if (info.width, info.height) != (target.width, target.height):
        width, height = target.width, target.height
        filters.append(
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1"
        )
    elif info.sar != "1:1":
        filters.append("setsar=1")
    if not _rates_match(info.fps, target.fps):
        filters.append(f"fps={_rate_token(target)}")
    return filters


def _audio_encode_args(target: StreamInfo, spec: ExportSpec) -> list[str]:
    if target.acodec not in (None, "aac"):
        raise SystemExit(
            f"A segment must be transcoded to {target.acodec} audio. "
            "This light transcode only emits AAC from the preview profile. "
            "Match the segment codecs so they can be stream-copied. "
            "Review preview does not restack originals and HUD alpha."
        )
    rate = target.sample_rate or spec.timeline.sample_rate
    channels = target.channels or 2
    return ["-c:a", "aac", "-b:a", spec.abitrate, "-ar", str(rate), "-ac", str(channels)]


def _video_encode_args(target: StreamInfo, spec: ExportSpec) -> list[str]:
    if target.vcodec != "h264":
        raise SystemExit(
            "A segment must be transcoded to match the others, but those segments are "
            f"{target.vcodec}, not the h264 preview profile. "
            "Stream-copy needs matching codecs. "
            "Review preview does not restack originals and HUD alpha."
        )
    args = video_codec_args(spec)
    if target.profile in H264_PROFILES:
        args.extend(["-profile:v", target.profile])
    return args


def build_normalize_cmd(
    info: StreamInfo,
    action: SegmentAction,
    dest: Path,
    target: StreamInfo,
    duration: float,
    spec: ExportSpec = PREVIEW_SPEC,
) -> list[str]:
    cmd = ["ffmpeg", "-y", "-nostdin", "-hide_banner", "-i", str(action.source)]
    if action.mode == "remux":
        return [
            *cmd,
            "-map", "0:v:0", "-map", "0:a:0",
            "-c", "copy",
            "-movflags", "+faststart",
            str(dest),
        ]
    filters = _video_filters(info, target, action, duration) if action.video == "encode" else []
    if filters:
        cmd.extend(["-vf", ",".join(filters)])
    cmd.extend(["-map", "0:v:0", "-map", "0:a:0"])
    if action.video == "encode":
        cmd.extend(_video_encode_args(target, spec))
        cmd.extend(["-pix_fmt", target.pix_fmt or "yuv420p", "-r", _rate_token(target)])
    else:
        cmd.extend(["-c:v", "copy"])
    if action.audio == "encode":
        if action.trim_start or action.trim_end:
            end = duration - action.trim_end
            cmd.extend([
                "-af",
                f"atrim=start={action.trim_start:.6f}:end={end:.6f},asetpts=PTS-STARTPTS",
            ])
        cmd.extend(_audio_encode_args(target, spec))
    else:
        cmd.extend(["-c:a", "copy"])
    if action.trim_start or action.trim_end:
        kept = duration - action.trim_start - action.trim_end
        cmd.extend(["-t", f"{kept:.6f}"])
    cmd.extend(["-movflags", "+faststart", str(dest)])
    return cmd


def build_concat_cmd(list_path: Path, output: Path) -> list[str]:
    return [
        "ffmpeg", "-y", "-nostdin", "-hide_banner",
        "-f", "concat", "-safe", "0", "-i", str(list_path),
        "-c", "copy",
        "-movflags", "+faststart",
        str(output),
    ]


def commands_for_plan(
    plan: PreviewPlan,
    infos: list[StreamInfo],
    output: Path,
    work_dir: Path,
    spec: ExportSpec = PREVIEW_SPEC,
) -> list[list[str]]:
    if len(infos) != len(plan.actions):
        raise SystemExit("Preview commands do not line up with probed segments.")
    list_path = work_dir / "concat.txt"
    commands: list[list[str]] = []
    for index, (info, action) in enumerate(zip(infos, plan.actions, strict=True)):
        if action.mode == "copy":
            continue
        commands.append(
            build_normalize_cmd(
                info,
                action,
                normalized_path(work_dir, index, action.source),
                plan.target,
                plan.durations[index],
                spec,
            )
        )
    commands.append(build_concat_cmd(list_path, output))
    return commands


def execute_plan(
    plan: PreviewPlan,
    infos: list[StreamInfo],
    output: Path,
    *,
    dry_run: bool,
    spec: ExportSpec = PREVIEW_SPEC,
) -> None:
    work_dir = output.parent / f".{output.stem}.preview-work"
    commands = commands_for_plan(plan, infos, output, work_dir, spec)
    print(format_plan(plan))
    for cmd in commands:
        print("$", " ".join(shlex.quote(part) for part in cmd))
    if dry_run:
        return
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)
    try:
        (work_dir / "concat.txt").write_text(
            concat_list_text(concat_inputs(plan, work_dir)),
            encoding="utf-8",
        )
        try:
            for cmd in commands:
                subprocess.run(cmd, check=True)
            assert_preview_ready(output, plan.expected_duration, len(plan.actions))
        except BaseException:
            output.unlink(missing_ok=True)
            raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def write_subtitle_sidecar(subtitles: Path, output: Path) -> Path:
    """外挂 SRT 写在播放清单旁边。时间沿用 subtitles.txt 的成片轴，不烧进画面。"""
    dest = output.with_suffix(".srt")
    write_srt(dest, parse_txt(subtitles))
    print(f"sidecar={dest}")
    return dest


def preview_play_span(action: dict) -> tuple[float, float]:
    """这一段在原片上的入点和时长。风刮不缩短，关键帧预卷不算进来。"""
    start = float(action["src_start_s"]) + float(action.get("trim_head_s") or 0.0)
    end = float(action["src_end_s"]) - float(action.get("trim_tail_s") or 0.0)
    return start, end - start


def quote_mpv_edl_value(value: str) -> str:
    """mpv EDL v0 的参数值。特殊字符用 %字节数% 原文，长度按 UTF-8 字节计。"""
    if not value or value[0] in "%#!" or any(ch in _EDL_BARE_BREAKS for ch in value):
        raw = value.encode("utf-8")
        return f"%{len(raw)}%{value}"
    return value


def format_mpv_edl_time(seconds: float) -> str:
    return f"{seconds:.6f}"


def mpv_edl_text(rows: list[tuple[str, float, float]]) -> str:
    """# mpv EDL v0，每行 路径,起始秒,时长秒。不要多余空白。"""
    lines = ["# mpv EDL v0"]
    for path, start, length in rows:
        if length <= 0:
            raise SystemExit(f"program preview range is empty for {path}")
        lines.append(
            f"{quote_mpv_edl_value(path)},{format_mpv_edl_time(start)},{format_mpv_edl_time(length)}"
        )
    return "\n".join(lines) + "\n"


def playlist_source(path: Path, playlist: Path, *, media_dir: Path | None = None) -> str:
    """和清单同在媒体目录时写相对路径（支持 preview/ -> ../raw/），否则写绝对路径。"""
    resolved = path.resolve()
    base = playlist.parent.resolve()
    if media_dir is not None:
        root = media_dir.expanduser().resolve()
        try:
            resolved.relative_to(root)
            base.relative_to(root)
            return Path(os.path.relpath(resolved, base)).as_posix()
        except ValueError:
            pass
    try:
        return resolved.relative_to(base).as_posix()
    except ValueError:
        return str(resolved)


def playlist_rows(actions: list[dict], sources: dict[str, Path]) -> list[tuple[str, float, float]]:
    rows: list[tuple[str, float, float]] = []
    for action in actions:
        if action.get("mode") != "copy":
            raise SystemExit(
                f"program preview refuses to re-encode {action.get('id')} ({action.get('mode')})"
            )
        start, length = preview_play_span(action)
        if length <= 0:
            raise SystemExit(f"program preview range is empty for {action.get('id')}")
        rows.append((str(sources[action["clip"]]), start, length))
    return rows


def virtual_duration(rows: list[tuple[str, float, float]]) -> float:
    return sum(length for _, _, length in rows)


def assert_playlist_matches_timeline(virtual: float, timeline: float) -> None:
    drift = virtual - timeline
    if abs(drift) > PLAYLIST_DURATION_SLACK_S:
        raise SystemExit(
            f"Review playlist duration {virtual:.3f}s != program timeline {timeline:.3f}s "
            f"(drift {drift:+.3f}s). "
            "The playlist uses timeline in/out points and must not include keyframe pre-roll."
        )


def review_playlist_path(media_dir: Path, episode: str, out: str | None) -> Path:
    if not out:
        return media_layout.preview_edl_path(media_dir, episode)
    path = Path(out).expanduser().resolve()
    if path.suffix.lower() == ".mp4":
        raise SystemExit("review preview writes an mpv EDL, not an mp4")
    if path.suffix.lower() != ".edl":
        raise SystemExit(f"review preview output must be an .edl file, not {path.name}")
    return path


def mpv_play_command(edl_path: Path, subtitles: Path | None) -> list[str]:
    """mpv 直接打开 EDL。不要加 --no-stdin，那是 IINA 占着 stdin 才需要的。"""
    cmd = ["mpv"]
    if subtitles is not None:
        cmd.append(f"--sub-file={subtitles}")
    cmd.append(str(edl_path))
    return cmd


def iina_play_command(edl_path: Path, subtitles: Path | None) -> list[str]:
    """IINA 1.5.1 能打开 .edl。字幕用 libmpv 认识的 --sub-files。

    mpv 手册写明 --sub-file 只是命令行别名，等于 --sub-files-append。
    IINA 把选项交给 libmpv，不认这个别名，--mpv-sub-file 会被静默丢掉。
    文件在前，选项放在 -- 后面。--no-stdin 只加给 IINA。
    """
    cmd = ["iina", "--no-stdin", str(edl_path)]
    if subtitles is not None:
        cmd.extend(["--", f"--sub-files={subtitles}"])
    return cmd


def launch_mpv(cmd: list[str]) -> str | None:
    """尝试启动 mpv。找不到或起不来时返回说明，不抛错。"""
    try:
        subprocess.Popen(cmd, start_new_session=True)
    except FileNotFoundError:
        return "mpv not found. The playlist was written; run the printed mpv command after installing mpv."
    except OSError as exc:
        return f"mpv failed to start ({exc}). The playlist was written; run the printed mpv command."
    return None


def _preview_from_program(args, media_dir: Path, *, check_overlays: bool = True) -> int:
    """按时间表写 mpv EDL。不拼预览成片，不渲 HUD，不重编码，不烧字幕，不修响度。

    句间刀改完后重写清单时，贴图签名可能已经对不上新时长。那时跳过贴图检查，
    让清单和音频先落到新表。确认导出仍用完整检查拒绝过期贴图。
    """
    table = edl.load_media(media_dir)
    problems = edl.validate(table, check_subs_stale=False, check_overlays=check_overlays)
    if problems:
        raise SystemExit("program timeline: " + "; ".join(problems))
    if not table["program"]:
        raise SystemExit("program timeline has no segments")
    episode = str(table.get("episode") or media_dir.name)
    output = review_playlist_path(media_dir, episode, args.out)
    reject_preview_output(output)
    sources: dict[str, Path] = {}
    for seg in table["program"]:
        clip = seg["clip"]
        if clip in sources:
            continue
        path = media_layout.resolve_media_path(
            media_dir, clip, subdirs=(media_layout.RAW_DIR, media_layout.STILLS_DIR)
        ).resolve()
        if not path.is_file():
            raise SystemExit(f"program clip not found: {path}")
        sources[clip] = Path(playlist_source(path, output, media_dir=media_dir))
    actions = edl.preview_actions(table)
    rows = playlist_rows(actions, sources)
    timeline = edl.frame_program_duration(table)
    duration = virtual_duration(rows)
    assert_playlist_matches_timeline(duration, timeline)
    document = mpv_edl_text(rows)
    subtitles = Path(args.subtitles).expanduser().resolve() if args.subtitles else None
    if subtitles is not None and not subtitles.is_file():
        raise SystemExit(f"subtitles not found: {subtitles}")
    sidecar = output.with_suffix(".srt") if subtitles is not None else None
    print(
        f"preview playlist segments={len(rows)} "
        f"virtual={duration:.3f}s timeline={timeline:.3f}s"
    )
    for action, (path, start, length) in zip(actions, rows, strict=True):
        print(f"  {action['id']} {action['clip']} start={start:.3f} length={length:.3f} {path}")
    mpv_cmd = mpv_play_command(output, sidecar)
    iina_cmd = iina_play_command(output, sidecar)
    print("mpv:", " ".join(shlex.quote(part) for part in mpv_cmd))
    print("iina:", " ".join(shlex.quote(part) for part in iina_cmd))
    if args.dry_run:
        print(document, end="")
        if sidecar is not None:
            print(f"sidecar={sidecar}")
        return 0
    if todo_list.load(media_dir).get("layout") != "done":
        raise SystemExit("todo layout is not done; refusing to write the preview")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(document, encoding="utf-8")
    if subtitles is not None:
        write_subtitle_sidecar(subtitles, output)
    print(f"Wrote {output}")
    if args.play:
        message = launch_mpv(mpv_cmd)
        if message:
            print(message, file=sys.stderr)
    try:
        todo_list.mark(media_dir, "preview", "done")
    except ValueError as exc:
        raise SystemExit(f"preview file written but todo was not updated: {exc}") from None
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--media-dir", required=True)
    parser.add_argument("--out", help="mpv EDL path. Default: YYYY-MM-DD-review-preview.edl in the media dir. Not an mp4.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--play",
        action="store_true",
        help="After writing the EDL, try to start mpv. A missing player does not fail the playlist.",
    )
    parser.add_argument(
        "--subtitles",
        help="Optional subtitles.txt. Writes an SRT beside the EDL on the virtual timeline. Does not burn in.",
    )
    args = parser.parse_args(argv)
    media_dir = Path(args.media_dir).expanduser().resolve()
    with log_timeline.span(media_dir, "review-preview", enabled=not args.dry_run) as wall:
        wall.rc = _preview(args, media_dir)
        return wall.rc


def _preview(args, media_dir: Path) -> int:
    if not media_dir.is_dir():
        raise SystemExit(f"media dir not found: {media_dir}")
    if edl.program_path(media_dir).is_file():
        return _preview_from_program(args, media_dir)
    if args.play:
        print("play applies to the program.json playlist only", file=sys.stderr)
    cut = discover_preview_cut(media_dir)
    output = Path(args.out).expanduser().resolve() if args.out else media_dir / f"{cut.date}-review-preview.mp4"
    reject_preview_output(output)
    segments = list(cut.segments)
    infos = [probe_streams(path) for path in segments]
    durations = [probe_duration(path) for path in segments]
    plan = plan_preview(
        segments,
        infos,
        durations,
        PREVIEW_SPEC,
        has_open=cut.open_clip is not None,
        has_close=cut.close_clip is not None,
    )
    subtitles = Path(args.subtitles).expanduser().resolve() if args.subtitles else None
    if subtitles is not None and not subtitles.is_file():
        raise SystemExit(f"subtitles not found: {subtitles}")
    execute_plan(plan, infos, output, dry_run=args.dry_run)
    if subtitles is not None:
        if args.dry_run:
            print(f"sidecar={output.with_suffix('.srt')}")
        else:
            write_subtitle_sidecar(subtitles, output)
            print(f"Wrote {output}")
    elif not args.dry_run:
        print(f"Wrote {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
