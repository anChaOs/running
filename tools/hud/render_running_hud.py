#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

try:
    fitdecode = importlib.import_module("fitdecode")
except ImportError:  # 运行时由仓库 .venv 提供；静态检查环境可能没有它。
    fitdecode = None

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from export_spec import PREVIEW_SPEC, video_codec_args
import log_timeline
import media_layout
import program_edl as edl
import todo_list
import venv_locate

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
HUD_DIR = Path(__file__).resolve().parent
_weather_spec = importlib.util.spec_from_file_location("hud_weather", HUD_DIR / "weather.py")
if _weather_spec is None or _weather_spec.loader is None:
    raise SystemExit("Missing tools/hud/weather.py")
_weather = importlib.util.module_from_spec(_weather_spec)
_weather_spec.loader.exec_module(_weather)
fetch_hourly_weather = _weather.fetch_hourly_weather
write_weather_json = _weather.write_weather_json
WEATHER_CITIES = _weather.CITIES


DEFAULT_TEMPLATE = HUD_DIR / "templates" / "gopro-dashboard-overlay-running-hud-landscape-map-safe.xml"
def _default_hud_font_path() -> Path:
    # Cross-platform default: bundled Source Han Sans SC Heavy (Mac+Linux).
    # Face index / wght axis applied inside gopro_dashboard_wrap.load_font.
    # System Hiragino/PingFang/Noto only if bundle missing.
    bundled = HUD_DIR / "fonts" / "SourceHanSansSC-Heavy.otf"
    for candidate in (
        bundled,
        HUD_DIR / "fonts" / "NotoSansSC-VF.ttf",
        Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/Library/Fonts/PingFang.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    ):
        if candidate.exists():
            return candidate
    return bundled


DEFAULT_FONT = _default_hud_font_path()
DEFAULT_CONFIG_DIR = Path("/tmp/gopro-overlay-config")
DEFAULT_CACHE_DIR = Path("/tmp/gopro-overlay-cache")
FFMPEG_PROFILES = HUD_DIR / "ffmpeg-profiles.json"

# overlay-only 的对外名称 → gopro-overlay --profile
# png 走内置 mov（PNG-in-MOV）；其余来自 tools/hud/ffmpeg-profiles.json
OVERLAY_PROFILE_MAP = {
    "prores4444": "prores4444",
    "png": "mov",
    "qtrle": "qtrle",
}


_print_lock = threading.Lock()


def _log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def run(
    cmd: list[str],
    *,
    dry_run: bool = False,
    log_path: Path | None = None,
    label: str | None = None,
) -> None:
    header = f"[{label}] " if label else ""
    _log(f"{header}$ {' '.join(str(part) for part in cmd)}")
    if dry_run:
        return
    if log_path is None:
        subprocess.run(cmd, check=True)
        return
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as logf:
        logf.write(f"$ {' '.join(str(part) for part in cmd)}\n")
        logf.flush()
        proc = subprocess.run(
            cmd,
            stdout=logf,
            stderr=subprocess.STDOUT,
            check=False,
        )
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd)


CLIP_SKIP = ("run-final", "orient", "transpose", "-raw", "pre-", "-bad", "-hud")


def discover_clips(media_dir: Path) -> list[Path]:
    # 只要 run-a / run-b 这类原段；成片 run-final、朝向备份、raw 不能再叠一层 HUD
    clips = [
        p for p in media_layout.glob_media(media_dir, "*-run-*.mp4", subdirs=(media_layout.RAW_DIR,))
        if not any(k in p.name for k in CLIP_SKIP)
    ]
    if clips:
        return clips
    return [
        path for path in media_layout.glob_media(media_dir, "*.mp4", subdirs=(media_layout.RAW_DIR,))
        if not edl.OPEN_STEM_RE.search(path.stem) and "-close" not in path.name  # open* / close*
        and not any(k in path.name for k in CLIP_SKIP)
    ]


def resolve_total_distance_meters(fit_path: Path) -> int | None:
    if fitdecode is None:
        raise RuntimeError("fitdecode is required; run this script with the repository .venv Python")
    total_distance_m = None

    with fitdecode.FitReader(fit_path) as fit_reader:
        for frame in (
            frame
            for frame in fit_reader
            if frame.frame_type == fitdecode.FIT_FRAME_DATA and frame.name == "record"
        ):
            for field in frame.fields:
                if field.name != "distance" or field.value is None:
                    continue
                try:
                    distance_m = float(field.value)
                except (TypeError, ValueError):
                    continue
                if total_distance_m is None or distance_m > total_distance_m:
                    total_distance_m = distance_m

    if total_distance_m is None:
        return None

    return max(1, round(total_distance_m))


def _remove_named_translate(root: ET.Element, target_name: str) -> None:
    for parent in root.iter():
        for child in list(parent):
            if child.tag == "translate" and child.attrib.get("name") == target_name:
                parent.remove(child)
                return


def resolve_fit_geo_time(fit_path: Path) -> tuple[float | None, float | None, datetime | None, datetime | None]:
    if fitdecode is None:
        raise RuntimeError("fitdecode is required; run this script with the repository .venv Python")
    lat = lon = None
    tmin = tmax = None
    with fitdecode.FitReader(fit_path) as fit_reader:
        for frame in (
            frame
            for frame in fit_reader
            if frame.frame_type == fitdecode.FIT_FRAME_DATA and frame.name == "record"
        ):
            fields = {field.name: field.value for field in frame.fields}
            ts = fields.get("timestamp")
            if ts is not None:
                if getattr(ts, "tzinfo", None) is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if tmin is None or ts < tmin:
                    tmin = ts
                if tmax is None or ts > tmax:
                    tmax = ts
            plat = fields.get("position_lat")
            plon = fields.get("position_long")
            if lat is None and plat is not None and plon is not None:
                lat_v = float(plat)
                lon_v = float(plon)
                if abs(lat_v) > 90:
                    lat_v = lat_v * (180.0 / 2**31)
                    lon_v = lon_v * (180.0 / 2**31)
                lat, lon = lat_v, lon_v
    return lat, lon, tmin, tmax


