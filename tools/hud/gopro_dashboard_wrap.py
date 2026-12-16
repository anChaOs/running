#!/usr/bin/env python3
"""调用 gopro-dashboard 前注入 pace_quote、特粗字重，并允许 FIT-only 出透明图层。"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import os
import runpy
import shutil
import subprocess
import sys
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path

import fitdecode
from gopro_overlay import arguments as go_args
from gopro_overlay import font as go_font
from gopro_overlay import layout_xml as lx
from gopro_overlay.dimensions import Dimension
from gopro_overlay.gpmf import GPS_FIXED_VALUES
from gopro_overlay.journey import Journey
from gopro_overlay.layout import Overlay
from gopro_overlay.layout_components import metric_value as metric_value_fn
from gopro_overlay.layout_components import text as text_widget
from gopro_overlay.rdp import rdp
from gopro_overlay.units import units
from gopro_overlay.widgets import map as map_widgets
from PIL import Image
from PIL import ImageDraw
from PIL import ImageFont

from route_progress import completed_route_index
from route_progress import progress_from_entry


_orig_formatter = lx.quantity_formatter_for
_orig_arguments = go_args.gopro_dashboard_arguments
_orig_load_font = go_font.load_font
_orig_metric_accessor_from = lx.metric_accessor_from
_orig_overlay_init = Overlay.__init__
_orig_create_text = lx.Widgets.create_text
_orig_create_metric = lx.Widgets.create_metric

# ---------------------------------------------------------------------------
# Unified HUD typeface (ONE family for CJK + Latin — no dual-font mix).
#
# Prefer a heavier / slightly rounder athletic feel (old Noto Sans Black vibe),
# NOT the flat UI look of Noto CJK Bold / PingFang Regular.
#
# Cross-platform production default: Source Han Sans SC Heavy bundled under
#   tools/hud/fonts/SourceHanSansSC-Heavy.otf (Adobe — same lineage as Noto CJK,
#   Heavy ≈ athletic Black). Same face on Mac and Linux for consistent renders.
# Fallbacks (if bundle missing): Noto Sans SC VF wght=900 → Hiragino Sans GB W6
#   → PingFang SC Semibold → system Noto Sans CJK SC Bold.
# Resolve order for the unified face:
#   1) HUD_FONT_PATH (+ optional HUD_FONT_INDEX / HUD_FONT_WGHT)
#   2) CLI --font (gopro-overlay / render_running_hud.py)
#   3) bundled SourceHanSansSC-Heavy.otf, then other fallbacks
# ---------------------------------------------------------------------------

_HUD_DIR = Path(__file__).resolve().parent
_BUNDLED_HEAVY = _HUD_DIR / "fonts" / "SourceHanSansSC-Heavy.otf"
_BUNDLED_VF = _HUD_DIR / "fonts" / "NotoSansSC-VF.ttf"


def _ttc_face_names(path: Path) -> list[tuple[int, str, str]]:
    """Return [(index, family, subfamily)] for a TTC/TTF via the name table."""
    import struct

    data = path.read_bytes()
    if data[:4] == b"ttcf":
        num = struct.unpack(">I", data[8:12])[0]
        offsets = struct.unpack(f">{num}I", data[12 : 12 + 4 * num])
    else:
        offsets = (0,)

    faces: list[tuple[int, str, str]] = []
    for idx, offset in enumerate(offsets):
        _scaler, num_tables = struct.unpack(">4sH", data[offset : offset + 6])
        pos = offset + 12
        name_off = None
        name_len = 0
        for _ in range(num_tables):
            tag, _csum, off, length = struct.unpack(">4sIII", data[pos : pos + 16])
            pos += 16
            if tag == b"name":
                name_off, name_len = off, length
                break
        if name_off is None:
            faces.append((idx, "", ""))
            continue
        nd = data[name_off : name_off + name_len]
        _fmt, count, string_offset = struct.unpack(">HHH", nd[:6])
        names: dict[int, str] = {}
        for i in range(count):
            plat, enc, lang, name_id, length, soff = struct.unpack(
                ">HHHHHH", nd[6 + i * 12 : 6 + (i + 1) * 12]
            )
            raw = nd[string_offset + soff : string_offset + soff + length]
            text_val = None
            if plat == 3 and enc == 1:
                text_val = raw.decode("utf-16-be", errors="ignore")
            elif plat == 0:
                text_val = raw.decode("utf-16-be", errors="ignore")
            elif plat == 1 and enc == 0:
                text_val = raw.decode("mac-roman", errors="ignore")
            if text_val is None:
                continue
            if name_id not in names or (plat == 3 and lang == 0x409):
                names[name_id] = text_val
        family = names.get(16) or names.get(1) or ""
        sub = names.get(17) or names.get(2) or ""
        faces.append((idx, family, sub))
    return faces


def _pick_face(
    path: Path,
    family_needles: tuple[str, ...],
    prefer_subs: tuple[str, ...],
    exclude_needles: tuple[str, ...] = (),
) -> tuple[int, str] | None:
    try:
        faces = _ttc_face_names(path)
    except OSError:
        return None
    matched: list[tuple[int, int, str]] = []
    for idx, family, sub in faces:
        blob = f"{family} {sub}"
        if any(x.lower() in blob.lower() for x in exclude_needles):
            continue
        if not any(n.lower() in blob.lower() for n in family_needles):
            continue
        rank = len(prefer_subs)
        for i, pref in enumerate(prefer_subs):
            if pref.lower() in sub.lower() or pref.lower() in blob.lower():
                rank = i
                break
        label = f"{family} {sub}".strip() or path.name
        matched.append((rank, idx, label))
    if not matched:
        return None
    matched.sort()
    _rank, idx, label = matched[0]
    return idx, label


def resolve_hud_font() -> tuple[str, int, str, list[float] | None]:
    """Pick one CJK+Latin face. Returns (path, ttc_index, label, variation_axes|None)."""
    env_path = os.environ.get("HUD_FONT_PATH")
    env_index = os.environ.get("HUD_FONT_INDEX")
    env_wght = os.environ.get("HUD_FONT_WGHT")
    if env_path and Path(env_path).exists():
        idx = int(env_index) if env_index is not None else 0
        axes = [float(env_wght)] if env_wght else None
        return env_path, idx, f"env HUD_FONT_PATH ({Path(env_path).name}#{idx})", axes

    # Cross-platform production default: bundled Source Han Sans SC Heavy
    if _BUNDLED_HEAVY.exists():
        return (
            str(_BUNDLED_HEAVY),
            0,
            "Source Han Sans SC Heavy [bundled — Mac+Linux production default]",
            None,
        )

    # Bundled alt: Noto Sans SC variable at Black (900)
    if _BUNDLED_VF.exists():
        return (
            str(_BUNDLED_VF),
            0,
            "Noto Sans SC VF wght=900 [bundled fallback]",
            [900.0],
        )

    # Mac system fallback: Hiragino Sans GB W6
    hira = Path("/System/Library/Fonts/Hiragino Sans GB.ttc")
    if hira.exists():
        picked = _pick_face(
            hira,
            family_needles=("Hiragino Sans GB", "冬青黑体"),
            prefer_subs=("W6", "W5", "W3"),
        )
        if picked:
            idx, label = picked
            return str(hira), idx, f"{label} [Mac system fallback]", None
        return str(hira), 2, "Hiragino Sans GB#2 W6-ish [Mac system fallback]", None

    # Mac alt: PingFang SC Semibold
    for pf in (
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/Library/Fonts/PingFang.ttc"),
        Path("/System/Library/Fonts/Supplemental/PingFang.ttc"),
    ):
        if not pf.exists():
            continue
        picked = _pick_face(
            pf,
            family_needles=("PingFang SC", "苹方-简", "PingFangSC"),
            prefer_subs=("Semibold", "Medium", "Regular", "Bold"),
        )
        if picked:
            idx, label = picked
            return str(pf), idx, f"{label} [Mac system fallback — PingFang SC]", None
        return str(pf), 0, "PingFang.ttc#0 [Mac system fallback]", None

    # Last resort: system Noto CJK SC Bold (flatter UI look)
    for noto in (
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    ):
        if not noto.exists():
            continue
        picked = _pick_face(
            noto,
            family_needles=("Noto Sans CJK SC",),
            prefer_subs=("Bold", "Regular"),
            exclude_needles=("Mono",),
        )
        if picked:
            idx, label = picked
            return str(noto), idx, f"{label} [system last-resort — flatter than Heavy]", None
        return str(noto), 2, f"{noto.name}#2 [system last-resort]", None

    raise OSError(
        "No unified CJK+Latin HUD font found. Place SourceHanSansSC-Heavy.otf under "
        "tools/hud/fonts/ (repo default) or set HUD_FONT_PATH."
    )


HUD_FONT_PATH, HUD_FONT_INDEX, HUD_FONT_LABEL, HUD_FONT_AXES = resolve_hud_font()
_hud_font_logged = False
_cli_font_applied = False


def _load_hud_face(size: int, path: str | None = None, index: int | None = None, axes=None):
    path = path if path is not None else HUD_FONT_PATH
    index = HUD_FONT_INDEX if index is None else index
    axes = HUD_FONT_AXES if axes is None else axes
    loaded = ImageFont.truetype(font=path, size=size, index=index)
    if axes and hasattr(loaded, "set_variation_by_axes"):
        try:
            loaded.set_variation_by_axes(list(axes))
        except OSError:
            pass
    return loaded


def _apply_cli_font_if_needed(font: str) -> None:
    """HUD_FONT_PATH > CLI --font > bundled/default from resolve_hud_font()."""
    global HUD_FONT_PATH, HUD_FONT_INDEX, HUD_FONT_LABEL, HUD_FONT_AXES, _cli_font_applied
    if _cli_font_applied:
        return
    _cli_font_applied = True
    if os.environ.get("HUD_FONT_PATH"):
        # Already resolved from env in resolve_hud_font(); CLI --font must not win.
        return
    if not font:
        return
    cli = Path(font).expanduser()
    if not cli.exists():
        return
    # Same path as already resolved default → keep label/index/axes.
    if cli.resolve() == Path(HUD_FONT_PATH).resolve():
        return
    idx = int(os.environ["HUD_FONT_INDEX"]) if os.environ.get("HUD_FONT_INDEX") else 0
    axes = [float(os.environ["HUD_FONT_WGHT"])] if os.environ.get("HUD_FONT_WGHT") else None
    HUD_FONT_PATH = str(cli.resolve())
    HUD_FONT_INDEX = idx
    HUD_FONT_AXES = axes
    HUD_FONT_LABEL = f"CLI --font ({cli.name}#{idx})"


def load_font(font: str, size: int = 32):
    """Load unified HUD face. Order: HUD_FONT_PATH > --font > bundled Heavy."""
    global _hud_font_logged
    _apply_cli_font_if_needed(font)
    if not _hud_font_logged:
        print(f"HUD font (unified CJK+Latin, heavier): {HUD_FONT_LABEL}")
        print(f"  file: {HUD_FONT_PATH}  index={HUD_FONT_INDEX}  axes={HUD_FONT_AXES}")
        _hud_font_logged = True

    loaded = _load_hud_face(size)

    def font_variant(*args, **kwargs):
        new_size = size
        if args:
            new_size = args[0]
        new_size = kwargs.get("size", new_size)
        return _load_hud_face(int(new_size))

    loaded.font_variant = font_variant
    return loaded



def create_text(self, element, entry, **kwargs):
    """Weather value composites (right-aligned inside pills). Labels stay plain left text."""
    name = element.attrib.get("name", "")
    if name not in ("wx_env_values", "wx_body_values"):
        return _orig_create_text(self, element, entry, **kwargs)

    font = self._font(element, "size", d=14)

    def env_values():
        e = entry()
        temp = getattr(e, "wx_temp", None)
        rh = getattr(e, "wx_rh", None)
        t_s = "-" if temp is None else f"{int(round(float(temp.m)))}"
        r_s = "-" if rh is None else f"{int(round(float(rh.m)))}"
        return f"{r_s}% · {t_s}°"

    def body_values():
        e = entry()
        feels = getattr(e, "wx_feels", None)
        f_s = "-" if feels is None else f"{int(round(float(feels.m)))}"
        return f"{f_s}°"

    return text_widget(
        at=lx.at(element),
        value=env_values if name == "wx_env_values" else body_values,
        font=font,
        align=lx.attrib(element, "align", d="right"),
        direction=lx.attrib(element, "direction", d="ltr"),
        fill=lx.rgbattr(element, "rgb", d=(255, 255, 255)),
        stroke=lx.rgbattr(element, "outline", d=(0, 0, 0)),
        stroke_width=lx.iattrib(element, "outline_width", d=2),
    )


def metric_accessor_from(name: str):
    extra = {
        # 禁止 FIT speed 缺失时回退到 GPS 反算的 cspeed（开表起步前 GPS 漂移会产生假配速）
        "speed": lambda e: getattr(e, "speed", None),
        "wx_temp": lambda e: getattr(e, "wx_temp", None),
        "wx_feels": lambda e: getattr(e, "wx_feels", None),
        "wx_rh": lambda e: getattr(e, "wx_rh", None),
        "elapsed": lambda e: getattr(e, "elapsed", None),
        "shoe_odo": lambda e: getattr(e, "shoe_odo", None),
    }
    if name in extra:
        return extra[name]
    return _orig_metric_accessor_from(name)


def create_metric(self, element, entry, **kwargs):
    if lx.attrib(element, "format", d=None) == "pace_quote":
        return text_widget(
            cache=lx.battrib(element, "cache", d=True),
            at=lx.at(element),
            value=metric_value_fn(
                entry,
                accessor=metric_accessor_from(lx.attrib(element, "metric")),
                converter=self.converters.converter(lx.attrib(element, "units", d=None)),
                formatter=lx.quantity_formatter_from(element),
                default="--′--″",
            ),
            font=self._font(element, "size", d=16),
            align=lx.attrib(element, "align", d="left"),
            fill=lx.rgbattr(element, "rgb", d=(255, 255, 255)),
            stroke=lx.rgbattr(element, "outline", d=(0, 0, 0)),
            stroke_width=lx.iattrib(element, "outline_width", d=2),
        )
    return _orig_create_metric(self, element, entry, **kwargs)


def _fit_path_from_argv() -> Path | None:
    argv = sys.argv
    for i, token in enumerate(argv):
        if token in {"--gpx", "--fit"} and i + 1 < len(argv):
            path = Path(argv[i + 1])
            return path if path.exists() else None
        for prefix in ("--gpx=", "--fit="):
            if token.startswith(prefix):
                path = Path(token.split("=", 1)[1])
                return path if path.exists() else None
    return None


def _event_type_name(value) -> str:
    if value is None:
        return ""
    return str(getattr(value, "name", value))


def _parse_timer_intervals(fit_path: Path) -> list[tuple[datetime, datetime]]:
    # 运动时长跟 COROS「运动时间」：只累计 timer start→stop，不含暂停。
    events: list[tuple[datetime, str]] = []
    first_record = last_record = None
    with fitdecode.FitReader(fit_path) as reader:
        for frame in reader:
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue
            fields = {field.name: field.value for field in frame.fields}
            ts = fields.get("timestamp")
            if ts is None:
                continue
            if getattr(ts, "tzinfo", None) is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if frame.name == "record":
                if first_record is None:
                    first_record = ts
                last_record = ts
            if frame.name == "event" and str(fields.get("event")) == "timer":
                events.append((ts, _event_type_name(fields.get("event_type"))))
    intervals: list[tuple[datetime, datetime]] = []
    start = None
    for ts, event_type in events:
        if event_type == "start":
            start = ts
        elif event_type in {"stop", "stop_all"} and start is not None:
            intervals.append((start, ts))
            start = None
    if start is not None and last_record is not None:
        intervals.append((start, last_record))
    if not intervals and first_record is not None and last_record is not None:
        intervals = [(first_record, last_record)]
    return intervals


def apply_elapsed_timer(framemeta) -> None:
    fit_path = _fit_path_from_argv()
    intervals = _parse_timer_intervals(fit_path) if fit_path else []
    if not intervals:
        first_dt = None
        for pts in framemeta.framelist:
            first_dt = framemeta.frames[pts].dt
            break
        if first_dt is None:
            return

        def wall_updater(entry):
            dt = entry.dt
            if dt is None:
                return None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            start = first_dt if first_dt.tzinfo else first_dt.replace(tzinfo=timezone.utc)
            seconds = max(0.0, (dt - start).total_seconds())
            return {"elapsed": units.Quantity(seconds, units.second)}

        framemeta.process(wall_updater)
        return

    def timer_seconds(dt: datetime) -> float:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        total = 0.0
        for start, stop in intervals:
            if dt <= start:
                break
            total += (min(dt, stop) - start).total_seconds()
        return max(0.0, total)

    def updater(entry):
        if entry.dt is None:
            return None
        return {"elapsed": units.Quantity(timer_seconds(entry.dt), units.second)}

    framemeta.process(updater)


def _load_weather_hours() -> list[tuple[datetime, float, float, float]]:
    path = os.environ.get("HUD_WEATHER_JSON")
    if not path or not Path(path).exists():
        return []
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    hours: list[tuple[datetime, float, float, float]] = []
    for row in payload.get("hours") or []:
        t = datetime.fromisoformat(row["t"])
        hours.append((t, float(row["temp"]), float(row["feels"]), float(row["rh"])))
    hours.sort(key=lambda item: item[0])
    return hours


def apply_weather(framemeta) -> None:
    hours = _load_weather_hours()
    if not hours:
        return

    def lookup(dt: datetime) -> tuple[float, float, float]:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        _stamp, temp, feels, rh = min(hours, key=lambda item: abs((item[0] - dt).total_seconds()))
        return temp, feels, rh

    def updater(entry):
        temp, feels, rh = lookup(entry.dt)
        return {
            "wx_temp": units.Quantity(temp, units.degC),
            "wx_feels": units.Quantity(feels, units.degC),
            "wx_rh": units.Quantity(rh, units.dimensionless),
        }

    framemeta.process(updater)


def _odo_km(entry) -> float | None:
    if entry.odo is None:
        return None
    try:
        return float(entry.odo.to(units.km).magnitude)
    except Exception:
        return None


def _max_odo_km(framemeta) -> float:
    total = 0.0
    for pts in framemeta.framelist:
        km = _odo_km(framemeta.frames[pts])
        if km is not None and km > total:
            total = km
    return total


def apply_shoe_odometer(framemeta) -> None:
    # 开跑前 = 跑完后累计 - 整场 FIT 总距离。
    # 不能用本段视频窗口的 max(odo)：那样每段都会在片尾顶到 -sk。
    raw_sk = os.environ.get("HUD_SHOE_TOTAL_KM_AFTER_RUN")
    if not raw_sk:
        return
    try:
        shoe_after = float(raw_sk)
    except ValueError:
        return
    raw_run = os.environ.get("HUD_SHOE_RUN_TOTAL_KM")
    run_total = None
    if raw_run:
        try:
            run_total = float(raw_run)
        except ValueError:
            run_total = None
    if run_total is None or run_total <= 0:
        full = getattr(framemeta, "full_route_meta", None) or framemeta
        run_total = _max_odo_km(full)
    shoe_before = max(0.0, shoe_after - run_total)

    def updater(entry):
        current = _odo_km(entry)
        if current is None:
            return None
        return {"shoe_odo": units.Quantity(shoe_before + current, units.km)}

    framemeta.process(updater)


def overlay_init(self, framemeta, *args, **kwargs):
    apply_weather(framemeta)
    apply_shoe_odometer(framemeta)
    apply_elapsed_timer(framemeta)
    _orig_overlay_init(self, framemeta, *args, **kwargs)


def quantity_formatter_for(format_string, dp):
    if format_string == "pace_quote":
        return lambda q: "{:d}′{:02d}″".format(*divmod(math.ceil(60.0 * q.m), 60))
    if format_string == "hms":
        def _hms(q):
            secs = int(max(0, round(float(q.m))))
            hours, rem = divmod(secs, 3600)
            minutes, seconds = divmod(rem, 60)
            return f"{hours}:{minutes:02d}:{seconds:02d}"

        return _hms
    return _orig_formatter(format_string, dp)


def gopro_dashboard_arguments(args=None):
    # gopro-overlay 禁止 --generate overlay 搭配 --use-fit-only。
    # 本工作流必须用 --use-fit-only 对齐视频 mtime，所以先拿掉 generate 让校验通过，再改回 overlay。
    argv = list(sys.argv[1:] if args is None else args)
    want_overlay = False
    filtered: list[str] = []
    skip_next = False
    drop_value_flags = {
        "--shoe-name",
        "--shoe-total-km-after-run",
        "-sn",
        "-sk",
    }
    for i, token in enumerate(argv):
        if skip_next:
            skip_next = False
            continue
        if token == "--generate" and i + 1 < len(argv) and argv[i + 1] == "overlay":
            want_overlay = True
            skip_next = True
            continue
        if token.startswith("--generate=") and token.split("=", 1)[1] == "overlay":
            want_overlay = True
            continue
        # render_running_hud 会透传鞋参数；真值走环境变量 / 已解析 XML，不进 stock CLI
        if token in drop_value_flags:
            skip_next = True
            continue
        if any(token.startswith(f"{flag}=") for flag in drop_value_flags):
            continue
        filtered.append(token)
    parsed = _orig_arguments(filtered)
    if want_overlay:
        parsed.generate = "overlay"
    return parsed


# PIL 折线锯齿重：3 倍绘制再缩小，接头用 curve。
_ROUTE_SCALE = 3


def _draw_location_marker(draw, position, size: int = 12, heading_rad: float | None = None) -> None:
    # 导航三角箭头：白瓷填充、褐边；尖端朝行进方向。loc-size≈半长。
    # heading_rad：屏幕坐标，0=向上（由 dx,dy 用 atan2(dx,-dy)）。
    x, y = position
    if heading_rad is None:
        heading_rad = 0.0
    tip_len = size * 1.55
    half_w = size * 0.95
    back = size * 0.55
    cos_a = math.cos(heading_rad)
    sin_a = math.sin(heading_rad)

    def rot(lx: float, ly: float):
        sx = x + lx * cos_a + ly * sin_a
        sy = y + lx * sin_a - ly * cos_a
        return (sx, sy)

    tip = rot(0, tip_len)
    bl = rot(-half_w, -back)
    br = rot(half_w, -back)
    bm = rot(0, -back * 0.35)
    outline_w = 3 if size >= 11 else 2
    draw.polygon([tip, br, bm, bl], fill=(255, 255, 255, 255), outline=(42, 26, 16, 255))
    draw.line([tip, br, bm, bl, tip], fill=(42, 26, 16, 255), width=outline_w, joint="curve")


def _outline_draw(self, draw, points):
    if len(points) < 2:
        return
    line_kw = {"joint": "curve"}
    if self.outline_width > 0:
        draw.line(points, fill=self.outline, width=self.fill_width, **line_kw)
    inner = max(1, self.fill_width - self.outline_width)
    draw.line(points, fill=self.fill, width=inner, **line_kw)


_REMAINING_FILL = (150, 150, 150, 210)
_REMAINING_OUTLINE = (70, 70, 70, 200)


def _current_route_progress(widget) -> float | None:
    entry_fn = getattr(widget, "_hud_entry", None)
    if not callable(entry_fn):
        return None
    entry = entry_fn()
    if entry is None:
        return None
    return progress_from_entry(entry)


def _route_heading_rad(locs, idx: int) -> float:
    """地图朝向：用经纬度算方位角（0=北=屏上），向前/向后找有位移的点，避免像素重合导致朝上死默认。"""
    n = len(locs)
    if n < 2:
        return 0.0

    def bearing(i0: int, i1: int) -> float | None:
        dlon = locs[i1].lon - locs[i0].lon
        dlat = locs[i1].lat - locs[i0].lat
        if abs(dlon) + abs(dlat) < 1e-9:
            return None
        # scale(): +lon→+x, +lat→-y(上)；atan2(dlon, dlat) 即屏上 0=上
        return math.atan2(dlon, dlat)

    for span in range(1, min(80, n)):
        if idx + span < n:
            b = bearing(idx, idx + span)
            if b is not None:
                return b
        if idx - span >= 0:
            b = bearing(idx - span, idx)
            if b is not None:
                return b
    return 0.0


def _circuit_draw(self, image, draw):
    # 灰=全程底/未跑；沙色=已跑；三角=当前位置朝向。
    # 已跑按采样时间截前缀。套圈/折返时当前位置会靠到另一段，
    # 全路线最近邻会把还没跑的那段涂成沙色，下一帧再弹回来。
    if getattr(self, "_hud_route_ready", False) is False:
        journey = Journey()
        samples: list = []

        def collect(item):
            if item.gpsfix not in GPS_FIXED_VALUES or item.point is None:
                return None
            if self.privacy_zone.encloses(item.point):
                return None
            samples.append(item)
            return None

        self.framemeta.process(journey.accept)
        self.framemeta.process(collect)
        self.bbox = journey.bounding_box
        self.size = self.bbox.size() * 1.1

        locs = [sample.point for sample in samples]
        progress = [progress_from_entry(sample) for sample in samples]
        self._hud_route_locs = locs
        self._hud_route_progress = progress
        self._hud_route_progress_ok = bool(progress) and all(value is not None for value in progress)

        orig_dim = self.dimensions
        orig_fill = self.outline.fill_width
        orig_out = self.outline.outline_width
        sand_fill = self.outline.fill
        sand_outline = self.outline.outline

        self.dimensions = Dimension(orig_dim.x * _ROUTE_SCALE, orig_dim.y * _ROUTE_SCALE)
        self.outline.fill_width = orig_fill * _ROUTE_SCALE
        self.outline.outline_width = orig_out * _ROUTE_SCALE
        points_hi = [self.scale(p) for p in locs]
        self._hud_points_hi = points_hi

        self.outline.fill = _REMAINING_FILL
        self.outline.outline = _REMAINING_OUTLINE
        hi = Image.new("RGBA", self.dimensions.tuple(), (0, 0, 0, 0))
        hi_draw = ImageDraw.Draw(hi)
        if len(points_hi) >= 2:
            self.outline.draw(hi_draw, rdp(points_hi, 1))
        self.image = hi.resize(orig_dim.tuple(), Image.Resampling.LANCZOS)

        self.outline.fill = sand_fill
        self.outline.outline = sand_outline
        self.dimensions = orig_dim
        self.outline.fill_width = orig_fill
        self.outline.outline_width = orig_out
        self._hud_points = [self.scale(p) for p in locs]
        self._hud_route_ready = True

    location = self.location()
    frame = self.image.copy()
    frame_draw = ImageDraw.Draw(frame)
    locs = getattr(self, "_hud_route_locs", [])
    pts = getattr(self, "_hud_points", [])
    if locs and pts and not self.privacy_zone.encloses(location):
        progress = self._hud_route_progress if getattr(self, "_hud_route_progress_ok", False) else None
        idx = completed_route_index(locs, progress, location, _current_route_progress(self))
        done = pts[: max(1, idx + 1)]
        if len(done) >= 2:
            line_kw = {"joint": "curve"}
            if self.outline.outline_width > 0:
                frame_draw.line(done, fill=self.outline.outline, width=self.outline.fill_width, **line_kw)
            inner = max(1, self.outline.fill_width - self.outline.outline_width)
            frame_draw.line(done, fill=self.outline.fill, width=inner, **line_kw)
        heading = _route_heading_rad(locs, idx)
        _draw_location_marker(
            frame_draw,
            self.scale(location),
            getattr(self, "_hud_marker_size", 12),
            heading_rad=heading,
        )
    image.alpha_composite(frame, (0, 0))


class _CircleKnobBar:
    """进度条末端画实心圆，而不是 Bar 自带的 5% 高亮方头。"""

    def __init__(self, bar, diameter: int, fill, outline):
        self.bar = bar
        self.diameter = diameter
        self.fill = fill
        self.outline = outline

    def draw(self, image, draw):
        self.bar.draw(image, draw)
        cx = self.bar.x_coord(self.bar.reading())
        cy = self.bar.size.y / 2
        radius = self.diameter / 2
        draw.ellipse(
            [(cx - radius, cy - radius), (cx + radius, cy + radius)],
            fill=self.fill,
            outline=self.outline,
            width=2,
        )


_orig_create_bar = lx.Widgets.create_bar
_orig_create_circuit_map = lx.Widgets.create_circuit_map


def create_bar(self, element, entry, **kwargs):
    knob = element.attrib.pop("knob", None)
    knob_size = element.attrib.pop("knob-size", None)
    try:
        bar = _orig_create_bar(self, element, entry, **kwargs)
    finally:
        if knob is not None:
            element.attrib["knob"] = knob
        if knob_size is not None:
            element.attrib["knob-size"] = knob_size
    if knob != "circle":
        return bar
    diameter = int(knob_size) if knob_size else 18
    return _CircleKnobBar(bar, diameter, (255, 255, 255, 255), (42, 26, 16, 255))


def create_circuit_map(self, element, entry, **kwargs):
    raw = element.attrib.pop("loc-size", None)
    try:
        widget = _orig_create_circuit_map(self, element, entry, **kwargs)
    finally:
        if raw is not None:
            element.attrib["loc-size"] = raw
    widget._hud_marker_size = int(raw) if raw else 12
    # entry() 是当前帧。路线前缀用它的时间，不用这一帧经纬度去全路线最近点。
    widget._hud_entry = entry
    return widget


lx.Widgets.create_bar = create_bar
lx.Widgets.create_circuit_map = create_circuit_map
lx.Widgets.create_text = create_text
lx.Widgets.create_metric = create_metric
lx.quantity_formatter_for = quantity_formatter_for
lx.metric_accessor_from = metric_accessor_from
go_args.gopro_dashboard_arguments = gopro_dashboard_arguments
go_font.load_font = load_font
Overlay.__init__ = overlay_init
map_widgets.OutLine.draw = _outline_draw
map_widgets.Circuit.draw = _circuit_draw

class _HudFrameWriter:
    """画帧时写进当前窗口的 ffmpeg。每个窗口单独起进程，PTS 从 0 起。"""

    def __init__(self, batch: "_HudBatchWriter"):
        self._batch = batch

    def write(self, data):
        stdin = self._batch._stdin
        if stdin is None:
            raise SystemExit("HUD frame was drawn before the window ffmpeg started")
        return stdin.write(data)

    def flush(self):
        stdin = self._batch._stdin
        if stdin is not None:
            stdin.flush()


class _HudBatchWriter:
    """同一条原片的多个窗口共用已经加载的 FIT。每段自己的 mov 单独封装。"""

    def __init__(self, overlay_cls, original_generate):
        self._overlay_cls = overlay_cls
        self._original_generate = original_generate
        self.rendering = False
        self._cm = None
        self._stdin = None
        self._template = None
        self.proxy = _HudFrameWriter(self)

    def bind(self, overlay_ffmpeg) -> None:
        self._template = overlay_ffmpeg

    def open(self, output: str) -> None:
        # 新的 rawvideo ffmpeg，帧从这一窗的第一张画起。确认导出用 -ss 在 -i 前
        # 切开的原片，可以直接叠这层从 0 起的透明层。
        self.close()
        template = self._template
        if template is None:
            raise SystemExit("HUD batch ffmpeg is not ready")
        dest = Path(output)
        dest.parent.mkdir(parents=True, exist_ok=True)
        print(f"HUD window -> {dest}", flush=True)
        overlay = self._overlay_cls(
            ffmpeg=template.exe,
            output=dest,
            options=template.options,
            overlay_size=template.overlay_size,
            execution=template.execution,
            creation_time=template.creation_time,
        )
        cm = self._original_generate.__get__(overlay, self._overlay_cls)()
        stdin = cm.__enter__()
        self._cm = cm
        self._stdin = stdin

    def close(self) -> None:
        cm = self._cm
        self._cm = None
        self._stdin = None
        if cm is not None:
            cm.__exit__(None, None, None)


def _take_hud_windows(argv: list[str]) -> tuple[list[str], str | None]:
    """--hud-windows 是本仓库加的，gopro-dashboard 不认识，先拿掉。"""
    path = None
    kept: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--hud-windows" and index + 1 < len(argv):
            path = argv[index + 1]
            index += 2
            continue
        kept.append(token)
        index += 1
    return kept, path


def _load_hud_windows(path: str) -> list[dict]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"HUD windows file: {exc}") from exc
    rows = payload.get("windows") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise SystemExit(f"HUD windows file is empty: {path}")
    windows = []
    outputs: list[str] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("output"):
            raise SystemExit(f"HUD window is missing output: {row!r}")
        start = row.get("start")
        end = row.get("end")
        if (start is None) != (end is None):
            raise SystemExit("HUD window needs both start and end, or neither")
        if start is not None and float(end) <= float(start):
            raise SystemExit(f"HUD range is empty: {start}..{end}")
        output = str(row["output"])
        outputs.append(output)
        windows.append(
            {
                "start": None if start is None else float(start),
                "end": None if end is None else float(end),
                "output": output,
            }
        )
    if len(outputs) != len(set(outputs)):
        raise SystemExit("HUD windows share an output path")
    return windows


def _install_batched_windows(windows: list[dict]) -> None:
    """一个进程加载一次 FIT/模板，再按窗口逐段写 alpha。不把多段拼成一个文件。"""
    from gopro_overlay.ffmpeg_overlay import FFMPEGOverlay
    from gopro_overlay.framemeta import FrameMeta
    from gopro_overlay.timeunits import timeunits

    ctl = _HudBatchWriter(FFMPEGOverlay, FFMPEGOverlay.generate)
    original = FrameMeta.stepper

    class _BatchStepper:
        def __init__(self, inner):
            self._inner = inner

        def _ticks(self, window: dict):
            start = window["start"]
            end = window["end"]
            if start is None or end is None:
                yield from self._inner.steps()
                return
            from hud_window import iter_kept_ticks

            try:
                yield from iter_kept_ticks(
                    self._inner.steps(),
                    timeunits(seconds=float(start)),
                    timeunits(seconds=float(end)),
                )
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc

        def _iter(self, *, draw: bool):
            for window in windows:
                opened = False
                try:
                    if draw and ctl.rendering:
                        ctl.open(window["output"])
                        opened = True
                    yield from self._ticks(window)
                finally:
                    if opened:
                        ctl.close()

        def steps(self):
            # 数帧时 draw=False，避免把 ffmpeg 提前打开。短窗补起点和单窗 stepper 同一套。
            yield from self._iter(draw=True)

        def __len__(self):
            return sum(1 for _ in self._iter(draw=False))

    def stepper(self, step):
        return _BatchStepper(original(self, step))

    @contextlib.contextmanager
    def generate(self):
        ctl.bind(self)
        ctl.rendering = True
        try:
            yield ctl.proxy
        finally:
            ctl.rendering = False
            ctl.close()

    FrameMeta.stepper = stepper
    FFMPEGOverlay.generate = generate


def _take_hud_range(argv: list[str]) -> tuple[list[str], str | None, str | None]:
    """--hud-start/--hud-end 是本仓库加的，gopro-dashboard 不认识，先拿掉。"""
    start = end = None
    kept: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--hud-start" and index + 1 < len(argv):
            start = argv[index + 1]
            index += 2
            continue
        if token == "--hud-end" and index + 1 < len(argv):
            end = argv[index + 1]
            index += 2
            continue
        kept.append(token)
        index += 1
    return kept, start, end


def _install_hud_range_window(start_s: str, end_s: str) -> None:
    """只把原片时钟上 [start, end) 的帧画进透明层。时间轴仍是整条原片，FIT 不用改。"""
    from gopro_overlay.framemeta import FrameMeta
    from gopro_overlay.timeunits import timeunits

    if float(end_s) <= float(start_s):
        raise SystemExit(f"HUD range is empty: {start_s}..{end_s}")
    start_t = timeunits(seconds=float(start_s))
    end_t = timeunits(seconds=float(end_s))
    original = FrameMeta.stepper

    class _RangedStepper:
        def __init__(self, inner):
            self._inner = inner

        def steps(self):
            # 和 render_running_hud.kept_source_steps 同一套窗口。短于 0.1 秒、
            # 落在两个取样点之间时补上起点，避免整段渲染退出。
            from hud_window import iter_kept_ticks

            try:
                yield from iter_kept_ticks(self._inner.steps(), start_t, end_t)
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc

        def __len__(self):
            # 内层 steps() 每次调用都重新从头生成，多走一遍只数帧数，不会把渲染吃掉。
            return sum(1 for _ in self.steps())

    def stepper(self, step):
        return _RangedStepper(original(self, step))

    FrameMeta.stepper = stepper


def _take_clock_offset(argv: list[str]) -> tuple[list[str], float]:
    """--clock-offset（秒，FIT_time - camera_clock）由本仓库注入，先拿掉再交给 gopro-dashboard。"""
    raw: str | None = None
    kept: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--clock-offset" and index + 1 < len(argv):
            raw = argv[index + 1]
            index += 2
            continue
        if token.startswith("--clock-offset="):
            raw = token.split("=", 1)[1]
            index += 1
            continue
        kept.append(token)
        index += 1
    if raw is None:
        raw = os.environ.get("HUD_CLOCK_OFFSET_S") or None
    if raw is None:
        return kept, 0.0
    try:
        value = float(raw)
    except ValueError as exc:
        raise SystemExit(f"invalid --clock-offset: {raw}") from exc
    if not math.isfinite(value):
        raise SystemExit(f"invalid --clock-offset: {raw}")
    return kept, value


def _install_clock_offset(offset_s: float) -> None:
    """把视频文件时间往 FIT GPS 时间平移 offset_s 秒（正数=相机慢，补齐滞后）。"""
    from gopro_overlay.ffmpeg_gopro import FFMPEGGoPro
    from gopro_overlay.ffmpeg_gopro import FileStat

    delta = timedelta(seconds=float(offset_s))
    original = FFMPEGGoPro.find_recording

    def shifted_find_recording(self, filepath, stat=os.stat):
        rec = original(self, filepath, stat=stat)
        f = rec.file
        shifted = FileStat(
            length=f.length,
            mtime=f.mtime + delta,
            ctime=f.ctime + delta,
            atime=f.atime + delta,
        )
        print(f"HUD clock_offset_s={offset_s:+.3f}s (shifted {Path(filepath).name} timestamps)", flush=True)
        return dataclasses.replace(rec, file=shifted)

    FFMPEGGoPro.find_recording = shifted_find_recording


_argv, _clock_offset_s = _take_clock_offset(sys.argv[1:])
if abs(_clock_offset_s) > 1e-6:
    _install_clock_offset(_clock_offset_s)
_argv, _windows_path = _take_hud_windows(_argv)
_argv, _range_start, _range_end = _take_hud_range(_argv)
if _windows_path:
    # 批量窗口自己切换 stepper。不要再套一层单窗过滤，否则每段都会被收成同一个区间。
    _install_batched_windows(_load_hud_windows(_windows_path))
else:
    if _range_start is None:
        _range_start = os.environ.get("HUD_RANGE_START") or None
    if _range_end is None:
        _range_end = os.environ.get("HUD_RANGE_END") or None
    if (_range_start is None) != (_range_end is None):
        raise SystemExit("HUD range needs both --hud-start and --hud-end")
    if _range_start is not None and _range_end is not None:
        _install_hud_range_window(_range_start, _range_end)

def _resolve_gopro_dashboard() -> Path:
    candidates: list[Path] = [Path(sys.executable).parent / "gopro-dashboard.py"]
    ve = os.environ.get("VIRTUAL_ENV")
    if ve:
        candidates.append(Path(ve) / "bin" / "gopro-dashboard.py")
    repo_root = Path(__file__).resolve().parent.parent.parent
    candidates.append(repo_root / ".venv" / "bin" / "gopro-dashboard.py")
    try:
        raw = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if raw and Path(raw).name == ".git":
            candidates.append(Path(raw).parent / ".venv" / "bin" / "gopro-dashboard.py")
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        pass
    on_path = shutil.which("gopro-dashboard.py")
    if on_path:
        candidates.append(Path(on_path))
    for cand in candidates:
        if cand.exists():
            return cand
    raise SystemExit(
        "Missing gopro-dashboard.py; run with the Python inside your gopro-overlay venv."
    )


dashboard = _resolve_gopro_dashboard()
sys.argv = [str(dashboard), *_argv]
runpy.run_path(str(dashboard), run_name="__main__")
