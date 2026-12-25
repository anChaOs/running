#!/usr/bin/env python3
"""破三实验室「暖墨沙」动效信息卡片统一渲染与入表工具。

声明式渲染与左列 HUD 统一视觉语言的透明信息卡片：
  - 复刻左列 HUD 的暖墨沙色板（#4D311E / #704E34 / #F6EFE4 / #E8C9A4）与 Source Han Sans SC Heavy
  - 强制安全区检查：避开左列 HUD（x >= 320）、左上地图（x >= 420 或 y >= 420）、顶轨（y >= 130）与底部字幕带（bottom <= 890）
  - 默认配合 hold_last 入表模式：只渲 ~1.1s 入场滑入与逐行展开透明 .mov（qtrle），
    导出时自动末帧定格至整段停留时长并做 alpha 淡出
  - 自动生成静态 PNG 与 2 列预览拼图（preview/cards-preview.jpg），供 Agent read_file 自检
  - 支持 --register 一键把所有卡片写入 logs/program.json（带 hold_last + fade_out + expect_duration）

JSON 规格示例（<media-dir>/overlays/cards.json）：
  {
    "total_categories": 4,
    "card_x": 1080,
    "card_y": 330,
    "card_w": 540,
    "cards": [
      {
        "stem": "lsd-01-benefits",
        "cat_idx": 1,
        "title": "01 吃胶三大好处",
        "accent": [232, 196, 142],
        "rows": [
          {"title": "稳住后程跑姿", "sub": "过 90 分钟补糖，心率不飘动作不散"}
        ],
        "start_s": 156.0,
        "end_s": 190.0
      }
    ]
  }
"""

from __future__ import annotations

import argparse
import json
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

# 安全区边界（1920x1080）：避开左列面板 (x=40..290)、左上地图 (x=40..400, y=40..400)、顶轨 (y=40..117)、底部字幕带 (y>=900)
SAFE_MIN_X = 320
MAP_SAFE_MAX_X = 420
MAP_SAFE_MAX_Y = 420
SAFE_MAX_X = 1880
SAFE_MIN_Y = 130
SAFE_MAX_BOTTOM = 890

# 默认中右落位（避开左列 HUD、底部字幕和右上平台水印）
DEFAULT_CARD_W = 540
DEFAULT_CARD_X = 1080
DEFAULT_CARD_Y = 330
CARD_R = 26

# 暖墨沙色板（与 HUD 模板一致）
PANEL_BG = (77, 49, 30)       # #4D311E
PILL_BG = (112, 78, 52)       # #704E34
ROW_BG = (93, 62, 39)
SAND_LIGHT = (246, 239, 228)  # #F6EFE4
SAND_MID = (232, 201, 164)    # #E8C9A4
WHITE = (255, 255, 255)
DEFAULT_ACCENT = (232, 196, 142)

HEADER_H = 112
ROW_H = 70
ROW_GAP = 12
BOTTOM_PAD = 24

_FONT_CACHE: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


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


def card_height(row_count: int, reveal_p: float = 1.0) -> int:
    if row_count <= 0:
        return HEADER_H + BOTTOM_PAD
    prev = row_count - 1
    current_alloc = int(round((ROW_H + (ROW_GAP if prev > 0 else 0)) * reveal_p))
    return HEADER_H + prev * (ROW_H + ROW_GAP) - (ROW_GAP if prev > 0 else 0) + current_alloc + BOTTOM_PAD


def validate_safe_zone(card_x: int, card_y: int, card_w: int, row_count: int) -> list[str]:
    """校验卡片是否落在 HUD / 顶轨 / 底部字幕安全区内，返回问题列表。"""
    problems: list[str] = []
    h = card_height(row_count, reveal_p=1.0)
    if card_x < SAFE_MIN_X:
        problems.append(f"card_x={card_x} < {SAFE_MIN_X}（会侵入左列 HUD 区）")
    if card_x < MAP_SAFE_MAX_X and card_y < MAP_SAFE_MAX_Y:
        problems.append(f"card ({card_x},{card_y}) 侵入左上地图区（x<{MAP_SAFE_MAX_X} 且 y<{MAP_SAFE_MAX_Y}）")
    if card_x + card_w > SAFE_MAX_X:
        problems.append(f"card right={card_x + card_w} > {SAFE_MAX_X}（贴近右缘）")
    if card_y < SAFE_MIN_Y:
        problems.append(f"card_y={card_y} < {SAFE_MIN_Y}（会压到顶部进度条）")
    if card_y + h > SAFE_MAX_BOTTOM:
        problems.append(f"card bottom={card_y + h} > {SAFE_MAX_BOTTOM}（会压到底部字幕带，请减少行数或上移 card_y）")
    return problems


