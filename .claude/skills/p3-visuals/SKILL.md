---
name: p3-visuals
description: 动效信息卡片与视觉包装：为高信息密度段落生成暖墨沙透明 .mov 卡片并入表，避开 HUD、地图、字幕与人脸。用户说动效卡片、加贴图、信息图、视觉包装、overlays 时用。
---

# 视觉包装与动效卡片

用于原理拆解、对比、实验结论与间歇课表等高信息密度段落，遵守 `p3-episode` 全局协议。`tools/visuals/render_cards.py` 内置暖墨沙色板与安全区校验（避开左列 HUD、左上地图、顶轨与底部字幕；默认中右安全区，人物偏右时先抽帧再覆写单卡 `card_x`/`card_y`），按 `template` 选型：

- `list`（默认）：渐进知识拆解卡（多点逐行展开）
- `compare`：双列对比卡（A vs B，各自要点）
- `callout`：数据结论强调条（大字反常数字 + 结论/来源）
- `interval`：间歇课表三态进度卡（已完成 / 当前高亮 / 未开始 + 目标配速）

## 做法

1. **定卡位与精炼文案**：优先在 `force_align.py` 对齐后取 `subtitles.txt` 精确时间窗（冻结前入表则由 `expect_duration` 锁定）。主标题抓关键词、副标题一句短解释，多点展开用渐进累计行，不抄整段口播。
2. **写规格并静态预览自检**：将卡片 JSON 落到 `~/Movies/running-content/YYYY-MM-DD-slug/overlays/cards.json`（字段见 `render_cards.py` 文件头），先出静态图并用 `read_file` 审看 `overlays/preview/cards-preview.jpg`（查截断、错字与层级）：
   ```bash
   python tools/visuals/render_cards.py \
     --spec ~/Movies/running-content/YYYY-MM-DD-slug/overlays/cards.json \
     --static-only
   ```
3. **渲染入场 `.mov` 并入表**（默认短入场 + `hold_last`；给剪映用的整段自淡出加 `--full-duration` 且不加 `--register`）：
   ```bash
   python tools/visuals/render_cards.py \
     --spec ~/Movies/running-content/YYYY-MM-DD-slug/overlays/cards.json \
     --register \
     --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
   ```

## 完成后

在 `episodes/YYYY-MM-DD-slug/assets.md` 简要记卡片清单与时段，继续 `final_export.py --confirmed` 与 `/p3-qc` 抽帧验收。