def prepare_resolved_template(
    template: Path,
    fit_path: Path,
    shoe_name: str | None = None,
    shoe_total_km_after_run: float | None = None,
    weather_ok: bool = False,
) -> Path:
    total_distance_m = resolve_total_distance_meters(fit_path)

    tree = ET.parse(template)
    root = tree.getroot()

    if total_distance_m is not None:
        # 进度条和短滑块都用本场总里程当 max，这样填充和当前点对齐
        for progress_bar in root.findall(".//component[@name='distance_progress_bar']"):
            progress_bar.set("max", str(total_distance_m))
        for progress_knob in root.findall(".//component[@name='distance_progress_knob']"):
            progress_knob.set("max", str(total_distance_m))

        total_distance_text = root.find(".//component[@name='distance_total_text']")
        if total_distance_text is not None:
            total_distance_unit = root.find(".//component[@name='distance_total_unit']")
            if total_distance_unit is not None:
                total_distance_text.text = f"{total_distance_m / 1000:.2f}"
            else:
                total_distance_text.text = f"{total_distance_m / 1000:.2f} km"

    shoe_group_name = "shoe_mileage_group"
    shoe_name_component = root.find(".//component[@name='shoe_name_text']")
    cleaned_shoe_name = (shoe_name or "").strip()
    if shoe_name_component is None or not cleaned_shoe_name or shoe_total_km_after_run is None:
        _remove_named_translate(root, shoe_group_name)
    else:
        shoe_name_component.text = cleaned_shoe_name
        # 鞋名右对齐：左内边距与右边距同为 20（按实际字形宽度算锚点）
        try:
            from PIL import ImageFont
            font_path = Path(__file__).resolve().parent / "fonts" / "SourceHanSansSC-Heavy.otf"
            size = int(shoe_name_component.get("size") or 15)
            font = ImageFont.truetype(str(font_path), size)
            name_w = font.getbbox(cleaned_shoe_name)[2] - font.getbbox(cleaned_shoe_name)[0]
            pad = 20
            shoe_name_component.set("x", str(pad + name_w))
            shoe_name_component.set("align", "right")
        except Exception:
            pass

    if not weather_ok:
        _remove_named_translate(root, "weather_group")

    tpl_key = f"{fit_path.resolve()}|{cleaned_shoe_name}|{shoe_total_km_after_run}|{int(weather_ok)}"
    fit_hash = hashlib.sha1(tpl_key.encode("utf-8")).hexdigest()[:8]
    resolved_template = DEFAULT_CONFIG_DIR / f"{template.stem}-{fit_path.stem}-{fit_hash}-resolved.xml"
    tree.write(resolved_template, encoding="unicode")
    return resolved_template


def ensure_ffmpeg_profiles(config_dir: Path) -> None:
    # 把仓库里的透明图层编码配置拷到 gopro-overlay 的 config-dir
    dest = config_dir / "ffmpeg-profiles.json"
    shutil.copyfile(FFMPEG_PROFILES, dest)


def probe_source_video(path: Path) -> dict[str, str | int]:
    raw = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,bit_rate,width,height",
            "-show_entries",
            "format=bit_rate",
            "-of",
            "json",
            str(path),
        ],
        text=True,
    )
    data = json.loads(raw)
    stream = data["streams"][0]
    fmt = data.get("format") or {}
    bit_rate = int(stream.get("bit_rate") or fmt.get("bit_rate") or 0)
    return {
        "codec": str(stream.get("codec_name") or "hevc"),
        "bit_rate": bit_rate,
        "width": int(stream.get("width") or 1920),
        "height": int(stream.get("height") or 1080),
    }


def bake_matched_preview(
    source: Path,
    overlay: Path,
    dest: Path,
    dry_run: bool = False,
    *,
    log_path: Path | None = None,
    label: str | None = None,
) -> None:
    # 单段 preview 使用统一轻量规格。整条审片预览只拼接这些文件，不再从原片和 alpha 重压。
    vcodec = video_codec_args(PREVIEW_SPEC)
    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(source),
        "-i",
        str(overlay),
        "-filter_complex",
        "[0:v][1:v]overlay=format=auto",
        *vcodec,
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        str(dest),
    ]
    if dry_run or log_path is None:
        run(cmd, dry_run=dry_run, label=label)
        return
    # Append into the same per-clip render log.
    header = f"[{label}] " if label else ""
    _log(f"{header}$ {' '.join(str(part) for part in cmd)}")
    with log_path.open("a", encoding="utf-8") as logf:
        logf.write(f"$ {' '.join(str(part) for part in cmd)}\n")
        logf.flush()
        proc = subprocess.run(cmd, stdout=logf, stderr=subprocess.STDOUT, check=False)
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd)



def render_one_clip(
    *,
    clip: Path,
    output_dir: Path,
    gopro_python: Path,
    gopro_dashboard: Path,
    font: Path,
    fit: Path,
    resolved_template: Path,
    video_end_time_mode: str,
    overlay_only: bool,
    overlay_profile: str,
    preview: bool,
    shoe_name: str,
    shoe_total_km_after_run: float,
    dry_run: bool,
    output_path: Path | None = None,
    range_start: float | None = None,
    range_end: float | None = None,
    clock_offset_s: float = 0.0,
) -> Path:
    """Render one clip. Returns output path. Raises on failure with clip in message."""
    clip = clip.expanduser().resolve()
    label = clip.name
    if output_path is not None:
        out = output_path
        out.parent.mkdir(parents=True, exist_ok=True)
    elif overlay_only:
        out = output_dir / f"{clip.stem}-hud-alpha.mov"
    else:
        out = output_dir / f"{clip.stem}-hud.mp4"
    # Per-clip cache avoids tile/map write races when jobs > 1.
    cache_name = clip.stem if range_start is None else f"{clip.stem}-{range_start:.3f}-{range_end:.3f}"
    cache_dir = DEFAULT_CACHE_DIR / cache_name
    cache_dir.mkdir(parents=True, exist_ok=True)
    log_path = out.parent / f"{out.stem}-hud-render.log"
    if overlay_only:
        cmd = hud_overlay_command(
            gopro_python=gopro_python,
            gopro_dashboard=gopro_dashboard,
            clip=clip,
            out=out,
            font=font,
            fit=fit,
            template=resolved_template,
            cache_dir=cache_dir,
            video_end_time_mode=video_end_time_mode,
            overlay_profile=overlay_profile,
            shoe_name=shoe_name,
            shoe_total_km_after_run=shoe_total_km_after_run,
            range_start=range_start,
            range_end=range_end,
            clock_offset_s=clock_offset_s,
        )
    else:
        if range_start is not None:
            raise ValueError("a source-time window is only supported for overlay alpha")
        cmd = [
            str(gopro_python),
            str(gopro_dashboard),
            str(clip),
            str(out),
            "--font",
            str(font),
            "--config-dir",
            str(DEFAULT_CONFIG_DIR),
            "--cache-dir",
            str(cache_dir),
            "--gpx",
            str(fit),
            "--use-fit-only",
            "--video-time-end",
            video_end_time_mode,
            "--layout",
            "xml",
            "--layout-xml",
            str(resolved_template),
            "--units-distance",
            "km",
            "--shoe-name",
            shoe_name,
            "--shoe-total-km-after-run",
            str(shoe_total_km_after_run),
        ]
        if abs(float(clock_offset_s)) > 1e-6:
            cmd.extend(["--clock-offset", f"{float(clock_offset_s):.6f}"])
    _log(f"[{label}] start -> {out.name}")
    try:
        run(cmd, dry_run=dry_run, log_path=None if dry_run else log_path, label=label)
        if preview:
            preview_out = output_dir / f"{clip.stem}-hud-preview.mp4"
            bake_matched_preview(
                clip,
                out,
                preview_out,
                dry_run=dry_run,
                log_path=None if dry_run else log_path,
                label=label,
            )
        _log(f"[{label}] ok -> {out.name}" + (f" (log {log_path.name})" if not dry_run else ""))
        return out
    except Exception as exc:
        raise RuntimeError(f"{label} failed: {exc}; see {log_path}") from exc


