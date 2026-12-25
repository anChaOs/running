---
name: p3-visuals
description: 动效信息卡片与视觉包装：为知识拆解、对比、实验结论等高信息密度段落生成统一暖墨沙透明 .mov 卡片（配合 --hold-last 快速入表），并避开左列 HUD、底部字幕与人脸。用户说动效卡片、加贴图、信息图、视觉包装、overlays 时用。
---

# 视觉包装与动效卡片

跑步口播视频信息密度高的段落（原理拆解、多点对比、实验结论、配速/补给策略），用统一质感的透明信息卡片帮观众「边看边记住」，而不是只靠干听。本步不引入新的 `logs/todo.md` 人工等待点。

## 画面安全区（1920×1080，强约束）

- **左列 HUD 禁入区**：`x = 0..310`（含跑鞋栏、配速/心率、地图与 20px 呼吸距）
- **顶部进度轨禁入区**：`y = 0..129`
- **底部字幕禁入区**：`y >= 891`（底居中字幕在 `y ≈ 900..980`）
- **默认推荐落位**：中右区域 `x = 1080, y = 330, w = 540`（兼顾避开左列 HUD、底部字幕和右上平台水印；如某段人物明显偏右，可先抽一帧用 `read_file` 看构图再微调 `card_x` / `card_y`）

## 视觉规范（暖墨沙系统）

- 默认与左列 HUD 保持同一视觉语言：暖墨沙半透明底（`#4D311E`）、浅沙描边（`#E8C9A4`）、高对比白字（`Source Han Sans SC Heavy`）与按主题分层的强调色竖条。
- 卡片文字必须精炼：每行主标题抓关键词、副标题给一句极简解释，不把整段口播抄上屏幕；同一主题多点展开时优先用「渐进累计行」让观众顺着逻辑读。

## 标准做法（基于 `tools/visuals/render_cards.py`）

1. **选卡位与定时间戳**：
   - 若在 `force_align.py` 对齐之后制作，直接取校准后的 `subtitles.txt` 精确口型时间窗（最准，推荐）；
   - 若在冻结前入表，按 `logs/program.json` 当前时间轴估算并由 `add_overlay` 锁定 `expect_duration`。
2. **写声明式卡片规格**：落到 `~/Movies/running-content/YYYY-MM-DD-slug/overlays/cards.json`（含 `total_categories`、`cards[]` 的 `stem`/`cat_idx`/`title`/`accent`/`rows`/`start_s`/`end_s`）。
3. **先出静态预览并用 `read_file` 自检**：
   ```bash
   python tools/visuals/render_cards.py \
     --spec ~/Movies/running-content/YYYY-MM-DD-slug/overlays/cards.json \
     --static-only
   ```
   用 `read_file` 查看 `overlays/preview/cards-preview.jpg`，确认无文字截断、无错字、视觉层级清晰、安全区校验通过。
4. **渲染短入场 `.mov` 并自动入表**（默认启用 `hold_last` + `fade_out=0.35`，每张卡仅渲 ~1.1s 入场动画，导出时自动定格至整段停留时长并淡出）：
   ```bash
   python tools/visuals/render_cards.py \
     --spec ~/Movies/running-content/YYYY-MM-DD-slug/overlays/cards.json \
     --register \
     --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
   ```
   - 如需给剪映用的整段自淡出透明 `.mov`，追加 `--full-duration`（不加 `--register`）。
   - 贴图与动效卡片入表不改变成片时长，也不会把字幕标成过期。

## 完成后

在 `episodes/YYYY-MM-DD-slug/assets.md` 简要记录卡片清单与时段。若已在主链后期，直接进入 `final_export.py --confirmed` 与 `/p3-qc` 抽帧验收卡片落位。
