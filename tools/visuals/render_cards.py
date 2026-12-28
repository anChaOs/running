#!/usr/bin/env python3
"""破三实验室「暖墨沙」多模板动效信息卡片渲染与入表工具。

支持 4 套统一暖墨沙视觉语言的声明式模板（每张卡用 template 切换，默认 list）：
  - list     : 渐进知识拆解卡（rows[] 主标题+副标题逐行展开）
  - compare  : 双列对比卡（left / right 两栏对比，如吃胶 vs 不吃胶、肌糖原 vs 血糖）
  - callout  : 数据结论强调条（大字反常数字 metric + unit + 结论 headline + 可选来源 note）
  - interval : 间歇课表三态进度卡（steps[] + active_idx 自动呈现已完成/当前高亮/未开始三态与目标配速）

内置安全区硬校验（避开左列 HUD、左上地图、顶轨与底部字幕）、文本超宽提醒、
静态预览拼图（preview/cards-preview.jpg）与短入场透明 .mov（qtrle + hold_last + --register）。

JSON 规格速查（<media-dir>/overlays/cards.json，顶层可写 total_categories / card_x / card_y / card_w）：
  公共字段：stem, template("list"|"compare"|"callout"|"interval"), start_s, end_s, badge?, accent?, card_x?, card_y?, card_w?, sfx?(bool)
  - list     : title, cat_idx?, rows: [{title, sub?}]
  - compare  : title, left: {label, accent?, points: [str|{title, sub?}]}, right: {...}
  - callout  : metric, unit?, headline, note?
  - interval : title, subtitle?, style?("bars"|"list"), hero?, phase?, pill_unit?, active_idx?,
               steps: [{label, target?, actual?, phase?, hr?, detail?, ratio?, accent?, state?("done"|"active"|"todo")}]
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

TOOLS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS_DIR))

import media_layout  # noqa: E402
import program_edl as edl  # noqa: E402
from export_spec import FINAL_SPEC  # noqa: E402

W = FINAL_SPEC.timeline.width
H = FINAL_SPEC.timeline.height
FPS = FINAL_SPEC.timeline.fps
FONT_PATH = TOOLS_DIR / "hud/fonts/SourceHanSansSC-Heavy.otf"

SAFE_MIN_X = 320
MAP_SAFE_MAX_X = 420
MAP_SAFE_MAX_Y = 420
SAFE_MAX_X = 1880
SAFE_MIN_Y = 130
SAFE_MAX_BOTTOM = 890

DEFAULT_CARD_W = 540
DEFAULT_CARD_X = 1080
DEFAULT_CARD_Y = 330
CARD_R = 26

TEMPLATE_DEFAULTS: dict[str, tuple[int, int, int]] = {
    "list": (1080, 330, 540),
    "compare": (1040, 300, 640),
    "callout": (1080, 360, 560),
    "interval": (1080, 250, 540),
}
SUPPORTED_TEMPLATES = frozenset(TEMPLATE_DEFAULTS)

PANEL_BG = (77, 49, 30)       # #4D311E
PILL_BG = (112, 78, 52)       # #704E34
ROW_BG = (93, 62, 39)
ROW_ACTIVE_BG = (122, 84, 52)
TRACK_TODO_BG = (58, 36, 22)
SAND_LIGHT = (246, 239, 228)  # #F6EFE4
SAND_MID = (232, 201, 164)    # #E8C9A4
SAND_DIM = (182, 154, 126)
WHITE = (255, 255, 255)
DARK_INK = (38, 22, 12)
DEFAULT_ACCENT = (232, 196, 142)
COMPARE_LEFT_ACCENT = (154, 214, 152)
COMPARE_RIGHT_ACCENT = (240, 156, 124)
DONE_ACCENT = (164, 212, 160)
DONE_GREEN = (118, 198, 146)
DONE_CHECK = (30, 52, 36)
DONE_PACE_COL = (214, 244, 222)
EMPTY_FILL = (42, 26, 17)
EMPTY_STROKE = (150, 122, 98)

HEADER_H = 112
ROW_H = 70
ROW_GAP = 12
BOTTOM_PAD = 24
INTERVAL_MAX_VISIBLE = 6

_FONT_CACHE: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}
_PROBE_DRAW = ImageDraw.Draw(Image.new("RGBA", (16, 16)))


def get_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if size not in _FONT_CACHE:
        if FONT_PATH.is_file():
            _FONT_CACHE[size] = ImageFont.truetype(str(FONT_PATH), size)
        else:
            _FONT_CACHE[size] = ImageFont.load_default()
    return _FONT_CACHE[size]


def clamp01(t: float) -> float:
    return max(0.0, min(1.0, t))


def ease_out_cubic(t: float) -> float:
    t = clamp01(t)
    return 1.0 - (1.0 - t) ** 3


def ease_in_cubic(t: float) -> float:
    t = clamp01(t)
    return t ** 3


def rgba(rgb: tuple[int, int, int], alpha_float: float) -> tuple[int, int, int, int]:
    return (rgb[0], rgb[1], rgb[2], max(0, min(255, int(round(alpha_float * 255)))))


def _rgb(raw: object, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        return (int(raw[0]), int(raw[1]), int(raw[2]))
    return fallback


def _text_w(text: str, size: int) -> int:
    if not text:
        return 0
    bb = _PROBE_DRAW.textbbox((0, 0), text, font=get_font(size))
    return int(bb[2] - bb[0])


def _wrap_lines(text: str, size: int, max_w: int, max_lines: int = 3) -> list[str]:
    """按像素宽折行，适配中英混排，超出 max_lines 时末行省略号截断。"""
    s = str(text or "").strip()
    if not s:
        return []
    lines: list[str] = []
    cur = ""
    for ch in s:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        cand = cur + ch
        if cur and _text_w(cand, size) > max_w:
            lines.append(cur)
            cur = ch.lstrip()
        else:
            cur = cand
    if cur:
        lines.append(cur)
    if len(lines) <= max_lines:
        return lines
    trimmed = lines[:max_lines]
    last = trimmed[-1]
    while last and _text_w(last + "…", size) > max_w:
        last = last[:-1]
    trimmed[-1] = (last + "…") if last else "…"
    return trimmed


def card_template(card_spec: dict) -> str:
    tpl = str(card_spec.get("template") or "list").strip().lower()
    if tpl not in SUPPORTED_TEMPLATES:
        raise ValueError(f"unsupported card template: {tpl!r} (expected one of {sorted(SUPPORTED_TEMPLATES)})")
    return tpl


def resolve_card_box(
    card_spec: dict,
    *,
    top_x: int | None = None,
    top_y: int | None = None,
    top_w: int | None = None,
) -> tuple[int, int, int]:
    tpl = card_template(card_spec)
    dx, dy, dw = TEMPLATE_DEFAULTS[tpl]
    cx = int(card_spec["card_x"]) if card_spec.get("card_x") is not None else (dx if top_x is None else int(top_x))
    cy = int(card_spec["card_y"]) if card_spec.get("card_y") is not None else (dy if top_y is None else int(top_y))
    cw = int(card_spec["card_w"]) if card_spec.get("card_w") is not None else (dw if top_w is None else int(top_w))
    return cx, cy, cw


def _normalize_compare_points(raw_points: object) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in list(raw_points or []):
        if isinstance(item, dict):
            out.append({"title": str(item.get("title") or ""), "sub": str(item.get("sub") or "")})
        else:
            out.append({"title": str(item), "sub": ""})
    return out


_DIST_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(km|k|m|min|分钟|公里|米)?\s*$", re.IGNORECASE)
_PACE_VAL_RE = re.compile(r"^\s*[2-9]['’]\d{2}")


def _truncate_text(text: str, size: int, max_w: int) -> str:
    s = str(text or "").strip()
    if not s or max_w <= 0:
        return ""
    if _text_w(s, size) <= max_w:
        return s
    cur = s
    while cur and _text_w(cur + "…", size) > max_w:
        cur = cur[:-1]
    return (cur + "…") if cur else "…"


def _contrast_text(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    lum = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]
    return DARK_INK if lum > 172 else WHITE


def _parse_step_magnitude(label: str) -> tuple[str, float] | None:
    """解析 (量纲类型, 数值)，仅接受正值；避免距离与时长混比或 0 值画满宽。"""
    m = _DIST_RE.match(label)
    if not m:
        return None
    val = float(m.group(1))
    if val <= 0:
        return None
    unit = (m.group(2) or "").lower()
    if unit in {"km", "k", "公里"}:
        return ("dist", val * 1000.0)
    if unit in {"m", "米"}:
        return ("dist", val)
    if unit in {"min", "分钟"}:
        return ("time", val * 60.0)
    return ("raw", val)


def _split_hero_label(label: str) -> tuple[str, str]:
    m = _DIST_RE.match(label)
    if not m:
        return label.strip(), ""
    num = m.group(1)
    unit = (m.group(2) or "").strip()
    unit_norm = {"k": "km", "K": "km", "公里": "km", "米": "m"}.get(unit, unit.lower())
    return num, unit_norm


def _normalize_interval_steps(card_spec: dict) -> list[dict[str, object]]:
    raw_steps = list(card_spec.get("steps") or [])
    active_idx = card_spec.get("active_idx")
    out: list[dict[str, object]] = []
    for idx, step in enumerate(raw_steps):
        if isinstance(step, dict):
            state = str(step.get("state") or "").strip().lower()
            label = str(step.get("label") or f"第{idx + 1}组")
            target = str(step.get("target") or "")
            detail = str(step.get("detail") or "")
            actual = str(step.get("actual") or "")
            phase = str(step.get("phase") or "")
            hr = str(step.get("hr") or "")
            ratio = step.get("ratio")
            accent = step.get("accent")
        else:
            state = ""
            label = str(step)
            target = ""
            detail = ""
            actual = ""
            phase = ""
            hr = ""
            ratio = None
            accent = None
        if state not in {"done", "active", "todo"}:
            if active_idx is None:
                state = "todo"
            elif idx < int(active_idx):
                state = "done"
            elif idx == int(active_idx):
                state = "active"
            else:
                state = "todo"
        out.append(
            {
                "label": label,
                "target": target,
                "detail": detail,
                "actual": actual,
                "phase": phase,
                "hr": hr,
                "ratio": float(ratio) if ratio is not None else None,
                "accent": accent,
                "state": state,
            }
        )
    # 推导相对条宽比例：显式 ratio > 同量纲 label 距离/时长推算 > 默认全等宽 1.0
    parsed_mags = [_parse_step_magnitude(str(s["label"])) for s in out]
    same_kind = (
        bool(parsed_mags)
        and all(pm is not None for pm in parsed_mags)
        and len({pm[0] for pm in parsed_mags if pm is not None}) == 1
    )
    max_mag = max((pm[1] for pm in parsed_mags if pm is not None), default=None) if same_kind else None
    for step, pm in zip(out, parsed_mags):
        if step["ratio"] is not None:
            step["ratio"] = max(0.15, min(1.0, float(step["ratio"])))
        elif max_mag and pm is not None:
            step["ratio"] = max(0.18, min(1.0, pm[1] / max_mag))
        else:
            step["ratio"] = 1.0
    return out


def _interval_uses_bars(card_spec: dict, steps: list[dict[str, object]]) -> bool:
    if not steps:
        return False
    style = str(card_spec.get("style") or "").strip().lower()
    if style == "list":
        return False
    if style == "bars":
        return len(steps) <= INTERVAL_MAX_VISIBLE
    return len(steps) <= INTERVAL_MAX_VISIBLE


def _interval_focus_step(steps: list[dict[str, object]]) -> tuple[int | None, bool]:
    """返回 (焦点组索引, 是否全部完成)。全部 todo 时返回 (None, False)。"""
    if not steps:
        return None, False
    active = next((i for i, s in enumerate(steps) if s["state"] == "active"), None)
    if active is not None:
        return active, False
    all_done = all(s["state"] == "done" for s in steps)
    if all_done:
        return len(steps) - 1, True
    done_indices = [i for i, s in enumerate(steps) if s["state"] == "done"]
    if done_indices:
        return done_indices[-1], False
    return None, False


def _interval_pill_content(card_spec: dict, focus: dict[str, object] | None, all_done: bool) -> tuple[str, str]:
    if focus is None:
        return "", ""
    if all_done and focus["actual"]:
        return "实跑均配", str(focus["actual"])
    if focus["target"]:
        return "目标配速", str(focus["target"])
    if focus["actual"]:
        return "实跑均配", str(focus["actual"])
    return "", ""


def _visible_interval_indices(steps: list[dict[str, object]]) -> list[int]:
    n = len(steps)
    if n <= INTERVAL_MAX_VISIBLE:
        return list(range(n))
    active = next((i for i, s in enumerate(steps) if s["state"] == "active"), None)
    if active is None:
        done_count = sum(1 for s in steps if s["state"] == "done")
        center = min(n - 1, max(0, done_count - 1))
    else:
        center = active
    half = INTERVAL_MAX_VISIBLE // 2
    start = max(0, min(n - INTERVAL_MAX_VISIBLE, center - half + 1))
    return list(range(start, start + INTERVAL_MAX_VISIBLE))


def card_height(row_count: int, reveal_p: float = 1.0) -> int:
    if row_count <= 0:
        return HEADER_H + BOTTOM_PAD
    prev = row_count - 1
    current_alloc = int(round((ROW_H + (ROW_GAP if prev > 0 else 0)) * reveal_p))
    return HEADER_H + prev * (ROW_H + ROW_GAP) - (ROW_GAP if prev > 0 else 0) + current_alloc + BOTTOM_PAD


def _compare_col_height(points: list[dict[str, str]], col_inner_w: int) -> int:
    h = 56  # col accent bar + label + divider
    for pt in points:
        title_lines = _wrap_lines(pt["title"], 16, col_inner_w - 22, max_lines=2) or [""]
        h += len(title_lines) * 23
        if pt["sub"]:
            sub_lines = _wrap_lines(pt["sub"], 13, col_inner_w - 22, max_lines=2)
            h += len(sub_lines) * 18 + 2
        h += 12
    return max(96, h + 18)


def card_spec_height(card_spec: dict, card_w: int = DEFAULT_CARD_W, reveal_p: float = 1.0) -> int:
    tpl = card_template(card_spec)
    if tpl == "list":
        return card_height(len(card_spec.get("rows") or []), reveal_p=reveal_p)
    if tpl == "compare":
        left = _normalize_compare_points((card_spec.get("left") or {}).get("points"))
        right = _normalize_compare_points((card_spec.get("right") or {}).get("points"))
        col_w = (card_w - 52 - 16) // 2
        col_h = max(_compare_col_height(left, col_w - 28), _compare_col_height(right, col_w - 28))
        return 102 + col_h + BOTTOM_PAD
    if tpl == "callout":
        headline_lines = _wrap_lines(str(card_spec.get("headline") or ""), 22, card_w - 76, max_lines=3)
        note_lines = _wrap_lines(str(card_spec.get("note") or ""), 14, card_w - 76, max_lines=2)
        h = 108  # metric row + divider
        if headline_lines:
            h += len(headline_lines) * 32 + 12
        if note_lines:
            h += len(note_lines) * 21 + 8
        return h + BOTTOM_PAD
    # interval
    steps = _normalize_interval_steps(card_spec)
    if _interval_uses_bars(card_spec, steps):
        focus_idx, all_done = _interval_focus_step(steps)
        focus = steps[focus_idx] if focus_idx is not None else None
        _plbl, pval = _interval_pill_content(card_spec, focus, all_done)
        h = 62  # header row
        if focus is not None:
            h += 92  # hero row
        if pval:
            h += 68  # target/actual pace pill
        h += len(steps) * 34 + 26
        return h
    vis = _visible_interval_indices(steps)
    subtitle = str(card_spec.get("subtitle") or "")
    header_h = 106 if subtitle else 86
    bar_h = (54 if len(steps) <= 6 else 30) if steps else 0
    rows_h = 0
    for idx in vis:
        st = steps[idx]
        is_active_detail = st["state"] == "active" and bool(st["detail"])
        rows_h += (66 if is_active_detail else 44) + 8
    if len(vis) < len(steps):
        rows_h += 24
    return header_h + bar_h + rows_h + BOTTOM_PAD


def validate_safe_zone(
    card_x: int,
    card_y: int,
    card_w: int,
    row_count: int = 0,
    *,
    height: int | None = None,
) -> list[str]:
    """校验卡片是否落在 HUD / 地图 / 顶轨 / 底部字幕安全区内，返回问题列表。"""
    problems: list[str] = []
    h = card_height(row_count, reveal_p=1.0) if height is None else int(height)
    if card_x < SAFE_MIN_X:
        problems.append(f"card_x={card_x} < {SAFE_MIN_X}（会侵入左列 HUD 区）")
    if card_x < MAP_SAFE_MAX_X and card_y < MAP_SAFE_MAX_Y:
        problems.append(f"card ({card_x},{card_y}) 侵入左上地图区（x<{MAP_SAFE_MAX_X} 且 y<{MAP_SAFE_MAX_Y}）")
    if card_x + card_w > SAFE_MAX_X:
        problems.append(f"card right={card_x + card_w} > {SAFE_MAX_X}（贴近右缘）")
    if card_y < SAFE_MIN_Y:
        problems.append(f"card_y={card_y} < {SAFE_MIN_Y}（会压到顶部进度条）")
    if card_y + h > SAFE_MAX_BOTTOM:
        problems.append(f"card bottom={card_y + h} > {SAFE_MAX_BOTTOM}（会压到底部字幕带，请减少内容或上移 card_y）")
    return problems


def validate_card_safe_zone(card_spec: dict, card_x: int, card_y: int, card_w: int) -> list[str]:
    tpl = card_template(card_spec)
    is_bars = tpl == "interval" and _interval_uses_bars(card_spec, _normalize_interval_steps(card_spec))
    min_w = 420 if (tpl == "compare" or is_bars) else 320
    problems: list[str] = []
    if card_w < min_w:
        problems.append(f"card_w={card_w} < {min_w}（{tpl} 模板过窄会导致排版挤压）")
    h = card_spec_height(card_spec, card_w=max(card_w, min_w), reveal_p=1.0)
    problems.extend(validate_safe_zone(card_x, card_y, card_w, height=h))
    return problems


def _draw_badge(
    d: ImageDraw.ImageDraw,
    badge_text: str,
    right_x: int,
    top_y: int,
    scale: int,
    alpha: float,
) -> int:
    if not badge_text:
        return 0
    f_badge = get_font(15 * scale)
    bb = d.textbbox((0, 0), badge_text, font=f_badge)
    bw = (bb[2] - bb[0]) + 24 * scale
    bh = 30 * scale
    bx1 = right_x - bw
    d.rounded_rectangle([bx1, top_y, right_x, top_y + bh], radius=15 * scale, fill=rgba(PILL_BG, 0.96 * alpha))
    d.text(
        (bx1 + (bw - (bb[2] - bb[0])) / 2 - bb[0], top_y + (bh - (bb[3] - bb[1])) / 2 - bb[1]),
        badge_text,
        font=f_badge,
        fill=rgba(SAND_LIGHT, alpha),
    )
    return int(bw)


def _check_card_text_fit(
    card_spec: dict,
    *,
    total_categories: int | None,
    card_w: int,
) -> list[str]:
    """检测标题与行文是否超出卡片可用宽度，返回提醒列表。"""
    warnings: list[str] = []
    tpl = card_template(card_spec)
    stem = str(card_spec.get("stem") or "card")
    badge_text = str(card_spec.get("badge") or "")
    if tpl == "list" and not badge_text and card_spec.get("cat_idx") is not None and total_categories:
        badge_text = f"{card_spec['cat_idx']} / {total_categories}"
    elif tpl == "interval" and not badge_text:
        steps = _normalize_interval_steps(card_spec)
        if steps:
            if _interval_uses_bars(card_spec, steps):
                focus_idx, all_done = _interval_focus_step(steps)
                badge_text = "ALL DONE" if all_done else ("READY" if focus_idx is None else f"SET {focus_idx + 1} / {len(steps)}")
            else:
                done_n = sum(1 for s in steps if s["state"] == "done")
                cur_n = next((i + 1 for i, s in enumerate(steps) if s["state"] == "active"), done_n)
                badge_text = f"{cur_n} / {len(steps)}"
    is_interval_bars = tpl == "interval" and _interval_uses_bars(card_spec, _normalize_interval_steps(card_spec))
    badge_font_sz = 16 if is_interval_bars else 15
    badge_w = (_text_w(badge_text, badge_font_sz) + (40 if is_interval_bars else 36)) if badge_text else 0

    if tpl == "callout":
        metric = str(card_spec.get("metric") or "")
        unit = str(card_spec.get("unit") or "")
        unit_w = (_text_w(unit, 15) + 34) if unit else 0
        if _text_w(metric, 50) + unit_w > card_w - 76 - badge_w:
            warnings.append(f"{stem}: 指标「{metric} {unit}」偏宽，可能挤近右上角标")
        return warnings

    title_size = 42 if tpl == "list" else (34 if tpl == "compare" else (21 if is_interval_bars else 32))
    title_avail = card_w - 48 - 24 - badge_w
    if _text_w(str(card_spec.get("title") or ""), title_size) > title_avail:
        warnings.append(f"{stem}: 标题「{card_spec.get('title')}」可能撞到右上角标或右缘（建议精简标题或加宽 card_w）")

    if tpl == "list":
        row_avail = card_w - 52 - 30 - 14
        for idx, row in enumerate(card_spec.get("rows") or [], 1):
            rt = str(row.get("title") or "")
            if _text_w(rt, 19) > row_avail:
                warnings.append(f"{stem} 第 {idx} 行标题超宽：「{rt}」")
            sub = str(row.get("sub") or "")
            if sub and _text_w(sub, 13) > row_avail:
                warnings.append(f"{stem} 第 {idx} 行副标题超宽：「{sub}」")
    elif tpl == "compare":
        col_w = (card_w - 52 - 16) // 2 - 28
        for side_key in ("left", "right"):
            side = card_spec.get(side_key) or {}
            lbl = str(side.get("label") or "")
            if _text_w(lbl, 21) > col_w:
                warnings.append(f"{stem} {side_key} 栏标题超宽：「{lbl}」")
    elif tpl == "interval":
        steps = _normalize_interval_steps(card_spec)
        if str(card_spec.get("style") or "").strip().lower() == "bars" and len(steps) > INTERVAL_MAX_VISIBLE:
            warnings.append(f"{stem}: 组数 {len(steps)} 超过 {INTERVAL_MAX_VISIBLE}，bars 样式自动回退折叠列表模式")
        if _interval_uses_bars(card_spec, steps):
            for idx, st in enumerate(steps, 1):
                if _text_w(str(st["label"]), 16) > 84:
                    warnings.append(f"{stem} 第 {idx} 组标签「{st['label']}」偏宽，绘制时将自动截断（建议如 4K / 1000m）")
                if st["actual"] and _text_w(str(st["actual"]), 17) > 96:
                    warnings.append(f"{stem} 第 {idx} 组实跑配速「{st['actual']}」偏宽，可能压缩进度条")
            focus_idx, all_done = _interval_focus_step(steps)
            if focus_idx is not None:
                focus = steps[focus_idx]
                phase_text = "全部达标" if all_done else str(focus["phase"] or card_spec.get("phase") or "")
                hr_text = str(focus["hr"] or focus["detail"] or card_spec.get("subtitle") or "")
                if phase_text and _text_w(phase_text, 24) > card_w * 0.50:
                    warnings.append(f"{stem}: 阶段名「{phase_text}」偏宽，将按可用区截断")
                if hr_text and _text_w(hr_text, 15) > card_w * 0.55:
                    warnings.append(f"{stem}: 心率/说明「{hr_text}」偏宽，将按可用区截断")
                _plbl, pval = _interval_pill_content(card_spec, focus, all_done)
                if pval and _text_w(pval, 24) > card_w - 190:
                    warnings.append(f"{stem}: 胶囊配速「{pval}」偏宽，将缩小字号/截断")
            return warnings
        subtitle = str(card_spec.get("subtitle") or "")
        if subtitle and _text_w(subtitle, 15) > card_w - 72:
            warnings.append(f"{stem}: 副标题超宽：「{subtitle}」")
        row_inner = card_w - 52 - 50 - 18
        for idx, st in enumerate(steps, 1):
            is_active = st["state"] == "active"
            lbl_w = _text_w(str(st["label"]), 19 if is_active else 17)
            tgt_w = _text_w(str(st["target"]), 17 if is_active else 15) if st["target"] else 0
            if lbl_w + tgt_w + (16 if tgt_w else 0) > row_inner:
                warnings.append(f"{stem} 第 {idx} 组标签与配速过宽：「{st['label']} / {st['target']}」")
            if is_active and st["detail"] and _text_w(str(st["detail"]), 13) > row_inner:
                warnings.append(f"{stem} 第 {idx} 组详情超宽：「{st['detail']}」")
    return warnings


def _render_row(
    row: dict,
    accent: tuple[int, int, int],
    rw: int,
    rh: int,
    alpha: float,
    scale: int,
) -> Image.Image:
    row_img = Image.new("RGBA", (rw, rh), (0, 0, 0, 0))
    rd = ImageDraw.Draw(row_img)
    rd.rounded_rectangle(
        [0, 0, rw - 1, rh - 1],
        radius=14 * scale,
        fill=rgba(ROW_BG, 0.90 * alpha),
        outline=rgba(SAND_MID, 0.22 * alpha),
        width=2,
    )
    rd.rounded_rectangle(
        [14 * scale, 16 * scale, 19 * scale, rh - 16 * scale],
        radius=3 * scale,
        fill=rgba(accent, 0.85 * alpha),
    )
    rd.text((30 * scale, 12 * scale), str(row["title"]), font=get_font(19 * scale), fill=rgba(WHITE, 0.96 * alpha))
    sub = str(row.get("sub") or "")
    if sub:
        rd.text((30 * scale, 41 * scale), sub, font=get_font(13 * scale), fill=rgba(SAND_MID, 0.88 * alpha))
    return row_img


def _draw_list_body(
    card: Image.Image,
    d: ImageDraw.ImageDraw,
    card_spec: dict,
    *,
    ox: int,
    oy: int,
    cw: int,
    ch: int,
    scale: int,
    total_categories: int | None,
    master_alpha: float,
    reveal_p: float,
) -> None:
    accent = _rgb(card_spec.get("accent"), DEFAULT_ACCENT)
    d.rounded_rectangle(
        [ox + 26 * scale, oy + 24 * scale, ox + 36 * scale, oy + 76 * scale],
        radius=5 * scale,
        fill=rgba(accent, 0.96 * master_alpha),
    )
    d.text((ox + 48 * scale, oy + 20 * scale), str(card_spec["title"]), font=get_font(42 * scale), fill=rgba(WHITE, 0.98 * master_alpha))
    badge_text = str(card_spec.get("badge") or "")
    if not badge_text and card_spec.get("cat_idx") is not None and total_categories:
        badge_text = f"{card_spec['cat_idx']} / {total_categories}"
    _draw_badge(d, badge_text, ox + cw - 24 * scale, oy + 36 * scale, scale, master_alpha)
    d.line([(ox + 26 * scale, oy + 96 * scale), (ox + cw - 26 * scale, oy + 96 * scale)], fill=rgba(SAND_MID, 0.20 * master_alpha), width=2)

    rows = list(card_spec.get("rows") or [])
    if rows:
        cur_y = oy + HEADER_H * scale
        rw = cw - 52 * scale
        rh = ROW_H * scale
        prev_count = len(rows) - 1
        for row in rows[:prev_count]:
            row_img = _render_row(row, accent, rw, rh, master_alpha, scale)
            card.alpha_composite(row_img, (ox + 26 * scale, cur_y))
            cur_y += (ROW_H + ROW_GAP) * scale
        if reveal_p > 0.01:
            row_alpha = clamp01(reveal_p * 1.25) * master_alpha
            row_img = _render_row(rows[-1], accent, rw, rh, row_alpha, scale)
            vis_h = max(1, int(round(rh * reveal_p)))
            max_bottom = oy + ch - BOTTOM_PAD * scale
            slide_y = min(int(round((1.0 - reveal_p) * 14 * scale)), max(0, max_bottom - cur_y - vis_h))
            cropped = row_img.crop((0, 0, rw, min(rh, vis_h)))
            card.alpha_composite(cropped, (ox + 26 * scale, cur_y + slide_y))


def _draw_compare_body(
    card: Image.Image,
    d: ImageDraw.ImageDraw,
    card_spec: dict,
    *,
    ox: int,
    oy: int,
    cw: int,
    ch: int,
    scale: int,
    master_alpha: float,
    reveal_p: float,
) -> None:
    accent = _rgb(card_spec.get("accent"), DEFAULT_ACCENT)
    d.rounded_rectangle(
        [ox + 26 * scale, oy + 22 * scale, ox + 35 * scale, oy + 68 * scale],
        radius=4 * scale,
        fill=rgba(accent, 0.96 * master_alpha),
    )
    d.text((ox + 46 * scale, oy + 20 * scale), str(card_spec.get("title") or ""), font=get_font(34 * scale), fill=rgba(WHITE, 0.98 * master_alpha))
    _draw_badge(d, str(card_spec.get("badge") or ""), ox + cw - 24 * scale, oy + 30 * scale, scale, master_alpha)
    d.line([(ox + 26 * scale, oy + 86 * scale), (ox + cw - 26 * scale, oy + 86 * scale)], fill=rgba(SAND_MID, 0.20 * master_alpha), width=2)

    gap = 16 * scale
    col_w = (cw - 52 * scale - gap) // 2
    col_y = oy + 102 * scale
    col_h = ch - (102 + BOTTOM_PAD) * scale
    sides = [
        (card_spec.get("left") or {}, COMPARE_LEFT_ACCENT, ox + 26 * scale, clamp01(reveal_p * 1.25)),
        (card_spec.get("right") or {}, COMPARE_RIGHT_ACCENT, ox + 26 * scale + col_w + gap, clamp01((reveal_p - 0.18) * 1.35)),
    ]
    for side, fallback_accent, sx, side_p in sides:
        if side_p <= 0.01:
            continue
        sa = master_alpha * side_p
        s_accent = _rgb(side.get("accent"), fallback_accent)
        slide = int(round((1.0 - side_p) * 10 * scale))
        col_img = Image.new("RGBA", (col_w, col_h), (0, 0, 0, 0))
        cd = ImageDraw.Draw(col_img)
        cd.rounded_rectangle(
            [0, 0, col_w - 1, col_h - 1],
            radius=16 * scale,
            fill=rgba(ROW_BG, 0.92 * sa),
            outline=rgba(s_accent, 0.35 * sa),
            width=2,
        )
        cd.rounded_rectangle([16 * scale, 12 * scale, col_w - 16 * scale, 17 * scale], radius=3 * scale, fill=rgba(s_accent, 0.95 * sa))
        cd.text((16 * scale, 24 * scale), str(side.get("label") or ""), font=get_font(21 * scale), fill=rgba(WHITE, 0.98 * sa))
        cd.line([(16 * scale, 54 * scale), (col_w - 16 * scale, 54 * scale)], fill=rgba(SAND_MID, 0.18 * sa), width=2)

        py = 64 * scale
        inner_w_1x = (col_w // scale) - 28
        for pt in _normalize_compare_points(side.get("points")):
            cd.ellipse([16 * scale, py + 7 * scale, 24 * scale, py + 15 * scale], fill=rgba(s_accent, 0.92 * sa))
            for line in (_wrap_lines(pt["title"], 16, inner_w_1x - 22, max_lines=2) or [""]):
                cd.text((32 * scale, py), line, font=get_font(16 * scale), fill=rgba(SAND_LIGHT, 0.96 * sa))
                py += 23 * scale
            if pt["sub"]:
                py += 2 * scale
                for sline in _wrap_lines(pt["sub"], 13, inner_w_1x - 22, max_lines=2):
                    cd.text((32 * scale, py), sline, font=get_font(13 * scale), fill=rgba(SAND_MID, 0.86 * sa))
                    py += 18 * scale
            py += 12 * scale
        card.alpha_composite(col_img, (sx, col_y + slide))


def _draw_callout_body(
    _card: Image.Image,
    d: ImageDraw.ImageDraw,
    card_spec: dict,
    *,
    ox: int,
    oy: int,
    cw: int,
    ch: int,
    scale: int,
    master_alpha: float,
    reveal_p: float,
) -> None:
    accent = _rgb(card_spec.get("accent"), DEFAULT_ACCENT)
    d.rounded_rectangle(
        [ox + 22 * scale, oy + 22 * scale, ox + 32 * scale, oy + ch - 22 * scale],
        radius=5 * scale,
        fill=rgba(accent, 0.96 * master_alpha),
    )
    metric = str(card_spec.get("metric") or "")
    f_metric = get_font(50 * scale)
    d.text((ox + 48 * scale, oy + 16 * scale), metric, font=f_metric, fill=rgba(accent, 0.98 * master_alpha))
    mbb = d.textbbox((0, 0), metric, font=f_metric)
    mw = mbb[2] - mbb[0]

    unit = str(card_spec.get("unit") or "")
    if unit:
        f_unit = get_font(15 * scale)
        ubb = d.textbbox((0, 0), unit, font=f_unit)
        uw = (ubb[2] - ubb[0]) + 22 * scale
        uh = 30 * scale
        ux1 = ox + 48 * scale + mw + 14 * scale
        uy1 = oy + 40 * scale
        d.rounded_rectangle([ux1, uy1, ux1 + uw, uy1 + uh], radius=15 * scale, fill=rgba(PILL_BG, 0.95 * master_alpha))
        d.text(
            (ux1 + (uw - (ubb[2] - ubb[0])) / 2 - ubb[0], uy1 + (uh - (ubb[3] - ubb[1])) / 2 - ubb[1]),
            unit,
            font=f_unit,
            fill=rgba(SAND_LIGHT, master_alpha),
        )

    _draw_badge(d, str(card_spec.get("badge") or ""), ox + cw - 24 * scale, oy + 40 * scale, scale, master_alpha)
    d.line([(ox + 48 * scale, oy + 92 * scale), (ox + cw - 26 * scale, oy + 92 * scale)], fill=rgba(SAND_MID, 0.22 * master_alpha), width=2)

    body_a = master_alpha * clamp01(reveal_p * 1.25)
    if body_a <= 0.01:
        return
    slide = int(round((1.0 - reveal_p) * 10 * scale))
    cur_y = oy + 108 * scale + slide
    max_w_1x = (cw // scale) - 76
    for line in _wrap_lines(str(card_spec.get("headline") or ""), 22, max_w_1x, max_lines=3):
        d.text((ox + 48 * scale, cur_y), line, font=get_font(22 * scale), fill=rgba(WHITE, 0.97 * body_a))
        cur_y += 32 * scale
    note_lines = _wrap_lines(str(card_spec.get("note") or ""), 14, max_w_1x, max_lines=2)
    if note_lines:
        cur_y += 8 * scale
        for nline in note_lines:
            d.text((ox + 48 * scale, cur_y), nline, font=get_font(14 * scale), fill=rgba(SAND_MID, 0.85 * body_a))
            cur_y += 21 * scale


def _draw_check_badge(
    d: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    r: float,
    alpha: float,
    scale: int,
    circle_rgb: tuple[int, int, int] = DONE_GREEN,
) -> None:
    if alpha <= 0.01 or r <= 0.5:
        return
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=rgba(circle_rgb, alpha))
    k = r / (9 * scale)
    d.line(
        [
            (cx - 4.0 * scale * k, cy),
            (cx - 1.0 * scale * k, cy + 3.5 * scale * k),
            (cx + 4.5 * scale * k, cy - 3.5 * scale * k),
        ],
        fill=rgba(DONE_CHECK, alpha),
        width=max(2, int(round(4 * k))),
    )


def _draw_interval_bars_body(
    d: ImageDraw.ImageDraw,
    card_spec: dict,
    steps: list[dict[str, object]],
    *,
    ox: int,
    oy: int,
    cw: int,
    scale: int,
    master_alpha: float,
    reveal_p: float,
) -> None:
    """精品实心三态比例进度卡（对照 2026-12-23 实片验证原型，适配 ≤6 组课表）。"""
    focus_idx, all_done = _interval_focus_step(steps)
    focus = steps[focus_idx] if focus_idx is not None else None
    base_accent = _rgb(card_spec.get("accent"), DEFAULT_ACCENT)
    step_accent = _rgb(focus["accent"] if focus else None, base_accent)
    accent = DONE_GREEN if all_done else step_accent

    # 1. 顶部栏：强调竖条 + 课表标题 + SET / ALL DONE / READY 胶囊
    d.rounded_rectangle(
        [ox + 28 * scale, oy + 26 * scale, ox + 36 * scale, oy + 48 * scale],
        radius=4 * scale,
        fill=rgba(accent, 0.94 * master_alpha),
    )
    badge_text = str(card_spec.get("badge") or "")
    if not badge_text:
        badge_text = "ALL DONE" if all_done else ("READY" if focus_idx is None else f"SET {focus_idx + 1} / {len(steps)}")
    f_badge = get_font(16 * scale)
    bb = d.textbbox((0, 0), badge_text, font=f_badge)
    bw = (bb[2] - bb[0]) + 28 * scale
    bh = 34 * scale
    bx2 = ox + cw - 28 * scale
    bx1 = bx2 - bw
    by1 = oy + 20 * scale
    badge_bg = DONE_GREEN if all_done else PILL_BG
    badge_fg = DARK_INK if all_done else WHITE
    title_max_1x = max(80, int((bx1 - (ox + 48 * scale) - 12 * scale) / scale))
    title_draw = _truncate_text(str(card_spec.get("title") or "间歇课表"), 21, title_max_1x)
    d.text(
        (ox + 48 * scale, oy + 22 * scale),
        title_draw,
        font=get_font(21 * scale),
        fill=rgba(SAND_LIGHT, 0.94 * master_alpha),
    )
    d.rounded_rectangle([bx1, by1, bx2, by1 + bh], radius=17 * scale, fill=rgba(badge_bg, 0.98 * master_alpha))
    d.text(
        (bx1 + (bw - (bb[2] - bb[0])) / 2 - bb[0], by1 + (bh - (bb[3] - bb[1])) / 2 - bb[1]),
        badge_text,
        font=f_badge,
        fill=rgba(badge_fg, master_alpha),
    )

    cur_y = oy + 62 * scale
    cw_1x = cw // scale

    # 2. Hero 行：大号当前组指标 + 右侧阶段名与心率/说明（水平互斥防撞）
    if focus is not None:
        hero_raw = str(card_spec.get("hero") or focus["label"])
        num_text, unit_text = _split_hero_label(hero_raw)
        phase_text = "全部达标" if all_done else str(focus["phase"] or card_spec.get("phase") or "")
        hr_text = str(focus["hr"] or focus["detail"] or card_spec.get("subtitle") or "")
        has_right_meta = bool(phase_text or hr_text)
        left_budget_1x = int((cw_1x - 56) * (0.48 if has_right_meta else 0.96))
        if unit_text:
            num_size = 76 if len(num_text) <= 2 else (60 if len(num_text) <= 4 else 46)
            while num_size > 34 and _text_w(num_text, num_size) + _text_w(unit_text, 28) + 8 > left_budget_1x:
                num_size -= 6
            f_num = get_font(num_size * scale)
            unit_size = 30 if num_size >= 60 else 24
            f_unit = get_font(unit_size * scale)
            nbb = d.textbbox((0, 0), num_text, font=f_num)
            nw = nbb[2] - nbb[0]
            d.text((ox + 28 * scale, cur_y), num_text, font=f_num, fill=rgba(WHITE, master_alpha))
            d.text(
                (ox + 33 * scale + nw, cur_y + max(8, num_size - unit_size - 4) * scale),
                unit_text,
                font=f_unit,
                fill=rgba(accent, master_alpha),
            )
            left_used_1x = int(nw / scale) + _text_w(unit_text, unit_size) + 10
        else:
            lbl_size = 46 if len(num_text) <= 4 else 34
            hero_draw = _truncate_text(num_text, lbl_size, left_budget_1x)
            d.text((ox + 28 * scale, cur_y + 18 * scale), hero_draw, font=get_font(lbl_size * scale), fill=rgba(WHITE, master_alpha))
            left_used_1x = _text_w(hero_draw, lbl_size) + 8

        right_budget_1x = max(80, cw_1x - 56 - left_used_1x - 16)
        if phase_text:
            phase_draw = _truncate_text(phase_text, 24, right_budget_1x)
            f_phase = get_font(24 * scale)
            pbb = d.textbbox((0, 0), phase_draw, font=f_phase)
            d.text(
                (ox + cw - 28 * scale - (pbb[2] - pbb[0]), cur_y + 16 * scale),
                phase_draw,
                font=f_phase,
                fill=rgba(accent, master_alpha),
            )
        if hr_text:
            hr_draw = _truncate_text(hr_text, 15, right_budget_1x)
            f_hr = get_font(15 * scale)
            hbb = d.textbbox((0, 0), hr_draw, font=f_hr)
            hr_y = cur_y + (52 if phase_text else 34) * scale
            d.text(
                (ox + cw - 28 * scale - (hbb[2] - hbb[0]), hr_y),
                hr_draw,
                font=f_hr,
                fill=rgba(WHITE, 0.80 * master_alpha),
            )
        cur_y += 92 * scale

    # 3. 目标配速 / 实跑均配药丸条（自适应字号防撞左侧标签）
    pill_label, pill_val = _interval_pill_content(card_spec, focus, all_done)
    if pill_val:
        px1, py1, px2, py2 = ox + 28 * scale, cur_y + 4 * scale, ox + cw - 28 * scale, cur_y + 64 * scale
        pill_h = py2 - py1
        d.rounded_rectangle([px1, py1, px2, py2], radius=18 * scale, fill=rgba(PILL_BG, 0.96 * master_alpha))
        f_plbl = get_font(18 * scale)
        lbb = d.textbbox((0, 0), pill_label, font=f_plbl)
        lbl_w_1x = int((lbb[2] - lbb[0]) / scale)
        d.text(
            (px1 + 20 * scale, py1 + (pill_h - (lbb[3] - lbb[1])) / 2 - lbb[1]),
            pill_label,
            font=f_plbl,
            fill=rgba(SAND_LIGHT, 0.92 * master_alpha),
        )
        explicit_unit = card_spec.get("pill_unit")
        if explicit_unit is not None:
            unit_suffix = str(explicit_unit).strip()
        elif _PACE_VAL_RE.match(pill_val) and "/" not in pill_val:
            unit_suffix = "/km"
        else:
            unit_suffix = ""
        f_punit = get_font(16 * scale)
        unit_w_1x = (_text_w(unit_suffix, 16) + 6) if unit_suffix else 0
        val_budget_1x = max(80, (cw_1x - 56) - 40 - lbl_w_1x - 16 - unit_w_1x)
        val_size = 30
        for cand_sz in (30, 24, 20):
            val_size = cand_sz
            if _text_w(pill_val, cand_sz) <= val_budget_1x:
                break
        val_draw = _truncate_text(pill_val, val_size, val_budget_1x)
        f_pval = get_font(val_size * scale)
        vbb = d.textbbox((0, 0), val_draw, font=f_pval)
        if unit_suffix:
            ubb = d.textbbox((0, 0), unit_suffix, font=f_punit)
            ux = px2 - 20 * scale - (ubb[2] - ubb[0])
            vx = ux - 6 * scale - (vbb[2] - vbb[0])
            d.text(
                (ux, py1 + (pill_h - (ubb[3] - ubb[1])) / 2 - ubb[1] + 3 * scale),
                unit_suffix,
                font=f_punit,
                fill=rgba(WHITE, 0.76 * master_alpha),
            )
        else:
            vx = px2 - 20 * scale - (vbb[2] - vbb[0])
        val_col = DONE_PACE_COL if (all_done and focus and focus["actual"]) else WHITE
        d.text(
            (vx, py1 + (pill_h - (vbb[3] - vbb[1])) / 2 - vbb[1] - 1 * scale),
            val_draw,
            font=f_pval,
            fill=rgba(val_col, master_alpha),
        )
        cur_y += 68 * scale

    # 4. 实心三态比例进度条 + 绿勾 + NOW 胶囊 + 右对齐实跑均配列（全程防水平越界）
    cur_y += 12 * scale
    row_h = 34 * scale
    max_lbl_w = max((_text_w(str(s["label"]), 16) for s in steps), default=36)
    label_col_w = max(52, min(92, max_lbl_w + 14))
    bar_x = ox + (28 + label_col_w) * scale
    pace_right_x = ox + cw - 28 * scale
    max_actual_w = max((_text_w(str(s["actual"]), 17) for s in steps if s["actual"]), default=0)
    # 右侧预留需同时容纳：条尾绿勾/NOW 胶囊(60px) 或 绿勾(34px)+实跑配速+间距(14px)
    right_reserve_1x = max(64, (34 + min(110, max_actual_w) + 14) if max_actual_w > 0 else 64)
    max_w = max(24 * scale, (pace_right_x - right_reserve_1x * scale) - bar_x)
    bar_h = 16 * scale

    f_step = get_font(16 * scale)
    f_tag = get_font(12 * scale)
    f_actual = get_font(17 * scale)
    ref_pbb = d.textbbox((0, 0), "4'06\"", font=f_actual)
    ref_ph = ref_pbb[3] - ref_pbb[1]
    ref_ptop = ref_pbb[1]

    bar_fill = clamp01(reveal_p)
    now_alpha = clamp01((reveal_p - 0.35) / 0.45)

    for i, st in enumerate(steps):
        ry = cur_y + i * row_h
        by = ry + 4 * scale
        bar_mid_y = by + bar_h / 2
        bw = max(bar_h, int(round(max_w * float(st["ratio"]))))
        state = str(st["state"])
        st_accent = _rgb(st["accent"], step_accent if state == "active" else base_accent)

        if state == "done":
            lcol = rgba((190, 224, 200), master_alpha)
        elif state == "active":
            lcol = rgba(WHITE, master_alpha)
        else:
            lcol = rgba((180, 158, 138), master_alpha)
        lbl_draw = _truncate_text(str(st["label"]), 16, label_col_w - 10)
        lbb = d.textbbox((0, 0), lbl_draw, font=f_step)
        d.text(
            (ox + 28 * scale, by + (bar_h - (lbb[3] - lbb[1])) / 2 - lbb[1]),
            lbl_draw,
            font=f_step,
            fill=lcol,
        )

        if state == "done":
            d.rounded_rectangle(
                [bar_x, by, bar_x + bw, by + bar_h],
                radius=8 * scale,
                fill=rgba(DONE_GREEN, 0.94 * master_alpha),
            )
            _draw_check_badge(d, bar_x + bw + 16 * scale, bar_mid_y, 9 * scale, master_alpha, scale)
            actual_raw = str(st["actual"] or "")
            if actual_raw:
                actual_draw = _truncate_text(actual_raw, 17, 108)
                apbb = d.textbbox((0, 0), actual_draw, font=f_actual)
                ap_w = apbb[2] - apbb[0]
                d.text(
                    (pace_right_x - ap_w - apbb[0], by + (bar_h - ref_ph) / 2 - ref_ptop),
                    actual_draw,
                    font=f_actual,
                    fill=rgba(DONE_PACE_COL, 0.96 * master_alpha),
                )
        elif state == "active":
            d.rounded_rectangle(
                [bar_x, by, bar_x + bw, by + bar_h],
                radius=8 * scale,
                fill=rgba(EMPTY_FILL, 0.95 * master_alpha),
                outline=rgba(EMPTY_STROKE, 0.65 * master_alpha),
                width=2,
            )
            fill_w = max(bar_h, int(round(bw * bar_fill)))
            d.rounded_rectangle(
                [bar_x - 3 * scale, by - 3 * scale, bar_x + fill_w + 3 * scale, by + bar_h + 3 * scale],
                radius=11 * scale,
                fill=rgba(st_accent, 0.28 * master_alpha),
            )
            d.rounded_rectangle(
                [bar_x, by, bar_x + fill_w, by + bar_h],
                radius=8 * scale,
                fill=rgba(st_accent, master_alpha),
                outline=rgba(WHITE, 0.92 * master_alpha),
                width=4,
            )
            if now_alpha > 0.01:
                na = now_alpha * master_alpha
                nx1 = bar_x + bw + 10 * scale
                ny1 = by - 2 * scale
                d.rounded_rectangle(
                    [nx1, ny1, nx1 + 48 * scale, ny1 + 20 * scale],
                    radius=10 * scale,
                    fill=rgba(st_accent, 0.94 * na),
                )
                nbb = d.textbbox((0, 0), "NOW", font=f_tag)
                d.text(
                    (nx1 + (48 * scale - (nbb[2] - nbb[0])) / 2 - nbb[0], ny1 + (20 * scale - (nbb[3] - nbb[1])) / 2 - nbb[1]),
                    "NOW",
                    font=f_tag,
                    fill=rgba(_contrast_text(st_accent), na),
                )
        else:
            d.rounded_rectangle(
                [bar_x, by, bar_x + bw, by + bar_h],
                radius=8 * scale,
                fill=rgba(EMPTY_FILL, 0.97 * master_alpha),
                outline=rgba(EMPTY_STROKE, 0.92 * master_alpha),
                width=4,
            )


def _draw_interval_body(
    _card: Image.Image,
    d: ImageDraw.ImageDraw,
    card_spec: dict,
    *,
    ox: int,
    oy: int,
    cw: int,
    ch: int,
    scale: int,
    master_alpha: float,
    reveal_p: float,
) -> None:
    steps = _normalize_interval_steps(card_spec)
    if _interval_uses_bars(card_spec, steps):
        _draw_interval_bars_body(
            d, card_spec, steps,
            ox=ox, oy=oy, cw=cw, scale=scale, master_alpha=master_alpha, reveal_p=reveal_p,
        )
        return

    accent = _rgb(card_spec.get("accent"), DEFAULT_ACCENT)
    subtitle = str(card_spec.get("subtitle") or "")
    header_h = 106 if subtitle else 86

    d.rounded_rectangle(
        [ox + 26 * scale, oy + 22 * scale, ox + 35 * scale, oy + (72 if subtitle else 62) * scale],
        radius=4 * scale,
        fill=rgba(accent, 0.96 * master_alpha),
    )
    d.text((ox + 46 * scale, oy + 18 * scale), str(card_spec.get("title") or "间歇课表"), font=get_font(32 * scale), fill=rgba(WHITE, 0.98 * master_alpha))
    if subtitle:
        d.text((ox + 46 * scale, oy + 62 * scale), subtitle, font=get_font(15 * scale), fill=rgba(SAND_MID, 0.90 * master_alpha))

    badge_text = str(card_spec.get("badge") or "")
    if not badge_text and steps:
        done_n = sum(1 for s in steps if s["state"] == "done")
        cur_n = next((i + 1 for i, s in enumerate(steps) if s["state"] == "active"), done_n)
        badge_text = f"{cur_n} / {len(steps)}"
    _draw_badge(d, badge_text, ox + cw - 24 * scale, oy + 28 * scale, scale, master_alpha)
    d.line(
        [(ox + 26 * scale, oy + (header_h - 10) * scale), (ox + cw - 26 * scale, oy + (header_h - 10) * scale)],
        fill=rgba(SAND_MID, 0.20 * master_alpha),
        width=2,
    )

    cur_y = oy + header_h * scale
    if steps:
        # 横向分段三态进度条（按比例切分，任意组数不越界）
        bar_x0 = ox + 26 * scale
        bar_total_w = cw - 52 * scale
        n = len(steps)
        seg_gap = 6 * scale if n <= 12 else (3 * scale if n <= 24 else 0)
        bar_h = 18 * scale
        show_seg_labels = n <= 6
        for i, st in enumerate(steps):
            sx1 = bar_x0 + int(round(i * bar_total_w / n))
            raw_x2 = bar_x0 + int(round((i + 1) * bar_total_w / n))
            sx2 = raw_x2 if i == n - 1 else max(sx1 + 1, raw_x2 - seg_gap)
            state = st["state"]
            if state == "done":
                fill_c = rgba(DONE_ACCENT, 0.88 * master_alpha)
                out_c = None
            elif state == "active":
                fill_c = rgba(accent, 0.98 * master_alpha)
                out_c = rgba(WHITE, 0.92 * master_alpha)
            else:
                fill_c = rgba(TRACK_TODO_BG, 0.85 * master_alpha)
                out_c = rgba(SAND_MID, 0.22 * master_alpha)
            rad = min(7 * scale, max(0, (sx2 - sx1) // 2))
            d.rounded_rectangle([sx1, cur_y, sx2, cur_y + bar_h], radius=rad, fill=fill_c, outline=out_c, width=2 if out_c else 0)
            if show_seg_labels:
                lbl = st["label"][:6]
                fl = get_font(12 * scale)
                lbb = d.textbbox((0, 0), lbl, font=fl)
                lw = lbb[2] - lbb[0]
                lcol = WHITE if state == "active" else (SAND_LIGHT if state == "done" else SAND_DIM)
                d.text((sx1 + (sx2 - sx1 - lw) / 2 - lbb[0], cur_y + bar_h + 6 * scale), lbl, font=fl, fill=rgba(lcol, 0.92 * master_alpha))
        cur_y += (54 if show_seg_labels else 30) * scale

    vis = _visible_interval_indices(steps)
    row_a = master_alpha * clamp01(reveal_p * 1.25)
    if row_a <= 0.01:
        return
    slide = int(round((1.0 - reveal_p) * 6 * scale))
    cur_y += slide
    rw = cw - 52 * scale
    rx = ox + 26 * scale
    for idx in vis:
        st = steps[idx]
        state = st["state"]
        is_active = state == "active"
        is_done = state == "done"
        has_detail = is_active and bool(st["detail"])
        rh = (66 if has_detail else 44) * scale
        ry = cur_y

        bg = ROW_ACTIVE_BG if is_active else (ROW_BG if is_done else TRACK_TODO_BG)
        bg_a = 0.96 if is_active else (0.78 if is_done else 0.68)
        outline = rgba(accent, 0.88 * row_a) if is_active else rgba(SAND_MID, (0.20 if is_done else 0.14) * row_a)
        d.rounded_rectangle([rx, ry, rx + rw, ry + rh], radius=12 * scale, fill=rgba(bg, bg_a * row_a), outline=outline, width=3 if is_active else 2)

        if is_active:
            d.rounded_rectangle([rx + 10 * scale, ry + 10 * scale, rx + 15 * scale, ry + rh - 10 * scale], radius=3 * scale, fill=rgba(accent, 0.98 * row_a))
            marker = "▶"
            m_col = accent
            t_col = WHITE
        elif is_done:
            marker = "✓"
            m_col = DONE_ACCENT
            t_col = SAND_LIGHT
        else:
            marker = f"{idx + 1}"
            m_col = SAND_DIM
            t_col = SAND_DIM

        f_mark = get_font(15 * scale)
        d.text((rx + 24 * scale, ry + (11 if has_detail else 12) * scale), marker, font=f_mark, fill=rgba(m_col, (0.98 if is_active else 0.86) * row_a))
        f_lbl = get_font((19 if is_active else 17) * scale)
        d.text((rx + 50 * scale, ry + (9 if has_detail else 11) * scale), st["label"], font=f_lbl, fill=rgba(t_col, (0.98 if is_active else 0.84) * row_a))
        if st["target"]:
            f_tgt = get_font((17 if is_active else 15) * scale)
            tbb = d.textbbox((0, 0), st["target"], font=f_tgt)
            tw = tbb[2] - tbb[0]
            tgt_col = accent if is_active else (SAND_MID if is_done else SAND_DIM)
            d.text((rx + rw - 18 * scale - tw, ry + (11 if has_detail else 12) * scale), st["target"], font=f_tgt, fill=rgba(tgt_col, (0.98 if is_active else 0.82) * row_a))
        if has_detail:
            d.text((rx + 50 * scale, ry + 38 * scale), st["detail"], font=get_font(13 * scale), fill=rgba(SAND_LIGHT, 0.90 * row_a))
        cur_y += rh + 8 * scale

    if len(vis) < len(steps):
        more = f"共 {len(steps)} 组（进度条显示全部，列表聚焦当前前后段）"
        d.text((rx + 8 * scale, cur_y + 2 * scale), more, font=get_font(12 * scale), fill=rgba(SAND_DIM, 0.85 * row_a))


def draw_card(
    card_spec: dict,
    *,
    total_categories: int | None = None,
    card_x: int | None = None,
    card_y: int | None = None,
    card_w: int | None = None,
    master_alpha: float = 1.0,
    x_offset: float = 0.0,
    reveal_p: float = 1.0,
) -> Image.Image:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    if master_alpha <= 0.001:
        return img

    tpl = card_template(card_spec)
    cx, cy, cw_1x = resolve_card_box(card_spec, top_x=card_x, top_y=card_y, top_w=card_w)
    ch_1x = card_spec_height(card_spec, card_w=cw_1x, reveal_p=reveal_p)
    scale = 2
    pad = 18

    lw = (cw_1x + pad * 2) * scale
    lh = (ch_1x + pad * 2) * scale
    card = Image.new("RGBA", (lw, lh), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)

    ox = pad * scale
    oy = pad * scale
    cw = cw_1x * scale
    ch = ch_1x * scale
    cr = CARD_R * scale

    d.rounded_rectangle(
        [ox, oy, ox + cw, oy + ch],
        radius=cr,
        fill=rgba(PANEL_BG, 0.90 * master_alpha),
        outline=rgba(SAND_MID, 0.28 * master_alpha),
        width=max(1, int(1.5 * scale)),
    )

    if tpl == "list":
        _draw_list_body(
            card, d, card_spec,
            ox=ox, oy=oy, cw=cw, ch=ch, scale=scale,
            total_categories=total_categories, master_alpha=master_alpha, reveal_p=reveal_p,
        )
    elif tpl == "compare":
        _draw_compare_body(
            card, d, card_spec,
            ox=ox, oy=oy, cw=cw, ch=ch, scale=scale,
            master_alpha=master_alpha, reveal_p=reveal_p,
        )
    elif tpl == "callout":
        _draw_callout_body(
            card, d, card_spec,
            ox=ox, oy=oy, cw=cw, ch=ch, scale=scale,
            master_alpha=master_alpha, reveal_p=reveal_p,
        )
    else:
        _draw_interval_body(
            card, d, card_spec,
            ox=ox, oy=oy, cw=cw, ch=ch, scale=scale,
            master_alpha=master_alpha, reveal_p=reveal_p,
        )

    card_1x = card.resize((cw_1x + pad * 2, ch_1x + pad * 2), Image.Resampling.LANCZOS)
    px = int(round(cx - pad + x_offset))
    py = int(round(cy - pad))
    img.alpha_composite(card_1x, (px, py))
    return img


def render_entrance_mov(
    card_spec: dict,
    out_mov: Path,
    *,
    total_categories: int | None,
    card_x: int,
    card_y: int,
    card_w: int,
    full_duration: bool = False,
) -> Path:
    """渲染 qtrle 透明入场动效 .mov。默认只渲 ~1.1s 入场（导出配合 hold_last + fade_out）。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("找不到 ffmpeg，无法编码透明动效 .mov")

    in_dur = 0.45
    reveal_start = 0.35
    reveal_dur = 0.60
    out_dur = 0.45
    intro_dur = max(in_dur, reveal_start + reveal_dur) + 0.15

    if full_duration:
        if card_spec.get("start_s") is None or card_spec.get("end_s") is None:
            raise SystemExit(f"卡片 {card_spec.get('stem')} 使用 --full-duration 必须提供 start_s 与 end_s")
        dur_s = float(card_spec["end_s"]) - float(card_spec["start_s"])
        if dur_s <= 0:
            raise SystemExit(f"卡片 {card_spec.get('stem')} end_s 必须大于 start_s")
    else:
        dur_s = intro_dur

    total_frames = max(2, int(round(dur_s * FPS)))
    hold_bytes = draw_card(
        card_spec,
        total_categories=total_categories,
        card_x=card_x,
        card_y=card_y,
        card_w=card_w,
        master_alpha=1.0,
        x_offset=0.0,
        reveal_p=1.0,
    ).tobytes()

    out_mov.parent.mkdir(parents=True, exist_ok=True)
    tmp_mov = out_mov.with_suffix(".part.mov")
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-vcodec", "rawvideo",
        "-s", f"{W}x{H}", "-pix_fmt", "rgba", "-r", str(FPS),
        "-i", "-",
        "-c:v", "qtrle", "-pix_fmt", "argb",
        str(tmp_mov),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    hold_start = max(in_dur, reveal_start + reveal_dur)
    hold_end = (dur_s - out_dur) if full_duration else (dur_s + 1.0)
    try:
        for f in range(total_frames):
            t = f / FPS
            if hold_start <= t <= hold_end:
                proc.stdin.write(hold_bytes)
                continue
            if t < in_dur:
                p = ease_out_cubic(t / in_dur)
                alpha = p
                x_off = (1.0 - p) * 28.0
            elif full_duration and t > hold_end:
                p = ease_in_cubic((t - hold_end) / out_dur)
                alpha = 1.0 - p
                x_off = p * 18.0
            else:
                alpha = 1.0
                x_off = 0.0
            rev_p = ease_out_cubic((t - reveal_start) / reveal_dur)
            frame = draw_card(
                card_spec,
                total_categories=total_categories,
                card_x=card_x,
                card_y=card_y,
                card_w=card_w,
                master_alpha=alpha,
                x_offset=x_off,
                reveal_p=rev_p,
            )
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        rc = proc.wait()
    except BaseException:
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.kill()
        proc.wait()
        tmp_mov.unlink(missing_ok=True)
        raise
    if rc != 0:
        tmp_mov.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed for {out_mov} rc={rc}")
    tmp_mov.replace(out_mov)
    return out_mov