def _record_only(args) -> int:
    if args.preview:
        raise SystemExit("--record-only does not render, and it does not bake a preview")
    if args.shoe_total_km_after_run is None:
        raise SystemExit("--record-only needs -sk (cumulative km after this run)")
    media_dir = Path(args.media_dir).expanduser().resolve()
    table = edl.load_media(media_dir)
    city = None if args.no_weather else (args.weather_city or "shanghai")
    edl.save(media_dir, edl.record_hud(
        table,
        shoe_name=args.shoe_name,
        shoe_km_after=args.shoe_total_km_after_run if args.shoe_total_km_after_run is not None else 0.0,
        weather_city=city,
        overlay_profile=args.overlay_profile,
        video_end_time_mode=args.video_end_time_mode,
    ))
    todo_list.mark(media_dir, "hud-record", "done")
    todo_list.clear_prep(media_dir, ("hud-render",))
    print(edl.program_path(media_dir))
    return 0


def _alpha_dest(directory: Path, stem: str, profile: str) -> Path:
    # 渲染器固定写 {stem}-hud-alpha.mov。别的规格放进子目录，避免盖掉已有 ProRes。
    if profile == "prores4444":
        return directory / f"{stem}-hud-alpha.mov"
    return directory / profile / f"{stem}-hud-alpha.mov"


def _alpha_matches(path: Path, profile: str) -> bool:
    try:
        codec = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "default=nw=1:nk=1", str(path)],
            text=True,
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False
    expected = {"qtrle": "qtrle", "prores4444": "prores", "png": "png"}[profile]
    return codec == expected or codec.startswith(expected)


# 没传 --jobs 时的并行度，和渲染器默认、已发布期次用过的一致。
# --prep-alpha 和确认导出补画都把命令行 --jobs 传进来，不用这个数盖掉。
# 8 核机器建议 -j 6，留 1–2 核给系统和写 mov 的 ffmpeg。
HUD_EXPORT_JOBS = 2
HUD_ALPHA_MANIFEST = "hud-alpha.json"


def kept_source_steps(steps: list[float], start_s: float, end_s: float) -> list[float]:
    """原片时钟上的半开区间 [start, end)。透明层只画这些帧，不先裁出画面文件。"""
    from hud_window import iter_kept_ticks

    start = float(start_s)
    end = float(end_s)
    return [float(tick) for tick in iter_kept_ticks((float(step) for step in steps), start, end)]


def alpha_dest(media_dir: Path, job: dict, *, fps: int = 30, clock_offset_s: float = 0.0) -> Path:
    """透明层直接写到 hud-renders/<profile>/，不经过 hud-renders/keeps/。"""
    profile = str(job["overlay_profile"])
    stem = Path(str(job["clip"])).stem
    start_f = int(round(float(job["src_start_s"]) * fps))
    end_f = int(round(float(job["src_end_s"]) * fps))
    offset_ms = int(round(float(clock_offset_s) * 1000.0))
    tag = f"-o{offset_ms:+d}ms" if offset_ms != 0 else ""
    return _alpha_dest(media_dir / "hud-renders", f"{stem}-f{start_f}-{end_f}{tag}", profile)


def job_is_full_clip(job: dict, full: float | None) -> bool:
    if full is None:
        return False
    return float(job["src_start_s"]) <= 0.02 and float(job["src_end_s"]) >= float(full) - 0.02


def _source_sync_map(table: dict) -> dict[str, dict]:
    sync_map: dict[str, dict] = {}
    for row in table.get("source_sync", []):
        if not isinstance(row, dict) or not row.get("clip"):
            continue
        clip = str(row["clip"])
        if clip in sync_map:
            raise ValueError(f"duplicate source_sync clip: {clip}")
        sync_map[clip] = row
    return sync_map


def _norm_shoe_km(value: object) -> float | None:
    if value is None:
        return None
    km = float(value)
    if km < 0 or km != km:
        raise ValueError(f"shoe_km_after must be finite and >= 0, got {value!r}")
    return round(km, 3)


def hud_signature(table: dict, *, fps: int = 30) -> dict:
    hud = table.get("hud") or {}
    sync_map = _source_sync_map(table)
    sig_jobs = []
    for job in edl.hud_jobs(table, fps):
        item: dict = {
            "clip": job["clip"],
            "src_start_s": round(float(job["src_start_s"]), 6),
            "src_end_s": round(float(job["src_end_s"]), 6),
        }
        sync = sync_map.get(str(job["clip"])) or {}
        if sync.get("fit"):
            item["fit"] = str(sync["fit"])
        shoe_km = _norm_shoe_km(sync.get("shoe_km_after"))
        if shoe_km is not None:
            item["shoe_km_after"] = shoe_km
        sig_jobs.append(item)
    return {
        "overlay_profile": hud.get("overlay_profile") or edl.DEFAULT_OVERLAY_PROFILE,
        "shoe_name": hud.get("shoe_name"),
        "shoe_km_after": hud.get("shoe_km_after"),
        "weather_city": hud.get("weather_city"),
        "clock_offset_s": round(edl.clock_offset(table), 4),
        "fps": fps,
        "jobs": sig_jobs,
    }


def hud_manifest_path(media_dir: Path) -> Path:
    return media_dir / "logs" / HUD_ALPHA_MANIFEST


def plan_alpha_jobs(media_dir: Path, table: dict, durations: dict[str, float] | None = None, *, fps: int = 30) -> list[dict]:
    """每个要画 HUD 的留下区间一条。源是原片，产物不是 keeps。"""
    durations = durations or {}
    offset_s = edl.clock_offset(table)
    sync_map = _source_sync_map(table)
    plans = []
    for job in edl.hud_jobs(table, fps):
        full = durations.get(job["clip"])
        ranged = not job_is_full_clip(job, full)
        sync = sync_map.get(str(job["clip"])) or {}
        plan: dict = {
            "clip": job["clip"],
            "source": media_layout.resolve_media_path(media_dir, job["clip"], subdirs=(media_layout.RAW_DIR,)),
            "dest": alpha_dest(media_dir, job, fps=fps, clock_offset_s=offset_s),
            "src_start_s": float(job["src_start_s"]),
            "src_end_s": float(job["src_end_s"]),
            "overlay_profile": str(job["overlay_profile"]),
            "ranged": ranged,
        }
        if sync.get("fit"):
            plan["fit"] = str(sync["fit"])
        shoe_km = _norm_shoe_km(sync.get("shoe_km_after"))
        if shoe_km is not None:
            plan["shoe_km_after"] = shoe_km
        plans.append(plan)
    return plans


