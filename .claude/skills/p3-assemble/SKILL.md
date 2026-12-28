---
name: p3-assemble
description: 按 logs/program.json 写一份 mpv 审片播放清单 review-preview.edl（不拼预览 mp4、不重编码、不渲 HUD）。用户说预览、拼画面、assemble 时用。最终导出走 final_export.py --confirmed。
---

# 画面预览

本步遵守 `p3-episode` 全局协议（进度门闩、墙钟日志与不自动开播放器）。有 `logs/program.json` 时，预览**只写 mpv EDL 播放清单**，不拼预览 mp4、不渲 HUD、不烧字幕、不修响度。没有该表时才退回旧路径（拼已有 `*-hud-preview.mp4`），不要为走旧路径去补渲预览。

## 前置

- `logs/program.json` 已完成 `source_sync`、句间刀、冷开场和贴图入表，且 `logs/todo.md` 的 `layout: done`（否则脚本拒绝）
- 不要为了预览先做 `*-close-stats.mp4`，也不要触碰 `*-run-final.mp4` 或 `upload/`

## 生成审片播放清单

产物：`~/Movies/running-content/YYYY-MM-DD-slug/preview/YYYY-MM-DD-review-preview.edl`（分类目录下写进 `preview/` 并引用 `../raw/...`，整夹搬走仍可播；旧平铺目录兼容写根）。

```bash
python tools/assemble/preview_episode.py \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
  --dry-run

python tools/assemble/preview_episode.py \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
```

- 正式执行后自动写 `review-preview` 墙钟并标 `logs/todo.md` 的 `preview: done`；跑完立刻核对清单。
- `subtitles.txt` 还没写不要传 `--subtitles`；不要在成片旁边留同名 `.srt`。
- 打开方式遵循 `p3-episode` 协议（先问再开；IINA 用 `--no-stdin` 与 `-- --sub-files=`，不用 `--mpv-sub-file`；本机无 mpv 不算失败）。

## 核对与下一步

预览用于听旁白和检查是否缺段（接缝、HUD、贴图和烧字在最终片上抽帧）。确认无明显缺段后在 `assets.md` 写 `preview: done`、`qc: done`（仅代表审片核对，不代表字幕确认）。

> 下一步走 `/p3-subs` 转写与校对（交稿停门期间后台并行跑 HUD 透明层与音频降噪 `prep`）。

## 可选：加 BGM

常规口播加 BGM 优先走 `tools/audio/pipeline.py finalize`，支持 `--bgm-auto story|steady|interval`（按章节自动编排 `~/Movies/running-content/.bgm/` 曲库）、`--bgm-plan <json>`、`--bgm <音频>`（可配 `--bgm-start` 单段置入与 `--bgm-duck-db` 说话压低）以及 `--no-bgm` 一键关闭；在响度校准前完成混音与频段让路。若需对已导出成片临时补 BGM 或比赛现场分段混音，可在成片后用 `-c:v copy -c:a aac -b:a 192k` 无损换轨，保持全片约 `-16 LUFS`、真峰值 `<= -1.0 dBTP`，含现场音乐段落留白，替换前抽段试听。
