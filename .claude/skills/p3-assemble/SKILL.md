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
.venv/bin/python tools/assemble/preview_episode.py \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
  --dry-run

.venv/bin/python tools/assemble/preview_episode.py \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
```

- 正式执行后自动写 `review-preview` 墙钟并标 `logs/todo.md` 的 `preview: done`；跑完立刻核对清单。
- `subtitles.txt` 还没写不要传 `--subtitles`；不要在成片旁边留同名 `.srt`。
- 打开方式遵循 `p3-episode` 协议（先问再开；IINA 用 `--no-stdin` 与 `-- --sub-files=`，不用 `--mpv-sub-file`；本机无 mpv 不算失败）。

## 核对与下一步

预览用于听旁白和检查是否缺段（接缝、HUD、贴图和烧字在最终片上抽帧）。确认无明显缺段后在 `assets.md` 写 `preview: done`、`qc: done`（仅代表审片核对，不代表字幕确认）。

> 下一步走 `/p3-subs` 转写与校对（对口型前冻结时间表，期间立刻并行跑 `--prep-alpha -j 6` 与 `--measure-only`）。

## 可选：成片后无损混入 BGM

用户需要给最终成片加 BGM 时，在 `final_export.py --confirmed` 之后单独处理音频轨，**严禁重编码视频流**：

- 用 `-c:v copy -c:a aac -b:a 192k -movflags +faststart` 混音，尾部接 `alimiter` 压真峰值 `<= -1.0 dBTP`，保持全片约 `-16 LUFS`。
- **防止户外跑步/人群声把 BGM 压死**：不能只看标称 `volume`，必须用 `ebur128` 实测闪避后的 `bgm_ducked` 实际响度——嘈杂跑步段目标 **`-28 ~ -30 LUFS`**（比 `-16 LUFS` 主轨低 `12–14 dB`），安静口播段目标 **`-30 ~ -32 LUFS`**；侧链支路先过 `highpass=f=300,lowpass=f=3000` 并抬高阈值（如 `threshold=0.15`），避免 `dynaudnorm` 抬高的脚步/风声/人群声全程误触发闪避。
- 比赛 Vlog 中含现场音乐的段落（奏国歌、赛道加油歌、终点冲刺音响）默认**不加 BGM**，保留原生现场氛围。
- 替换正式成片前，截取跑中 BGM 段、安静 BGM 段与留白现场音段各 10–15s MP3 实际试听确认平衡。
