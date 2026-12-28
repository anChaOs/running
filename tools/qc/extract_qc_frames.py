#!/usr/bin/env python3
"""成片高风险帧自动抽帧 + 质检拼图（供 p3-qc 多模态 Agent 视觉验收）。

自动读 logs/program.json 与 episodes/<slug>/subtitles.txt，精准定位全片最易出画面问题的时刻：
  1. HUD 首现帧（查对齐、是否挡脸）
  2. 像素最宽字幕 Top 2（优先挑落在 HUD 跑中段的最宽行，实测是否撞左下跑鞋栏或出画）
  3. wind 甩镜接缝正中帧（最多 4 处，查黑边、帧撕裂、切进半句）
  4. 动效卡片 / 数据贴图稳定展示帧（最多 4 处，查遮脸、压字幕、压 HUD）
  5. close 收尾段代表帧（查尾段画面与数据贴图）

输出单帧到 <media>/qc/ 并拼出一张带时间戳与检查项标题的 <media>/qc/qc-sheet.jpg，
Agent 只需一次 read_file 即可完成全局视觉审片，发现异常再单看对应原尺寸单帧。

用法：
  python tools/qc/extract_qc_frames.py \
    --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
    --episode-dir episodes/YYYY-MM-DD-slug
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

TOOLS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = TOOLS_DIR.parent
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(TOOLS_DIR / "subs"))

import program_edl as edl  # noqa: E402
import subs_core as sc  # noqa: E402
import txt_to_ass  # noqa: E402

DEFAULT_FONT = TOOLS_DIR / "hud/fonts/SourceHanSansSC-Heavy.otf"
TILE_W = 960
TILE_H = 540
BANNER_H = 54
SHEET_PAD = 16


@dataclass(frozen=True)
class QCShot:
    time_s: float
    tag: str
    title: str
    detail: str
    priority: int = 5


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if DEFAULT_FONT.is_file():
        return ImageFont.truetype(str(DEFAULT_FONT), size)
    return ImageFont.load_default()


def _evenly_pick(items: list, limit: int) -> list:
    if len(items) <= limit:
        return list(items)
    if limit <= 1:
        return [items[0]]
    step = (len(items) - 1) / (limit - 1)
    indices = sorted({int(round(i * step)) for i in range(limit)})
    return [items[i] for i in indices]


def _hud_ranges(table: dict) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for seg in table.get("program") or []:
        if seg.get("hud"):
            start = float(seg["program_start_s"])
            dur = float(seg["src_end_s"]) - float(seg["src_start_s"])
            if dur > 0:
                out.append((start, start + dur))
    return out


def _in_ranges(t: float, ranges: list[tuple[float, float]]) -> bool:
    return any(a <= t <= b for a, b in ranges)


def plan_qc_shots(
    table: dict,
    cues: list[sc.Cue] | None = None,
    *,
    max_seams: int = 4,
    max_overlays: int = 4,
    max_wide_subs: int = 2,
) -> list[QCShot]:
    """按 program.json + 字幕确定性算出最高风险的抽帧时间点。"""
    program = table.get("program") or []
    total = edl.program_duration(table) if program else 0.0
    if total <= 0:
        return []

    def clamp(t: float) -> float:
        lo = min(0.05, total / 4.0)
        hi = max(lo, total - 0.05)
        return round(max(lo, min(hi, float(t))), 3)

    shots: list[QCShot] = []
    hud_segs = [s for s in program if s.get("hud")]
    hud_iv = _hud_ranges(table)

    # 1. HUD 首现帧
    if hud_segs:
        first = hud_segs[0]
        dur = float(first["src_end_s"]) - float(first["src_start_s"])
        t = clamp(float(first["program_start_s"]) + min(1.5, dur / 2.0))
        shots.append(
            QCShot(
                time_s=t,
                tag="hud-entry",
                title="HUD 首现",
                detail="查左列 HUD 对齐、顶部进度条与是否遮脸",
                priority=1,
            )
        )

    # 2. 像素最宽字幕 Top N（按相对本段安全宽的超出量排序，既抓 HUD 段擦线，也不漏无 HUD 段出画）
    if cues:
        scored: list[tuple[float, float, int, float, sc.Cue]] = []
        for c in cues:
            mid = clamp((c.start + c.end) / 2.0)
            w_px = txt_to_ass.max_line_width_px(c.text)
            in_hud = 1 if _in_ranges(mid, hud_iv) else 0
            avail = txt_to_ass.safe_width_px(hud_safe=bool(in_hud))
            excess = w_px - avail
            scored.append((excess, w_px, in_hud, mid, c))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        picked_subs: list[tuple[float, float, int, float, sc.Cue]] = []
        for item in scored:
            if len(picked_subs) >= max_wide_subs:
                break
            if any(abs(item[3] - prev[3]) < 2.0 for prev in picked_subs):
                continue
            picked_subs.append(item)
        for idx, (_excess, w_px, in_hud, mid, c) in enumerate(picked_subs, 1):
            ov = txt_to_ass.overflow_kind(c.text)
            if ov == "frame":
                risk = "出画风险"
            elif ov == "hud" and in_hud:
                risk = "撞HUD风险"
            else:
                risk = "安全宽"
            zone = "HUD段" if in_hud else "无HUD段"
            preview_txt = c.text if len(c.text) <= 18 else c.text[:17] + "…"
            shots.append(
                QCShot(
                    time_s=mid,
                    tag=f"sub-wide-{idx}",
                    title=f"最宽字幕#{idx} ({int(round(w_px))}px/{risk})",
                    detail=f"[{zone}] 「{preview_txt}」",
                    priority=1,
                )
            )

    # 3. wind 甩镜接缝中点
    wind_tr = [tr for tr in (table.get("transitions") or []) if tr.get("type") == "wind"]
    for idx, tr in enumerate(_evenly_pick(wind_tr, max_seams), 1):
        t = clamp(float(tr["at_program_s"]))
        dur_s = float(tr.get("duration_s", edl.WIND_S))
        shots.append(
            QCShot(
                time_s=t,
                tag=f"seam-{idx}",
                title=f"甩镜接缝#{idx} ({dur_s:.2f}s)",
                detail=f"before={tr.get('before_id', '?')} 查黑边/撕裂/切半句",
                priority=2,
            )
        )

    # 4. 动效卡片 / 数据贴图稳定帧
    overlays = list(table.get("overlays") or [])
    for idx, ov in enumerate(_evenly_pick(overlays, max_overlays), 1):
        start = float(ov["program_start_s"])
        end = float(ov["program_end_s"])
        fade_in = float(ov.get("fade_in") or 0.0)
        steady_offset = min(fade_in + 1.2, max(0.0, (end - start) * 0.5))
        t = clamp(start + steady_offset)
        asset_name = Path(str(ov.get("asset", "overlay"))).name
        shots.append(
            QCShot(
                time_s=t,
                tag=f"overlay-{idx}",
                title=f"贴图#{idx} ({ov.get('role') or 'overlay'})",
                detail=f"{asset_name} 查遮脸/压字幕/避让HUD",
                priority=2,
            )
        )

    # 5. 收尾 close 段代表帧
    close_segs = [s for s in program if s.get("type") == "close"]
    if close_segs:
        last = close_segs[-1]
        dur = float(last["src_end_s"]) - float(last["src_start_s"])
        t = clamp(float(last["program_start_s"]) + dur * 0.5)
        shots.append(
            QCShot(
                time_s=t,
                tag="close-mid",
                title="收尾段",
                detail="查停表画面、字幕与收尾数据贴图",
                priority=3,
            )
        )

    # 按优先级去重（间隔 < 0.4s 留高优先级），再按时间升序返回
    kept: list[QCShot] = []
    for shot in sorted(shots, key=lambda s: (s.priority, s.time_s)):
        if any(abs(shot.time_s - k.time_s) < 0.4 for k in kept):
            continue
        kept.append(shot)
    kept.sort(key=lambda s: s.time_s)
    return kept


def _fmt_mmss_tag(t: float) -> str:
    m, s = divmod(max(0.0, t), 60.0)
    return f"{int(m):02d}m{int(s):02d}s"


def extract_frames(video: Path, shots: list[QCShot], out_dir: Path) -> list[tuple[QCShot, Path]]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("找不到 ffmpeg，无法抽帧")
    out_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[tuple[QCShot, Path]] = []
    for idx, shot in enumerate(shots, 1):
        dst = out_dir / f"{idx:02d}-{shot.tag}-{_fmt_mmss_tag(shot.time_s)}.jpg"
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{shot.time_s:.3f}",
                "-i",
                str(video),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(dst),
            ],
            check=True,
        )
        if not dst.is_file():
            raise RuntimeError(f"ffmpeg did not output frame for {shot.tag} at {shot.time_s:.3f}s")
        extracted.append((shot, dst))
    return extracted


def build_contact_sheet(
    items: list[tuple[QCShot, Path]],
    out_path: Path,
    *,
    cols: int = 2,
    tile_w: int = TILE_W,
    tile_h: int = TILE_H,
) -> Path:
    if not items:
        raise ValueError("no frames to build contact sheet")
    n_cols = max(1, min(cols, len(items)))
    n_rows = (len(items) + n_cols - 1) // n_cols
    cell_h = BANNER_H + tile_h
    sheet_w = SHEET_PAD + n_cols * (tile_w + SHEET_PAD)
    sheet_h = SHEET_PAD + n_rows * (cell_h + SHEET_PAD)
    sheet = Image.new("RGB", (sheet_w, sheet_h), (18, 20, 24))
    f_title = _load_font(18)
    f_sub = _load_font(14)

    for idx, (shot, img_path) in enumerate(items):
        r, c = divmod(idx, n_cols)
        x = SHEET_PAD + c * (tile_w + SHEET_PAD)
        y = SHEET_PAD + r * (cell_h + SHEET_PAD)
        tile = Image.new("RGB", (tile_w, cell_h), (34, 38, 46))
        td = ImageDraw.Draw(tile)
        head = f"#{idx + 1:02d} [{sc.fmt_clock(shot.time_s)}] {shot.title}"
        td.text((12, 6), head, font=f_title, fill=(246, 239, 228))
        td.text((12, 30), shot.detail, font=f_sub, fill=(210, 194, 174))
        with Image.open(img_path) as raw_frame:
            frame = raw_frame.convert("RGB").resize((tile_w, tile_h), Image.Resampling.LANCZOS)
        tile.paste(frame, (0, BANNER_H))
        sheet.paste(tile, (x, y))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.suffix.lower() in {".jpg", ".jpeg"}:
        sheet.save(out_path, quality=90, subsampling=0)
    else:
        sheet.save(out_path)
    return out_path


def _find_final_video(media_dir: Path, explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not p.is_file():
            raise SystemExit(f"找不到成片视频：{p}")
        return p
    cands = sorted(media_dir.glob("*-run-final.mp4"))
    if cands:
        return cands[-1]
    upload_dir = media_dir / "upload"
    if upload_dir.is_dir():
        up_cands = sorted(upload_dir.glob("*.mp4"))
        if up_cands:
            return up_cands[-1]
    raise SystemExit(f"{media_dir} 下找不到 *-run-final.mp4 或 upload/*.mp4，请用 --video 指定")


def _find_subtitles(table: dict, episode_dir: str | None) -> Path | None:
    if episode_dir:
        p = Path(episode_dir).expanduser().resolve() / "subtitles.txt"
        return p if p.is_file() else None
    ep = str(table.get("episode") or "").strip()
    if not ep:
        return None
    cand = REPO_ROOT / "episodes" / ep / "subtitles.txt"
    return cand if cand.is_file() else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--media-dir", required=True, help="媒体目录 ~/Movies/running-content/YYYY-MM-DD-slug")
    ap.add_argument("--episode-dir", help="本期仓库目录 episodes/YYYY-MM-DD-slug（默认按 program.json 推断）")
    ap.add_argument("--video", help="最终成片路径（默认自动找 *-run-final.mp4）")
    ap.add_argument("--out-dir", help="抽帧输出目录（默认 <media-dir>/qc）")
    ap.add_argument("--dry-run", action="store_true", help="只输出抽帧计划与 qc-plan.json，不调用 ffmpeg")
    args = ap.parse_args(argv)

    media_dir = Path(args.media_dir).expanduser().resolve()
    table = edl.load_media(media_dir)
    subs_path = _find_subtitles(table, args.episode_dir)
    cues = sc.load_any(subs_path) if subs_path else []
    shots = plan_qc_shots(table, cues)
    if not shots:
        raise SystemExit("时间表为空，无法生成 QC 抽帧计划")

    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else (media_dir / "qc")
    out_dir.mkdir(parents=True, exist_ok=True)
    plan_path = out_dir / "qc-plan.json"
    plan_path.write_text(
        json.dumps([asdict(s) for s in shots], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    print(f"QC 抽帧计划（共 {len(shots)} 帧，plan={plan_path}）：")
    for idx, s in enumerate(shots, 1):
        print(f"  #{idx:02d} {sc.fmt_clock(s.time_s)}  [{s.tag}] {s.title} — {s.detail}")

    if args.dry_run:
        return 0

    video = _find_final_video(media_dir, args.video)
    extracted = extract_frames(video, shots, out_dir)
    sheet_path = build_contact_sheet(extracted, out_dir / "qc-sheet.jpg")
    print(f"已输出拼图：{sheet_path}（请用 read_file 审图；发现异常再放大对应单帧）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
