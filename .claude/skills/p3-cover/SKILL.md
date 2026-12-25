---
name: p3-cover
description: 做封面、换封面句、重做封面时用。由 Agent 扮演美术指导，用图像模型和现代排版出 2 个不同视觉方向的候选供挑选，经看图自检后展开 16:9 / 4:3 / 3:4 三比例独立构图。可与 p3-hud 并行，不依赖 HUD 或成片。
---

# 封面

目标：**手机小图一眼抓人、有品味不廉价、点进去不翻车**。

你在这里是**美术指导**，替用户拿视觉主意、把关审美，而不是机械套模板。和 HUD 互不依赖，可与 `p3-hud` 并行；遵守 `p3-episode` 全局协议（不进 `logs/todo.md` 等待点，不自动打开图片查看器）。

## 底线（只守这 5 条，其余放开创作）

1. **小图可读 + 零错字**：标题在手机缩略图上一眼看清、对比够强、汉字笔画 100% 准确；一句到位。
2. **人物像本人**：出镜时以真人实拍/自拍为参考，出图后与原图肉眼比对，五官神态一眼是本人，不塑胶不漂移。
3. **真实核准**：画面承诺与视频一致；配速、心率、里程等数字以 FIT 或口播核准数为准。
4. **三比例各自构图**：正式交付 `16:9`、`4:3`、`3:4` 三张独立构图，不拿 16:9 粗暴裁切。
5. **不扰主链**：换封面不重渲 HUD；只写文件并发路径。

## 做法

1. **看题 + 避撞脸**：读本期 `episode.md`/`plan.md`/`talk.md` 抓核心氛围，再扫一眼最近 2–3 期 `covers/`，避免连续撞构图和色调。
2. **发挥图像模型，出 2 版候选给用户挑**：
   - 优先用 `image-generator`（传入 `stills/` 真人参考图，有故事感的原片画面可抽 1–2 帧一并参考）做自然光影融合、电影/杂志级构图和干净现代排版。
   - 避开廉价套路：不默认加粗白贴纸边、脏灰糊底、粗黑描边艺术字或琥珀金大字。
   - 封面句是钩子不是摘要；人脸眼睛靠近三分线、不贴边裁，文字不压脸并避开右下角时长角标。常规先出 **2 版方向明显拉开的 16:9 候选**放 `cover-candidates/`（例如一版钩子字强对比、一版画面故事感优先），用户选定后再展开三比例正式图；已明确方向时直接打磨一版。
   - 文字可由模型一体生成，也可出无字底图后叠现代无描边字体。
3. **看图自检（含 320px 小图模拟）再交稿**：用 `read_file` 对照原自拍审原图（人脸相似度、光影、裁切、零错字），再跑小图拼图用 `read_file` 核对小图可读性与右下角标避让，不过关直接重出：
   ```bash
   python tools/cover/preview_thumb.py \
     --out ~/Movies/running-content/YYYY-MM-DD-slug/cover-work/thumb-qc.jpg \
     ~/Movies/running-content/YYYY-MM-DD-slug/cover-candidates/*.jpg
   ```

## 工具与产出

- **主力**：`image-generator` + `tools/cover/preview_thumb.py` + 必要时的轻量排版脚本。
- **兜底**：`tools/cover/compose_cover.py` 仅在无图像模型时备用（`--legacy-sticker` 仅为旧样式兼容）。
- **正式产出**（分类目录写 `covers/`，旧平铺期写根）：

```text
covers/cover-4x3-1920x1440.jpg    # 4:3  B 站首页推荐
covers/cover-3x4-1080x1440.jpg    # 3:4  小红书等
covers/cover-16x9-1920x1080.jpg   # 16:9 B 站 / YouTube / 视频号
stills/                           # 自拍原图 / 参考图
cover-candidates/                 # 候选方案
```

完成后写 `assets.md` 的 `cover: done` 并记所选路径；非兜底脚本产出时用 `tools/log_timeline.py` 补记 `start cover` / `end cover`。只换封面则停在这里；在主链中则按 `assets.md` / `logs/todo.md` 回到当前阶段。