def build_preview_sheet(
    frames: list[tuple[dict, Image.Image]],
    out_path: Path,
    *,
    card_x: int | None = None,
    card_y: int | None = None,
    card_w: int | None = None,
) -> Path:
    if not frames:
        raise ValueError("no frames for preview sheet")
    crops: list[Image.Image] = []
    for spec, fr in frames:
        cx, cy, cw = resolve_card_box(spec, top_x=card_x, top_y=card_y, top_w=card_w)
        ch = card_spec_height(spec, card_w=cw, reveal_p=1.0)
        x1 = max(0, cx - 36)
        y1 = max(0, cy - 24)
        x2 = min(W, cx + cw + 36)
        y2 = min(H, cy + ch + 32)
        crops.append(fr.crop((x1, y1, x2, y2)))
    tile_w = max(c.width for c in crops)
    tile_h = max(c.height for c in crops)
    cols = min(2, len(crops))
    rows = (len(crops) + cols - 1) // cols
    grid = Image.new("RGB", (tile_w * cols, tile_h * rows), (24, 30, 38))
    for idx, crop in enumerate(crops):
        r, c = divmod(idx, cols)
        tile = Image.new("RGBA", (tile_w, tile_h), (28, 36, 46, 255))
        tile.alpha_composite(crop, ((tile_w - crop.width) // 2, (tile_h - crop.height) // 2))
        grid.paste(tile.convert("RGB"), (c * tile_w, r * tile_h))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.suffix.lower() in {".jpg", ".jpeg"}:
        grid.save(out_path, quality=92, subsampling=0)
    else:
        grid.save(out_path)
    return out_path


def render_from_spec(
    spec_path: Path,
    out_root: Path,
    *,
    static_only: bool = False,
    full_duration: bool = False,
    register_media_dir: Path | None = None,
    fade_out: float = 0.35,
) -> dict:
    data = json.loads(spec_path.read_text(encoding="utf-8"))
    cards = list(data.get("cards") or [])
    if not cards:
        raise SystemExit(f"{spec_path} 里没有 cards 定义")

    total_cats = data.get("total_categories")
    top_x = int(data["card_x"]) if data.get("card_x") is not None else None
    top_y = int(data["card_y"]) if data.get("card_y") is not None else None
    top_w = int(data["card_w"]) if data.get("card_w") is not None else None

    for card in cards:
        cx, cy, cw = resolve_card_box(card, top_x=top_x, top_y=top_y, top_w=top_w)
        issues = validate_card_safe_zone(card, cx, cy, cw)
        if issues:
            raise SystemExit(f"卡片 {card.get('stem')} 越过安全区：" + "；".join(issues))
        for wmsg in _check_card_text_fit(card, total_categories=total_cats, card_w=cw):
            print(f"[warn] {wmsg}", file=sys.stderr)

    static_dir = out_root / "static"
    anim_dir = out_root / "animated"
    prev_dir = out_root / "preview"
    static_dir.mkdir(parents=True, exist_ok=True)
    prev_dir.mkdir(parents=True, exist_ok=True)

    previews: list[tuple[dict, Image.Image]] = []
    mov_paths: list[tuple[dict, Path]] = []

    for card in cards:
        stem = str(card["stem"])
        cx, cy, cw = resolve_card_box(card, top_x=top_x, top_y=top_y, top_w=top_w)
        fr = draw_card(card, total_categories=total_cats, card_x=cx, card_y=cy, card_w=cw)
        png = static_dir / f"{stem}.png"
        fr.save(png)
        previews.append((card, fr))
        if not static_only:
            mov = anim_dir / f"{stem}-alpha.mov"
            render_entrance_mov(
                card,
                mov,
                total_categories=total_cats,
                card_x=cx,
                card_y=cy,
                card_w=cw,
                full_duration=full_duration,
            )
            mov_paths.append((card, mov))
            print(f"[animated] {mov.name} ({mov.stat().st_size / 1024:.1f} KB, hold_last={not full_duration})")

    sheet = build_preview_sheet(previews, prev_dir / "cards-preview.jpg", card_x=top_x, card_y=top_y, card_w=top_w)
    print(f"[preview] {sheet}")

    if register_media_dir is not None and not static_only:
        table = edl.load_media(register_media_dir)
        dur = edl.program_duration(table)
        registered = 0
        for card, mov in mov_paths:
            if card.get("start_s") is None or card.get("end_s") is None:
                continue
            rel = media_layout.rel_media_path(mov, register_media_dir)
            ov = {
                "asset": rel,
                "program_start_s": float(card["start_s"]),
                "program_end_s": float(card["end_s"]),
                "role": "graphic",
                "hold_last": not full_duration,
                "fade_out": fade_out if not full_duration else None,
            }
            if card.get("sfx") is not None:
                ov["sfx"] = bool(card["sfx"])
            table = edl.add_overlay(table, ov, expect_duration_s=dur)
            registered += 1
        problems = edl.validate(table, require_frozen=False, check_subs_stale=False)
        if problems:
            raise SystemExit("卡片入表后时间表校验失败：" + "；".join(problems))
        edl.save(register_media_dir, table)
        print(f"[register] 已写入 {registered} 条动效卡片到 logs/program.json（hold_last={not full_duration}）")

    return {"preview": str(sheet), "count": len(cards)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--spec", required=True, help="卡片定义 JSON（如 <media>/overlays/cards.json）")
    ap.add_argument("--out-dir", help="输出根目录（默认 --spec 所在目录）")
    ap.add_argument("--static-only", action="store_true", help="只出静态 PNG 与预览拼图，不编码 .mov")
    ap.add_argument("--full-duration", action="store_true", help="按整段时长渲染完整 .mov（默认只渲 ~1.1s 入场配 hold_last）")
    ap.add_argument("--register", action="store_true", help="渲染完直接写入 --media-dir 的 logs/program.json")
    ap.add_argument("--media-dir", help="配合 --register 使用的媒体目录")
    ap.add_argument("--fade-out", type=float, default=0.35, help="hold-last 模式下末段淡出秒数（默认 0.35）")
    args = ap.parse_args(argv)

    spec_path = Path(args.spec).expanduser().resolve()
    out_root = Path(args.out_dir).expanduser().resolve() if args.out_dir else spec_path.parent
    media_dir = Path(args.media_dir).expanduser().resolve() if args.media_dir else None
    if args.register and args.static_only:
        raise SystemExit("--static-only 不能与 --register 同传（静态预览不生成 .mov，不会写入 program.json）")
    if args.register and media_dir is None:
        raise SystemExit("--register 需要同时传 --media-dir")
    render_from_spec(
        spec_path,
        out_root,
        static_only=args.static_only,
        full_duration=args.full_duration,
        register_media_dir=media_dir,
        fade_out=args.fade_out,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
