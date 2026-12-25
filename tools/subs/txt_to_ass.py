#!/usr/bin/env python3
"""把 subtitles.txt 收成烧字 ASS。

官方烧字样式从 export-spec.json 的 subtitle 读，不另起一套：
Source Han Sans SC Heavy / Fontsize / Spacing（ASS \\fsp，中文也加字距）/ Outline 3 / MarginV。
已发布成片里烧过的旧字幕不回改；之后的导出用这份默认。
不进 git。默认写在 txt 旁边。--media-dir 再拷到媒体目录。
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from export_spec import FINAL_SPEC  # noqa: E402
from txt_to_subs import parse_txt  # noqa: E402


# Style 行里的左右边距与左列 HUD 安全边界（默认 HUD 左列 x=40..290，底鞋栏 y=910..966，
# 与底居中字幕 y≈900..980 同带；居中字幕须留出 HUD 右缘 + 20px 呼吸距，避免压住跑鞋栏）。
MARGIN_L = 80
MARGIN_R = 80
HUD_RIGHT_EDGE = 290
HUD_SAFE_GAP = 20
HUD_SAFE_X = HUD_RIGHT_EDGE + HUD_SAFE_GAP  # 310px


# 字幕坐标和字面从统一成片规格读取，切到 4K 时只改 export-spec.json。
def _header() -> str:
    spec = FINAL_SPEC
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {spec.timeline.width}
PlayResY: {spec.timeline.height}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Source Han Sans SC Heavy,{spec.subtitle.font_size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,{spec.subtitle.spacing},0,1,3,0,2,{MARGIN_L},{MARGIN_R},{spec.subtitle.margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


HEADER = _header()


def glyph_em(ch: str) -> float:
    """粗体中文按全角估，ASCII 按半宽估。用来判断会不会撞 HUD 或顶出画面，不是排版引擎。"""
    if ch == " ":
        return 0.33
    if ord(ch) < 128:
        return 0.55
    return 1.0


def line_width_px(text: str, font_size: int | None = None, spacing: int | None = None) -> float:
    spec = FINAL_SPEC
    fs = spec.subtitle.font_size if font_size is None else font_size
    sp = spec.subtitle.spacing if spacing is None else spacing
    body = text.replace("\\N", "")
    if not body:
        return 0.0
    width = sum(glyph_em(ch) * fs for ch in body)
    width += sp * (len(body) - 1)
    return width


def safe_width_px(*, hud_safe: bool = True) -> int:
    """居中单行字幕最大安全宽：有左列 HUD 时对称避开 x=0..310（1300px），无 HUD 时避开左右边距（1760px）。"""
    width = FINAL_SPEC.timeline.width
    if hud_safe:
        return width - 2 * HUD_SAFE_X
    return width - MARGIN_L - MARGIN_R


def max_line_width_px(text: str, font_size: int | None = None, spacing: int | None = None) -> float:
    """按 \\N / \\n 拆行后取最长一行的估算像素宽，与 overflow_kind 口径一致。"""
    parts = [p for p in text.replace("\\N", "\n").split("\n") if p]
    if not parts:
        return 0.0
    return max(line_width_px(part, font_size=font_size, spacing=spacing) for part in parts)


def overflow_kind(text: str) -> str | None:
    """返回单行宽度风险级别：'frame'（顶出左右安全边 >1760px）/ 'hud'（居中会撞左列 HUD >1300px）/ None。"""
    frame_avail = safe_width_px(hud_safe=False)
    hud_avail = safe_width_px(hud_safe=True)
    max_w = max_line_width_px(text)
    if max_w <= 0.0:
        return None
    if max_w > frame_avail:
        return "frame"
    if max_w > hud_avail:
        return "hud"
    return None


def line_overflows(text: str, *, hud_safe: bool = True) -> bool:
    """默认字号 80、字距 3 下，单行是否超过安全宽（默认按 HUD 安全宽 1300px，即约 15 个全角汉字）。"""
    kind = overflow_kind(text)
    if kind is None:
        return False
    return True if hud_safe else (kind == "frame")


def escape_ass_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def render_ass(cues: list[tuple[str, str, str]]) -> str:
    lines = [
        f"Dialogue: 0,{start},{end},Default,,0,0,0,,{escape_ass_text(text)}"
        for start, end, text in cues
    ]
    return HEADER + "\n".join(lines) + "\n"


def write_ass(path: Path, cues: list[tuple[str, str, str]]) -> None:
    path.write_text(render_ass(cues), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert subtitles.txt into burn-in ASS (existing episode style).")
    parser.add_argument("--txt", required=True, help="episodes/.../subtitles.txt")
    parser.add_argument("--ass", help="输出 ASS。默认写在 txt 旁边（本地导出，不进 git）")
    parser.add_argument("--media-dir", help="再拷一份到媒体目录 subtitles.ass。"
                        "传 auto = ~/Movies/running-content/<期名>")
    args = parser.parse_args()

    txt = Path(args.txt).expanduser().resolve()
    if not txt.is_file():
        raise SystemExit(f"txt not found: {txt}")
    cues = parse_txt(txt)
    ass_path = Path(args.ass).expanduser().resolve() if args.ass else txt.with_suffix(".ass")
    write_ass(ass_path, cues)
    print(f"cues={len(cues)}")
    print(f"Wrote {ass_path}")
    if args.media_dir:
        media = (Path.home() / "Movies/running-content" / txt.parent.name if args.media_dir == "auto"
                 else Path(args.media_dir).expanduser().resolve())
        if not media.is_dir():
            raise SystemExit(f"media dir not found: {media}")
        target = media / "subtitles.ass"
        if target.resolve() != ass_path:
            shutil.copyfile(ass_path, target)
            print(f"Copied {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
