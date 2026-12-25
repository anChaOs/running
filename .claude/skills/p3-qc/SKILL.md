---
name: p3-qc
description: 核对审片播放清单或对最终成片抽帧验收（final-qc）。默认预览核对在 p3-assemble 完成；用户说再核对、抽帧、QC、审片、接缝不对时用。只写 qc / final-qc；episode status 的 edited 由 p3-subs 写。
---

# 成片核对

默认预览核对已在 `p3-assemble` 完成；本 skill 用于最终片抽帧验收（`final-qc`）或补充核对。遵守 `p3-episode` 全局协议（进度门闩与不自动开播放器）；本步不单记 `timeline.txt`。

## 两个阶段

- **预览核对**：看播放清单 `preview/YYYY-MM-DD-review-preview.edl`（旧期在根目录，不带 HUD 和烧字），听旁白、查缺段；通过后 `assets.md` 写 `preview: done`、`qc: done`，核对 `logs/todo.md` 中 `preview: done`。
- **最终核对（`final-qc`）**：`final_export.py --confirmed` 跑完会做结构检查并标 `final-export: done`，但**不会标 `final-qc`**。确认 `final-export: done` 后，执行自动抽帧并用 `read_file` 亲眼验收：
  1. 跑高风险抽帧拼图（生成 `qc/qc-sheet.jpg` 及对应单帧）：
     ```bash
     python tools/qc/extract_qc_frames.py \
       --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
       --episode-dir episodes/YYYY-MM-DD-slug
     ```
  2. 用 `read_file` 审看 `qc/qc-sheet.jpg`（有疑点再放大看 `qc/` 单帧），核对字幕是否撞 HUD/出画、HUD 是否挡脸或偏时、甩镜接缝有无黑边/撕裂、贴图/卡片是否遮脸或压字幕（字号、码率、响度不在这里改）。
  3. 有问题改 `subtitles.txt`、`overlays/cards.json` 或 `logs/program.json` 重跑 `final_export.py --confirmed`（禁单独烧字或补跑响度）；通过后落账并直接进 `/p3-publish`：
     ```bash
     python tools/todo_list.py \
       --media-dir ~/Movies/running-content/YYYY-MM-DD-slug mark final-qc done
     ```

## 补充单帧抽帧命令（仅需定向放大某时刻时用，不抽不存在的预览 mp4）

```bash
mkdir -p ~/Movies/running-content/YYYY-MM-DD-slug/qc
ffmpeg -y -ss <秒> -i ~/Movies/running-content/YYYY-MM-DD-slug/YYYY-MM-DD-run-final.mp4 \
  -frames:v 1 ~/Movies/running-content/YYYY-MM-DD-slug/qc/<label>.jpg
```

成片旁不要留同名 `.srt`（会和烧字叠两层）。需开 IINA 审片时先问用户，同意后按 `p3-episode` 协议命令打开（可加 `--mpv-geometry=320x180-8+8`）。

## 完成后

- 还没字幕：`/p3-subs`（初稿 `subs: waiting-review` 立刻停门，后台并行 HUD 透明层与音频降噪）。
- 最终片抽帧通过、`final-qc: done`：直接走 `/p3-publish`。