def hud_overlay_command(
    *,
    gopro_python: Path,
    gopro_dashboard: Path,
    clip: Path,
    out: Path,
    font: Path,
    fit: Path,
    template: Path,
    cache_dir: Path,
    video_end_time_mode: str,
    overlay_profile: str,
    shoe_name: str,
    shoe_total_km_after_run: float,
    range_start: float | None = None,
    range_end: float | None = None,
    config_dir: Path | None = None,
    windows_file: Path | None = None,
    clock_offset_s: float = 0.0,
) -> list[str]:
    """对原片画透明层。切开的区间用 --hud-start/--hud-end，不另写画面文件。

    windows_file 列出同一条原片上的多个窗口。一个 wrap 进程加载一次 FIT 和模板，
    再按文件里的输出路径逐段写 alpha。不要和 --hud-start/--hud-end 一起用。
    """
    cmd = [
        str(gopro_python),
        str(gopro_dashboard),
        str(clip),
        str(out),
        "--font",
        str(font),
        "--config-dir",
        str(config_dir or DEFAULT_CONFIG_DIR),
        "--cache-dir",
        str(cache_dir),
        "--gpx",
        str(fit),
        "--use-fit-only",
        "--video-time-end",
        video_end_time_mode,
        "--layout",
        "xml",
        "--layout-xml",
        str(template),
        "--units-distance",
        "km",
        "--generate",
        "overlay",
        "--profile",
        OVERLAY_PROFILE_MAP[overlay_profile],
        "--bg",
        "0,0,0,0",
        "--shoe-name",
        shoe_name,
        "--shoe-total-km-after-run",
        str(shoe_total_km_after_run),
    ]
    if abs(float(clock_offset_s)) > 1e-6:
        cmd.extend(["--clock-offset", f"{float(clock_offset_s):.6f}"])
    if windows_file is not None:
        cmd.extend(["--hud-windows", str(windows_file)])
    elif range_start is not None or range_end is not None:
        if range_start is None or range_end is None:
            raise ValueError("HUD range needs both start and end")
        cmd.extend(["--hud-start", f"{float(range_start):.6f}", "--hud-end", f"{float(range_end):.6f}"])
    return cmd


def _plan_source_key(plan: dict) -> tuple[str, str]:
    return (str(Path(plan["source"]).resolve()), str(plan["overlay_profile"]))