def _check_card_text_fit(
    card_spec: dict,
    *,
    total_categories: int | None,
    card_w: int,
) -> list[str]:
    """检测标题与行文是否超出卡片可用宽度，返回提醒列表。"""
    warnings: list[str] = []
    probe = ImageDraw.Draw(Image.new("RGBA", (16, 16)))
    stem = str(card_spec.get("stem") or "card")
    badge_text = str(card_spec.get("badge") or "")
    if not badge_text and card_spec.get("cat_idx") is not None and total_categories:
        badge_text = f"{card_spec['cat_idx']} / {total_categories}"
    badge_w = 0
    if badge_text:
        bb = probe.textbbox((0, 0), badge_text, font=get_font(15))
        badge_w = (bb[2] - bb[0]) + 24 + 12
    title_avail = card_w - 48 - 24 - badge_w
    tbb = probe.textbbox((0, 0), str(card_spec.get("title") or ""), font=get_font(42))
    if (tbb[2] - tbb[0]) > title_avail:
        warnings.append(f"{stem}: 标题「{card_spec.get('title')}」可能撞到右上角标或右缘（建议精简标题或加宽 card_w）")
    row_avail = card_w - 52 - 30 - 14
    for idx, row in enumerate(card_spec.get("rows") or [], 1):
        rt = str(row.get("title") or "")
        rbb = probe.textbbox((0, 0), rt, font=get_font(19))
        if (rbb[2] - rbb[0]) > row_avail:
            warnings.append(f"{stem} 第 {idx} 行标题超宽：「{rt}」")
        sub = str(row.get("sub") or "")
        if sub:
            sbb = probe.textbbox((0, 0), sub, font=get_font(13))
            if (sbb[2] - sbb[0]) > row_avail:
                warnings.append(f"{stem} 第 {idx} 行副标题超宽：「{sub}」")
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


def draw_card(
    card_spec: dict,
    *,
    total_categories: int | None = None,
    card_x: int = DEFAULT_CARD_X,
    card_y: int = DEFAULT_CARD_Y,
    card_w: int = DEFAULT_CARD_W,
    master_alpha: float = 1.0,
    x_offset: float = 0.0,
    reveal_p: float = 1.0,
) -> Image.Image:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    if master_alpha <= 0.001:
        return img

    rows = list(card_spec.get("rows") or [])
    ch_1x = card_height(len(rows), reveal_p=reveal_p)
    scale = 2
    pad = 18

    lw = (card_w + pad * 2) * scale
    lh = (ch_1x + pad * 2) * scale
    card = Image.new("RGBA", (lw, lh), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)

    ox = pad * scale
    oy = pad * scale
    cw = card_w * scale
    ch = ch_1x * scale
    cr = CARD_R * scale
    raw_accent = card_spec.get("accent") or DEFAULT_ACCENT
    accent = (int(raw_accent[0]), int(raw_accent[1]), int(raw_accent[2]))

    d.rounded_rectangle(
        [ox, oy, ox + cw, oy + ch],
        radius=cr,
        fill=rgba(PANEL_BG, 0.90 * master_alpha),
        outline=rgba(SAND_MID, 0.28 * master_alpha),
        width=max(1, int(1.5 * scale)),
    )
    d.rounded_rectangle(
        [ox + 26 * scale, oy + 24 * scale, ox + 36 * scale, oy + 76 * scale],
        radius=5 * scale,
        fill=rgba(accent, 0.96 * master_alpha),
    )
    d.text((ox + 48 * scale, oy + 20 * scale), str(card_spec["title"]), font=get_font(42 * scale), fill=rgba(WHITE, 0.98 * master_alpha))

    badge_text = str(card_spec.get("badge") or "")
    if not badge_text and card_spec.get("cat_idx") is not None and total_categories:
        badge_text = f"{card_spec['cat_idx']} / {total_categories}"
    if badge_text:
        f_badge = get_font(15 * scale)
        bb = d.textbbox((0, 0), badge_text, font=f_badge)
        bw = (bb[2] - bb[0]) + 24 * scale
        bh = 30 * scale
        bx2 = ox + cw - 24 * scale
        bx1 = bx2 - bw
        by1 = oy + 36 * scale
        d.rounded_rectangle([bx1, by1, bx2, by1 + bh], radius=15 * scale, fill=rgba(PILL_BG, 0.96 * master_alpha))
        d.text(
            (bx1 + (bw - (bb[2] - bb[0])) / 2 - bb[0], by1 + (bh - (bb[3] - bb[1])) / 2 - bb[1]),
            badge_text,
            font=f_badge,
            fill=rgba(SAND_LIGHT, master_alpha),
        )

    d.line([(ox + 26 * scale, oy + 96 * scale), (ox + cw - 26 * scale, oy + 96 * scale)], fill=rgba(SAND_MID, 0.20 * master_alpha), width=2)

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

    card_1x = card.resize((card_w + pad * 2, ch_1x + pad * 2), Image.Resampling.LANCZOS)
    px = int(round(card_x - pad + x_offset))
    py = int(round(card_y - pad))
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
    intro_dur = max(in_dur, reveal_start + reveal_dur) + 0.15  # ~1.10s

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
    card_x: int,
    card_y: int,
    card_w: int,
) -> Path:
    if not frames:
        raise ValueError("no frames for preview sheet")
    crops: list[Image.Image] = []
    for spec, fr in frames:
        cx = int(spec.get("card_x", card_x))
        cy = int(spec.get("card_y", card_y))
        cw = int(spec.get("card_w", card_w))
        ch = card_height(len(spec.get("rows") or []))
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
    grid.save(out_path, quality=92)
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
    card_x = int(data.get("card_x", DEFAULT_CARD_X))
    card_y = int(data.get("card_y", DEFAULT_CARD_Y))
    card_w = int(data.get("card_w", DEFAULT_CARD_W))

    for card in cards:
        cx = int(card.get("card_x", card_x))
        cy = int(card.get("card_y", card_y))
        cw = int(card.get("card_w", card_w))
        issues = validate_safe_zone(cx, cy, cw, len(card.get("rows") or []))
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
        cx = int(card.get("card_x", card_x))
        cy = int(card.get("card_y", card_y))
        cw = int(card.get("card_w", card_w))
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

    sheet = build_preview_sheet(previews, prev_dir / "cards-preview.jpg", card_x=card_x, card_y=card_y, card_w=card_w)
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
