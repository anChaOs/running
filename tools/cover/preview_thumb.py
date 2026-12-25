#!/usr/bin/env python3
"""封面手机信息流小图自检拼图（320px 宽 + 平台右下角时长角标模拟 + 三分线参考）。

供 p3-cover 阶段在交稿前一键生成小图自检图，Agent 用 read_file 亲眼核对：
  1. 320px 手机信息流尺寸下，封面句是否一眼可读、不糊不挤
  2. 钩子文字或关键人物部位是否被 B 站 / YouTube 右下角时长角标遮挡
  3. 人物眼睛是否靠近三分线，三比例构图是否协调

用法：
  python tools/cover/preview_thumb.py \
    --out ~/Movies/running-content/YYYY-MM-DD-slug/cover-work/thumb-qc.jpg \
    --duration 18:46 \
    ~/Movies/running-content/YYYY-MM-DD-slug/cover-candidates/*.jpg
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

REPO = Path(__file__).resolve().parents[2]
DEFAULT_FONT = REPO / "tools/hud/fonts/SourceHanSansSC-Heavy.otf"
THUMB_W = 320
PAD = 20
HEADER_H = 34
BG_COLOR = (22, 24, 28)
CARD_BG = (34, 38, 44)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if DEFAULT_FONT.is_file():
        return ImageFont.truetype(str(DEFAULT_FONT), size)
    return ImageFont.load_default()


def render_thumb_tile(
    path: Path,
    *,
    thumb_w: int = THUMB_W,
    duration_badge: str = "18:46",
    show_guides: bool = True,
) -> Image.Image:
    """把单张封面缩到手机信息流宽度并叠加平台 UI 遮挡模拟。"""
    with Image.open(path) as raw_img:
        src = raw_img.convert("RGBA")
    orig_w, orig_h = src.size
    thumb_h = max(1, int(round(orig_h * thumb_w / orig_w)))
    thumb = src.resize((thumb_w, thumb_h), Image.Resampling.LANCZOS)

    overlay = Image.new("RGBA", (thumb_w, thumb_h), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)

    if show_guides:
        guide = (255, 255, 255, 70)
        for frac in (1 / 3, 2 / 3):
            gx = int(round(thumb_w * frac))
            gy = int(round(thumb_h * frac))
            od.line([(gx, 0), (gx, thumb_h)], fill=guide, width=1)
            od.line([(0, gy), (thumb_w, gy)], fill=guide, width=1)

    # 模拟 B 站 / YouTube 右下角时长角标（红框提醒该区不可放钩子字）
    if duration_badge:
        bf = _load_font(12)
        bb = od.textbbox((0, 0), duration_badge, font=bf)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        pw, ph = tw + 12, th + 8
        bx2 = thumb_w - 8
        by2 = thumb_h - 8
        bx1 = bx2 - pw
        by1 = by2 - ph
        od.rounded_rectangle(
            [bx1, by1, bx2, by2],
            radius=4,
            fill=(0, 0, 0, 195),
            outline=(255, 110, 90, 210),
            width=1,
        )
        od.text(
            (bx1 + (pw - tw) / 2 - bb[0], by1 + (ph - th) / 2 - bb[1]),
            duration_badge,
            font=bf,
            fill=(255, 255, 255, 245),
        )

    composed = Image.alpha_composite(thumb, overlay).convert("RGB")
    tile = Image.new("RGB", (thumb_w, thumb_h + HEADER_H), CARD_BG)
    td = ImageDraw.Draw(tile)
    ratio = orig_w / orig_h
    label = f"{path.name}  ({orig_w}x{orig_h}, {ratio:.2f})"
    if len(label) > 42:
        label = path.name[:24] + "… " + f"({orig_w}x{orig_h})"
    td.text((8, 9), label, font=_load_font(12), fill=(235, 238, 244))
    tile.paste(composed, (0, HEADER_H))
    return tile


def build_thumb_sheet(
    images: list[Path],
    out_path: Path,
    *,
    thumb_w: int = THUMB_W,
    duration_badge: str = "18:46",
    show_guides: bool = True,
    cols: int = 2,
) -> Path:
    if not images:
        raise ValueError("at least one cover image is required")
    tiles = [
        render_thumb_tile(p, thumb_w=thumb_w, duration_badge=duration_badge, show_guides=show_guides)
        for p in images
    ]
    n_cols = max(1, min(cols, len(tiles)))
    rows = [tiles[i : i + n_cols] for i in range(0, len(tiles), n_cols)]
    row_heights = [max(t.height for t in row) for row in rows]
    sheet_w = PAD + n_cols * (thumb_w + PAD)
    sheet_h = PAD + sum(h + PAD for h in row_heights)
    sheet = Image.new("RGB", (sheet_w, sheet_h), BG_COLOR)
    y = PAD
    for row, rh in zip(rows, row_heights):
        x = PAD
        for tile in row:
            sheet.paste(tile, (x, y))
            x += thumb_w + PAD
        y += rh + PAD
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, quality=92)
    return out_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("images", nargs="+", help="待自检的封面图路径（16:9 / 4:3 / 3:4 或候选图）")
    ap.add_argument("--out", required=True, help="输出小图自检拼图路径（如 cover-work/thumb-qc.jpg）")
    ap.add_argument("--width", type=int, default=THUMB_W, help=f"信息流小图宽度（默认 {THUMB_W}px）")
    ap.add_argument("--duration", default="18:46", help="模拟右下角时长角标文字（空串则不画）")
    ap.add_argument("--no-guides", action="store_true", help="不画三分线参考")
    ap.add_argument("--cols", type=int, default=2, help="拼图列数（默认 2）")
    args = ap.parse_args(argv)

    paths = [Path(p).expanduser().resolve() for p in args.images]
    missing = [str(p) for p in paths if not p.is_file()]
    if missing:
        raise SystemExit("找不到封面图：" + ", ".join(missing))
    out = build_thumb_sheet(
        paths,
        Path(args.out).expanduser().resolve(),
        thumb_w=args.width,
        duration_badge=args.duration,
        show_guides=not args.no_guides,
        cols=args.cols,
    )
    print(f"wrote {out} ({len(paths)} cover(s), {args.width}px feed simulation)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