def _dominant_processes(size: int, jobs: int) -> int:
    """一条原片最多拆成 jobs 个进程。段数够时每路至少两段，避免退回一段一进程。"""
    paired = max(1, size // 2)
    return max(1, min(size, jobs, paired))


def _split_group(windows: list[dict], count: int) -> list[list[dict]]:
    count = max(1, min(count, len(windows)))
    size = len(windows)
    batches: list[list[dict]] = []
    start = 0
    for index in range(count):
        length = size // count + (1 if index < (size % count) else 0)
        batches.append(windows[start:start + length])
        start += length
    return [batch for batch in batches if batch]


def batch_alpha_plans(plans: list[dict], jobs: int) -> list[list[dict]]:
    """按原片归组。一个进程只画一条原片上的多段。

    某一条原片的窗口占了大多数时，把它拆给最多 jobs 个进程，避免短片结束后只剩一路。
    拆开的每一路仍然一次加载、连续画自己那几段。
    """
    if jobs < 1:
        raise SystemExit("--jobs must be >= 1")
    grouped: dict[tuple[str, str], list[dict]] = {}
    for plan in plans:
        grouped.setdefault(_plan_source_key(plan), []).append(plan)
    if not grouped:
        return []
    groups = sorted(grouped.values(), key=len, reverse=True)
    sizes = [len(group) for group in groups]
    counts = [1] * len(groups)
    if jobs > 1 and sizes[0] > sum(sizes) - sizes[0]:
        counts[0] = _dominant_processes(sizes[0], jobs)
    batches: list[list[dict]] = []
    for group, count in zip(groups, counts, strict=True):
        batches.extend(_split_group(group, count))
    return batches


def alpha_windows_spec(batch: list[dict]) -> dict:
    """交给一个 wrap 的窗口清单。整段留下的原片不写 start/end，透明层从原片 0 起。"""
    windows = []
    for plan in batch:
        if plan.get("ranged"):
            start: float | None = float(plan["src_start_s"])
            end: float | None = float(plan["src_end_s"])
        else:
            start = end = None
        windows.append(
            {
                "start": start,
                "end": end,
                "output": str(Path(plan["dest"]).resolve()),
            }
        )
    return {"windows": windows}


def _plans_by_profile(plans: list[dict]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for plan in plans:
        groups.setdefault(str(plan["overlay_profile"]), []).append(plan)
    return groups


def hud_keep_trim_cmd(src: Path, dest: Path, start: float, end: float) -> list[str]:
    """旧路径：先把留下的区间编码成画面，再拿去渲 HUD。export_alphas 不再调用。

    留着是因为 copy 会停在关键帧上，时长一变 HUD 取样就偏。新路径不写这个文件。
    """
    if end <= start:
        raise ValueError(f"HUD keep range is empty: {start:.6f}..{end:.6f}")
    length = end - start
    return [
        "ffmpeg", "-y", "-nostdin", "-hide_banner",
        "-ss", f"{start:.6f}",
        "-i", str(src),
        "-t", f"{length:.6f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-c:a", "aac", "-b:a", "128k",
        str(dest),
    ]


def _trim_keep_for_hud(src: Path, dest: Path, start: float, end: float, duration: float) -> None:
    """裁出留下的区间，并把 mtime 设成原片时间上的结束点，HUD 才不会按成片时间取样。"""
    subprocess.run(hud_keep_trim_cmd(src, dest, start, end), check=True)
    mtime = edl.kept_alpha_mtime(src.stat().st_mtime, duration, end)
    os.utime(dest, (mtime, mtime))


def _trim_keeps(trims: list[tuple[Path, Path, float, float, float]]) -> None:
    if not trims:
        return
    workers = min(HUD_EXPORT_JOBS, len(trims))

    def _one(item: tuple[Path, Path, float, float, float]) -> None:
        src, piece, start, end, full = item
        _trim_keep_for_hud(src, piece, start, end, full)

    if workers == 1:
        for item in trims:
            _one(item)
        return
    errors: list[Exception] = []
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hud-trim") as pool:
        futures = [pool.submit(_one, item) for item in trims]
        for fut in as_completed(futures):
            try:
                fut.result()
            except Exception as exc:
                errors.append(exc)
    if errors:
        raise errors[0]


def overlay_render_argv(
    *,
    render_dir: Path,
    clips: list[str],
    output_dir: Path,
    fit: Path,
    hud: dict,
    weather: Path,
    profile: str,
    jobs: int,
    clock_offset_s: float = 0.0,
) -> list[str]:
    argv = [
        "--media-dir", str(render_dir),
        "--fit", str(fit),
        "--clips", *clips,
        "--overlay-only",
        "--overlay-profile", profile,
        "--output-dir", str(output_dir),
        "-sn", str(hud.get("shoe_name") or "Secret Shoe"),
        "-sk", str(hud.get("shoe_km_after") or 0),
        "-j", str(jobs),
    ]
    if weather.is_file():
        argv.extend(["--weather-json", str(weather)])
    elif hud.get("weather_city"):
        argv.extend(["--weather-city", str(hud["weather_city"])])
    else:
        argv.append("--no-weather")
    argv.extend(["--video-end-time-mode", str(hud.get("video_end_time_mode") or "file-modified")])
    argv.extend(["--clock-offset", f"{float(clock_offset_s):.6f}"])
    return argv


def _manifest_files(media_dir: Path, plans: list[dict]) -> list[dict]:
    rows = []
    for plan in plans:
        dest: Path = plan["dest"]
        rows.append(
            {
                "path": dest.relative_to(media_dir).as_posix(),
                "bytes": dest.stat().st_size if dest.is_file() else -1,
                "clip": plan["clip"],
                "src_start_s": plan["src_start_s"],
                "src_end_s": plan["src_end_s"],
                "ranged": bool(plan["ranged"]),
            }
        )
    return rows


def write_alpha_manifest(media_dir: Path, table: dict, plans: list[dict], *, fps: int = 30) -> Path:
    path = hud_manifest_path(media_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "signature": hud_signature(table, fps=fps),
        "files": _manifest_files(media_dir, plans),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def alphas_ready(media_dir: Path, table: dict, *, fps: int = 30) -> bool:
    """清单和文件都对得上当前时间表才复用。对不上就重渲，不读 keeps。"""
    path = hud_manifest_path(media_dir)
    if not path.is_file():
        return False
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    if saved.get("signature") != hud_signature(table, fps=fps):
        return False
    files = saved.get("files")
    plans = plan_alpha_jobs(media_dir, table, fps=fps)
    if not isinstance(files, list) or len(files) != len(plans):
        return False
    for row, plan in zip(files, plans, strict=True):
        if not isinstance(row, dict):
            return False
        rel = row.get("path")
        if rel != plan["dest"].relative_to(media_dir).as_posix():
            return False
        dest = media_dir / str(rel)
        if not dest.is_file():
            return False
        try:
            size = int(row.get("bytes"))
        except (TypeError, ValueError):
            return False
        if dest.stat().st_size != size:
            return False
        if "keeps" in dest.parts:
            return False
    return True


def planned_alpha_paths(media_dir: Path, table: dict, *, fps: int = 30) -> list[Path]:
    return [plan["dest"] for plan in plan_alpha_jobs(media_dir, table, fps=fps)]


def export_alphas(
    media_dir: Path,
    table: dict,
    durations: dict[str, float],
    *,
    dry_run: bool,
    fps: int = 30,
    jobs: int | None = None,
) -> list[Path]:
    """按留下的入出点直接画透明层。不写 hud-renders/keeps/。

    整段留下的原片不限窗口，透明层时间从原片 0 起。同一条原片的切开区间
    交给同一个 wrap：FIT 和模板加载一次，每段仍写成自己的 alpha mov。
    原片像素留到确认导出时再解一次。jobs 是这一步的并行路数，默认 2。
    """
    worker_count = HUD_EXPORT_JOBS if jobs is None else jobs
    if worker_count < 1:
        raise SystemExit("--jobs must be >= 1")
    hud = table.get("hud") or {}
    if not hud.get("recorded"):
        raise SystemExit("HUD data is not recorded on the program timeline")
    plans = plan_alpha_jobs(media_dir, table, durations, fps=fps)
    for plan in plans:
        if "keeps" in plan["dest"].parts:
            raise SystemExit(f"HUD alpha must not be written under keeps: {plan['dest']}")
    fits = media_layout.find_fits(media_dir)
    if not fits and not dry_run:
        raise SystemExit(f"No FIT file found in {media_dir}")
    fit = fits[0] if fits else media_layout.weather_json_write_path(media_dir).with_name("run-data.fit")
    weather = media_layout.weather_json_read_path(media_dir)
    clock_offset_s = edl.clock_offset(table)
    can_reuse_existing = False
    saved_sizes: dict[str, int] | None = None
    saved_job_meta: dict[tuple[str, float, float], tuple[str | None, float | None]] | None = None
    manifest_file = hud_manifest_path(media_dir)
    if manifest_file.is_file():
        try:
            saved_payload = json.loads(manifest_file.read_text(encoding="utf-8")) or {}
            saved_sig = saved_payload.get("signature") or {}
            cur_sig = hud_signature(table, fps=fps)
            global_keys = ("overlay_profile", "shoe_name", "shoe_km_after", "weather_city", "clock_offset_s", "fps")
            if not any(saved_sig.get(k) != cur_sig.get(k) for k in global_keys):
                files_list = saved_payload.get("files")
                jobs_list = saved_sig.get("jobs")
                if isinstance(files_list, list) and isinstance(jobs_list, list):
                    saved_sizes = {
                        str(row["path"]): int(row["bytes"])
                        for row in files_list
                        if isinstance(row, dict) and "path" in row and "bytes" in row
                    }
                    saved_job_meta = {
                        (
                            str(row["clip"]),
                            round(float(row["src_start_s"]), 6),
                            round(float(row["src_end_s"]), 6),
                        ): (
                            str(row["fit"]) if row.get("fit") else None,
                            _norm_shoe_km(row.get("shoe_km_after")),
                        )
                        for row in jobs_list
                        if isinstance(row, dict) and "clip" in row and "src_start_s" in row and "src_end_s" in row
                    }
                    can_reuse_existing = True
        except (json.JSONDecodeError, TypeError, ValueError):
            can_reuse_existing = False
    pending = []
    any_job_invalidated = False
    for plan in plans:
        dest = plan["dest"]
        rel = dest.relative_to(media_dir).as_posix()
        size_ok = saved_sizes is not None and dest.is_file() and saved_sizes.get(rel) == dest.stat().st_size
        job_key = (plan["clip"], round(float(plan["src_start_s"]), 6), round(float(plan["src_end_s"]), 6))
        cur_meta = (plan.get("fit"), _norm_shoe_km(plan.get("shoe_km_after")))
        meta_ok = saved_job_meta is not None and saved_job_meta.get(job_key) == cur_meta
        if not meta_ok:
            any_job_invalidated = True
        if can_reuse_existing and size_ok and meta_ok and dest.is_file() and _alpha_matches(dest, plan["overlay_profile"]):
            _log(f"reuse {rel}")
            continue
        pending.append(plan)
        if dry_run:
            window = ""
            if plan["ranged"]:
                window = f" --hud-start {plan['src_start_s']:.6f} --hud-end {plan['src_end_s']:.6f}"
            off_note = f" clock_offset={clock_offset_s:+.3f}s" if abs(clock_offset_s) > 1e-6 else ""
            _log(
                f"would render {rel} from {plan['source'].name}"
                f"{window} profile={plan['overlay_profile']}{off_note}"
            )
    if dry_run:
        if pending:
            batch_count = sum(
                len(batch_alpha_plans(group, worker_count))
                for group in _plans_by_profile(pending).values()
            )
            usable = min(worker_count, batch_count) if batch_count else 0
            _log(
                f"would start {batch_count} wrap process(es) for {len(pending)} window(s) "
                f"with --jobs {usable}"
            )
        return [plan["dest"] for plan in plans]
    # Validate and group all pending per-clip FITs up front so missing FITs fail before any render work.
    grouped_renders: list[tuple[str, Path, float | None, list[dict]]] = []
    default_fit_resolved = fit.resolve()
    for profile, profile_plans in _plans_by_profile(pending).items():
        fit_groups: dict[tuple[Path, float | None], list[dict]] = {}
        for plan in profile_plans:
            if plan.get("fit"):
                plan_fit = media_layout.resolve_media_path(media_dir, plan["fit"], subdirs=(media_layout.DATA_DIR,))
                if not plan_fit.is_file():
                    raise SystemExit(f"Missing per-clip FIT for {plan['clip']}: {plan_fit}")
                plan_fit = plan_fit.resolve()
            else:
                plan_fit = default_fit_resolved
            plan_shoe_km = _norm_shoe_km(plan.get("shoe_km_after"))
            fit_groups.setdefault((plan_fit, plan_shoe_km), []).append(plan)
        for (group_fit, group_shoe_km), group_plans in fit_groups.items():
            grouped_renders.append((profile, group_fit, group_shoe_km, group_plans))
    if pending and (not can_reuse_existing or any_job_invalidated) and manifest_file.is_file():
        # 先撤销旧清单，避免中途失败时把旧参数和新渲染出的半截产物混在一起。
        manifest_file.unlink(missing_ok=True)
    for profile, group_fit, group_shoe_km, group_plans in grouped_renders:
        group_hud = dict(hud)
        if group_shoe_km is not None:
            group_hud["shoe_km_after"] = group_shoe_km
        argv = overlay_render_argv(
            render_dir=media_dir,
            clips=list(dict.fromkeys(plan["clip"] for plan in group_plans)),
            output_dir=media_dir / "hud-renders" / profile,
            fit=group_fit,
            hud=group_hud,
            weather=weather,
            profile=profile,
            jobs=worker_count,
            clock_offset_s=clock_offset_s,
        )
        args = _parse_args(argv)
        args.alpha_jobs = group_plans
        # 不走 main()：调用方决定墙钟记在 hud-render 还是 final-export。
        rc = _render_main(args)
        if rc:
            raise SystemExit(f"HUD render failed for profile {profile} fit {group_fit.name}")
    for plan in plans:
        if not plan["dest"].is_file():
            raise SystemExit(f"HUD alpha missing: {plan['dest']}")
    write_alpha_manifest(media_dir, table, plans, fps=fps)
    return [plan["dest"] for plan in plans]


def alpha_batch_argv(
    batch: list[dict],
    *,
    batch_index: int,
    gopro_python: Path,
    gopro_dashboard: Path,
    font: Path,
    fit: Path,
    resolved_template: Path,
    video_end_time_mode: str,
    overlay_profile: str,
    shoe_name: str,
    shoe_total_km_after_run: float,
    cache_dir: Path | None = None,
    clock_offset_s: float = 0.0,
) -> list[str]:
    """一条原片、一个 wrap。窗口清单写在该进程自己的缓存目录里。"""
    if not batch:
        raise SystemExit("HUD batch is empty")
    source = Path(batch[0]["source"]).resolve()
    profile = str(batch[0]["overlay_profile"])
    if profile != overlay_profile:
        raise SystemExit(f"HUD batch profile {profile} does not match {overlay_profile}")
    dests: list[str] = []
    for plan in batch:
        if Path(plan["source"]).resolve() != source or str(plan["overlay_profile"]) != profile:
            raise SystemExit("HUD batch must stay on one source and one profile")
        dest = Path(plan["dest"])
        if "keeps" in dest.parts:
            raise SystemExit(f"HUD alpha must not be written under keeps: {dest}")
        dests.append(str(dest.resolve()))
    if len(dests) != len(set(dests)):
        raise SystemExit("HUD batch windows share an output path")
    cache = cache_dir or (DEFAULT_CACHE_DIR / f"{source.stem}-{profile}-batch-{batch_index}")
    cache.mkdir(parents=True, exist_ok=True)
    windows_path = cache / "windows.json"
    windows_path.write_text(
        json.dumps(alpha_windows_spec(batch), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    for plan in batch:
        Path(plan["dest"]).parent.mkdir(parents=True, exist_ok=True)
    return hud_overlay_command(
        gopro_python=gopro_python,
        gopro_dashboard=gopro_dashboard,
        clip=source,
        out=Path(batch[0]["dest"]),
        font=font,
        fit=fit,
        template=resolved_template,
        cache_dir=cache,
        video_end_time_mode=video_end_time_mode,
        overlay_profile=overlay_profile,
        shoe_name=shoe_name,
        shoe_total_km_after_run=shoe_total_km_after_run,
        windows_file=windows_path,
        clock_offset_s=clock_offset_s,
    )


def launch_alpha_batch(
    batch: list[dict],
    *,
    batch_index: int,
    gopro_python: Path,
    gopro_dashboard: Path,
    font: Path,
    fit: Path,
    resolved_template: Path,
    video_end_time_mode: str,
    overlay_profile: str,
    shoe_name: str,
    shoe_total_km_after_run: float,
    dry_run: bool,
    clock_offset_s: float = 0.0,
) -> None:
    source = Path(batch[0]["source"])
    cmd = alpha_batch_argv(
        batch,
        batch_index=batch_index,
        gopro_python=gopro_python,
        gopro_dashboard=gopro_dashboard,
        font=font,
        fit=fit,
        resolved_template=resolved_template,
        video_end_time_mode=video_end_time_mode,
        overlay_profile=overlay_profile,
        shoe_name=shoe_name,
        shoe_total_km_after_run=shoe_total_km_after_run,
        clock_offset_s=clock_offset_s,
    )
    log_path = Path(batch[0]["dest"]).parent / f"{source.stem}-batch-{batch_index}-hud-render.log"
    run(cmd, dry_run=dry_run, log_path=None if dry_run else log_path, label=source.name)


def render_alpha_batches(batches: list[list[dict]], worker_count: int, launch) -> None:
    """同时最多 worker_count 个 wrap。短片先启动，长片的拆分块留在队列里接上。"""
    if worker_count < 1:
        raise SystemExit("--jobs must be >= 1")
    if not batches:
        return
    workers = min(worker_count, len(batches))
    window_count = sum(len(batch) for batch in batches)
    _log(
        f"Rendering {window_count} HUD window(s) in {len(batches)} wrap process(es) "
        f"with --jobs {workers}"
    )
    ordered = sorted(enumerate(batches), key=lambda item: (len(item[1]), item[0]))

    def _one(item: tuple[int, list[dict]]) -> None:
        index, batch = item
        launch(batch, batch_index=index)

    failures: list[str] = []
    if workers == 1:
        for item in ordered:
            try:
                _one(item)
            except Exception as exc:
                failures.append(str(exc))
                _log(f"ERROR: {exc}")
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hud-alpha") as pool:
            futures = [pool.submit(_one, item) for item in ordered]
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception as exc:
                    failures.append(str(exc))
                    _log(f"ERROR: {exc}")
    if failures:
        _log("\nHUD render failed for:")
        for item in failures:
            _log(f"  - {item}")
        raise SystemExit(1)


def _render_alpha_jobs(
    plans: list[dict],
    *,
    gopro_python: Path,
    gopro_dashboard: Path,
    font: Path,
    fit: Path,
    resolved_template: Path,
    video_end_time_mode: str,
    overlay_profile: str,
    shoe_name: str,
    shoe_total_km_after_run: float,
    dry_run: bool,
    jobs_n: int,
    clock_offset_s: float = 0.0,
) -> int:
    """按原片合并启动 wrap。每个窗口仍然写成自己的 alpha mov。"""
    batches = batch_alpha_plans(plans, jobs_n)

    def _launch(batch: list[dict], batch_index: int) -> None:
        launch_alpha_batch(
            batch,
            batch_index=batch_index,
            gopro_python=gopro_python,
            gopro_dashboard=gopro_dashboard,
            font=font,
            fit=fit,
            resolved_template=resolved_template,
            video_end_time_mode=video_end_time_mode,
            overlay_profile=overlay_profile,
            shoe_name=shoe_name,
            shoe_total_km_after_run=shoe_total_km_after_run,
            dry_run=dry_run,
            clock_offset_s=clock_offset_s,
        )

    render_alpha_batches(batches, jobs_n, _launch)
    return 0


def _prep_alpha(args) -> int:
    """时间表冻结后直接渲留下区间的透明层。不等字幕确认，也不写 keeps。"""
    if args.preview:
        raise SystemExit("--prep-alpha does not bake a preview")
    media_dir = Path(args.media_dir).expanduser().resolve()
    table = edl.load_media(media_dir)
    problems = edl.validate(table, require_frozen=True)
    if problems:
        raise SystemExit("program timeline: " + "; ".join(problems))
    if todo_list.load(media_dir).get("preview") != "done":
        raise SystemExit("HUD prep needs preview done; it does not need confirmed subtitles")
    durations: dict[str, float] = {}
    for job in edl.hud_jobs(table):
        path = media_layout.resolve_media_path(media_dir, job["clip"], subdirs=(media_layout.RAW_DIR,))
        if job["clip"] in durations:
            continue
        if not path.is_file():
            if args.dry_run:
                continue
            raise SystemExit(f"program clip not found: {path}")
        try:
            if args.dry_run:
                raw = subprocess.check_output(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
                    text=True,
                    stderr=subprocess.DEVNULL,
                ).strip()
                durations[job["clip"]] = float(raw)
            else:
                durations[job["clip"]] = _probe_duration(path)
        except (subprocess.CalledProcessError, FileNotFoundError, ValueError):
            if not args.dry_run:
                raise
    with log_timeline.span(media_dir, "hud-render", enabled=not args.dry_run) as wall:
        export_alphas(media_dir, table, durations, dry_run=args.dry_run, jobs=args.jobs)
        if not args.dry_run:
            todo_list.mark(media_dir, "hud-render", "done")
        wall.rc = 0
        return 0


def _probe_duration(path: Path) -> float:
    raw = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        text=True,
    ).strip()
    return float(raw)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.record_only:
        return _record_only(args)
    if args.prep_alpha:
        return _prep_alpha(args)
    if args.preview:
        args.overlay_only = True
        _log("warning: --preview encodes an uncut review file in this same job; the official flow does not")
    media_dir = Path(args.media_dir).expanduser()
    with log_timeline.span(media_dir, "hud-render", enabled=not args.dry_run) as wall:
        wall.rc = _render_main(args)
        return wall.rc


def _parse_args(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(
        description="Render running HUDs automatically with gopro-dashboard-overlay."
    )
    parser.add_argument("--media-dir", required=True, help="Directory containing MP4 clips and FIT file")
    parser.add_argument("--fit", help="FIT file path; defaults to the first *-run-data.fit in media dir")
    parser.add_argument("--clips", nargs="*", help="Specific clip filenames inside media dir")
    parser.add_argument("--template", default=str(DEFAULT_TEMPLATE), help="Layout XML template path")
    parser.add_argument(
        "--map",
        action="store_true",
        help="Use the platform-safe full-route map HUD template (same as default unless --template overrides it)",
    )
    parser.add_argument(
        "--font",
        default=str(DEFAULT_FONT),
        help="Font file for the HUD (CJK+Latin). Default: bundled Source Han Sans SC Heavy. "
        "Honored by wrap unless HUD_FONT_PATH is set (env wins). Optional HUD_FONT_INDEX / HUD_FONT_WGHT for TTC/VF.",
    )
    parser.add_argument(
        "--video-end-time-mode",
        "--video-time-mode",
        dest="video_end_time_mode",
        choices=["file-created", "file-modified"],
        default="file-modified",
        help="Which file timestamp should be treated as the video end time; the start time is inferred as end time minus duration. For this workflow, file-modified is the safer default on macOS because gopro-dashboard's file-created mode uses ctime",
    )
    parser.add_argument("--output-dir", help="Defaults to <media-dir>/hud-renders")
    parser.add_argument("-sn", "--shoe-name", default="Secret Shoe", help="HUD shoe name (default: Secret Shoe)")
    parser.add_argument(
        "-sk",
        "--shoe-total-km-after-run",
        type=float,
        help="Cumulative shoe mileage after this run, in km; defaults to this run's total distance",
    )
    parser.add_argument(
        "--overlay-only",
        action="store_true",
        help="Export HUD as a transparent overlay (MOV with alpha) instead of baking it into the video",
    )
    parser.add_argument(
        "--overlay-profile",
        choices=sorted(OVERLAY_PROFILE_MAP),
        default="qtrle",
        help="Alpha encode for --overlay-only. Default qtrle (lighter than ProRes 4444). png is PNG-in-MOV; prores4444 is the heavier Jianying-friendly option",
    )
    parser.add_argument(
        "--record-only",
        action="store_true",
        help="Write shoe, weather, and overlay profile into logs/program.json. Do not render",
    )
    parser.add_argument(
        "--prep-alpha",
        action="store_true",
        help="After logs/program.json is frozen, draw HUD alpha for kept ranges only. "
        "Does not write hud-renders/keeps and does not wait for confirmed subtitles. "
        "Uses --jobs. On an 8-core machine, -j 6 leaves 1-2 cores for the system and ffmpeg",
    )
    parser.add_argument(
        "--preview",
        action="store_true",
        help="After overlay, bake a lightweight review mp4. Implies --overlay-only; final export reads the source clip and alpha layer instead",
    )
    parser.add_argument("--no-weather", action="store_true", help="Do not fetch Open-Meteo weather for the HUD")
    parser.add_argument(
        "--weather-json",
        help="Use this hourly weather JSON instead of fetching Open-Meteo",
    )
    parser.add_argument(
        "--weather-city",
        choices=sorted(WEATHER_CITIES),
        help="Fetch Open-Meteo with city coordinates and FIT time window. Do not send FIT GPS.",
    )
    parser.add_argument(
        "--clock-offset",
        type=float,
        default=None,
        help="Camera clock offset in seconds (FIT_time - camera_clock; positive when camera is behind GPS). "
        "Defaults to logs/program.json clock_offset_s (or 0.0).",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=2,
        help="Parallel HUD workers (default: 2). --prep-alpha and confirmed-export HUD backfill "
        "use this value. On an 8-core machine, --prep-alpha -j 6 leaves 1-2 cores for the "
        "system and the ffmpeg that writes each mov. Use 1 for serial.",
    )
    return parser.parse_args(argv)


def resolve_gopro_python(
    repo_root: Path = REPO_ROOT,
    *,
    executable: str | Path | None = None,
    virtual_env: str | None = None,
) -> Path | None:
    return venv_locate.resolve_gopro_python(
        repo_root, executable=executable, virtual_env=virtual_env
    )


def _render_main(args) -> int:
    gopro_python = resolve_gopro_python(REPO_ROOT)
    gopro_dashboard = Path(__file__).resolve().parent / "gopro_dashboard_wrap.py"
    if gopro_python is None or not gopro_python.exists():
        raise SystemExit(
            "Missing gopro-overlay venv Python (checked current interpreter, VIRTUAL_ENV, "
            "repo .venv, git-common-dir main repo .venv, and PATH)."
        )
    if not gopro_dashboard.exists():
        raise SystemExit(f"Missing CLI: {gopro_dashboard}")

    media_dir = Path(args.media_dir).expanduser().resolve()
    template = Path(args.template).expanduser().resolve()
    if args.map and str(args.template) == str(DEFAULT_TEMPLATE):
        template = DEFAULT_TEMPLATE.resolve()
    font = Path(args.font).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else media_dir / "hud-renders"
    output_dir.mkdir(parents=True, exist_ok=True)
    DEFAULT_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    DEFAULT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if args.overlay_only:
        ensure_ffmpeg_profiles(DEFAULT_CONFIG_DIR)

    if args.fit:
        fit = Path(args.fit).expanduser().resolve()
    else:
        fits = media_layout.find_fits(media_dir)
        if not fits:
            raise SystemExit(f"No FIT file found in {media_dir}")
        fit = fits[0]

    if args.clips:
        clips = [
            media_layout.resolve_media_path(media_dir, clip, subdirs=(media_layout.RAW_DIR,))
            for clip in args.clips
        ]
    else:
        clips = discover_clips(media_dir)

    if not clips:
        raise SystemExit(f"No clips found in {media_dir}")

    fit_total_km = 0.0
    total_distance_m = resolve_total_distance_meters(fit)
    if total_distance_m is not None:
        fit_total_km = total_distance_m / 1000
    default_shoe_total_km_after_run = args.shoe_total_km_after_run
    if default_shoe_total_km_after_run is None:
        default_shoe_total_km_after_run = fit_total_km
    os.environ["HUD_SHOE_TOTAL_KM_AFTER_RUN"] = str(default_shoe_total_km_after_run)
    os.environ["HUD_SHOE_RUN_TOTAL_KM"] = f"{fit_total_km:.6f}"
    print(
        f"Shoe: after={default_shoe_total_km_after_run:.2f} km  "
        f"run={fit_total_km:.3f} km  before={max(0.0, default_shoe_total_km_after_run - fit_total_km):.2f} km"
    )

    weather_path = (
        media_layout.weather_json_read_path(media_dir)
        if (args.no_weather or args.weather_json)
        else media_layout.weather_json_write_path(media_dir)
    )
    weather_ok = False
    if args.no_weather:
        pass
    elif args.weather_json:
        weather_path = Path(args.weather_json).expanduser().resolve()
        if not weather_path.exists():
            raise SystemExit(f"Weather JSON not found: {weather_path}")
        payload = json.loads(weather_path.read_text(encoding="utf-8"))
        weather_ok = bool(payload.get("hours"))
        print(f"Weather hours: {len(payload.get('hours') or [])} from {weather_path}")
    else:
        _, _, tmin, tmax = resolve_fit_geo_time(fit)
        if not args.weather_city:
            # 不把 FIT GPS 发给 Open-Meteo（CLAUDE.md / p3-hud 硬规则）；忘了 flag 就停，不偷偷用坐标
            raise SystemExit("天气需要 --weather-city shanghai（或 --weather-json / --no-weather）；不会用 FIT 经纬度查天气。")
        lat, lon = WEATHER_CITIES[args.weather_city]
        if lat is not None and lon is not None and tmin is not None and tmax is not None:
            try:
                if args.dry_run:
                    weather_ok = True
                    print(f"Weather would fetch Open-Meteo for {lat:.4f},{lon:.4f} {tmin} -> {tmax}")
                else:
                    hours = fetch_hourly_weather(lat, lon, tmin, tmax)
                    write_weather_json(weather_path, lat, lon, hours)
                    weather_ok = bool(hours)
                    print(f"Weather hours: {len(hours)} ({lat:.4f},{lon:.4f})")
            except Exception as exc:
                print(f"Weather fetch skipped: {exc}")
        else:
            print("Weather fetch skipped: missing coordinates or FIT time")
    os.environ["HUD_WEATHER_JSON"] = str(weather_path)

    resolved_template = prepare_resolved_template(
        template,
        fit,
        shoe_name=args.shoe_name,
        shoe_total_km_after_run=default_shoe_total_km_after_run,
        weather_ok=weather_ok,
    )

    clock_offset_s = args.clock_offset
    if clock_offset_s is None:
        program_file = edl.program_path(media_dir)
        if program_file.is_file():
            try:
                clock_offset_s = edl.clock_offset(edl.load(program_file))
            except (ValueError, OSError, json.JSONDecodeError):
                clock_offset_s = 0.0
        else:
            clock_offset_s = 0.0

    alpha_jobs = list(getattr(args, "alpha_jobs", None) or [])
    if alpha_jobs:
        return _render_alpha_jobs(
            alpha_jobs,
            gopro_python=gopro_python,
            gopro_dashboard=gopro_dashboard,
            font=font,
            fit=fit,
            resolved_template=resolved_template,
            video_end_time_mode=args.video_end_time_mode,
            overlay_profile=args.overlay_profile,
            shoe_name=args.shoe_name,
            shoe_total_km_after_run=default_shoe_total_km_after_run,
            dry_run=args.dry_run,
            jobs_n=args.jobs,
            clock_offset_s=clock_offset_s,
        )

    if args.jobs < 1:
        raise SystemExit("--jobs must be >= 1")
    jobs = min(args.jobs, len(clips))
    _log(f"Rendering {len(clips)} clip(s) with --jobs {jobs}")

    def _kwargs(clip: Path) -> dict:
        return dict(
            clip=clip,
            output_dir=output_dir,
            gopro_python=gopro_python,
            gopro_dashboard=gopro_dashboard,
            font=font,
            fit=fit,
            resolved_template=resolved_template,
            video_end_time_mode=args.video_end_time_mode,
            overlay_only=args.overlay_only,
            overlay_profile=args.overlay_profile,
            preview=args.preview,
            shoe_name=args.shoe_name,
            shoe_total_km_after_run=default_shoe_total_km_after_run,
            dry_run=args.dry_run,
            clock_offset_s=clock_offset_s,
        )

    failures: list[str] = []
    if jobs == 1:
        for clip in clips:
            try:
                render_one_clip(**_kwargs(clip))
            except Exception as exc:
                failures.append(str(exc))
                _log(f"ERROR: {exc}")
    else:
        with ThreadPoolExecutor(max_workers=jobs, thread_name_prefix="hud") as pool:
            futures = {pool.submit(render_one_clip, **_kwargs(clip)): clip for clip in clips}
            for fut in as_completed(futures):
                clip = futures[fut]
                try:
                    fut.result()
                except Exception as exc:
                    failures.append(str(exc))
                    _log(f"ERROR: {exc}")

    if failures:
        _log("\nHUD render failed for:")
        for item in failures:
            _log(f"  - {item}")
        raise SystemExit(1)

    _log(f"\nDone. Output directory: {output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
