# 成片 skills

文件在 `.claude/skills/<name>/SKILL.md`，目录说明见 `.claude/skills/README.md`。入口是 `p3-episode`，按需加载，不要一次读完全部。

| skill / 工具 | 做什么 | 产物 |
| --- | --- | --- |
| `p3-library` / `p3-topic` | 备选主题、选题与可念口播 | `topics/`、`talk.md` |
| `p3-scaffold` / `p3-ingest` / `p3-shoes` | 建期、收素材、鞋账本 | episode 目录、素材、鞋里程 |
| `p3-hud` | 先把鞋、天气、透明层规格记进时间表；冻结后按入出点直接画透明层 | `logs/program.json` 的 `hud`，`hud-renders/<profile>/*-hud-alpha.mov` |
| `p3-assemble` | 按时间表写审片播放清单并核对 | `*-review-preview.edl` |
| `p3-subs` | 转写、人工改字、force_align、质检门；对口型前冻结时间表。校对可与准备并行 | `subtitles.txt`、外挂 SRT |
| `final_export.py` | 字幕确认后的唯一最终编码入口（缺透明层或响度会自动补齐） | `*-run-final.mp4` |
| `p3-publish` | 双链、发布状态、复盘同步、清临时 | `published`、Google Drive 复盘 |
| `p3-publish-report` | `published` 后的发布报告（一并同步 Drive） | 单屏 `publish-report.html` |
| `p3-bilibili` / `p3-youtube` | 独立上传拿平台链接 | BV / YouTube URL |
| `p3-cover` / `p3-qc` | 封面、补充核对 | 封面 / QC |
| `p3-jianying` / `p3-archive` | 短视频剪辑、满 7 天归档 | 剪映工程 / Passport |
| `p3-workers` | 主控无关的异构子代理派发与常用组合（`codex`/`claude`/`grok`/`agy`） | `logs/workers/`、`logs/workers-trace.*` |

## 总序

```text
p3-library / p3-topic / p3-scaffold
  → ingest（锁原片↔FIT，句间刀只记表）→ shoes → hud 记录 ∥ cover（【人工①】封面定稿）
  → 冷开场 / 贴图 / 插入入表
  → p3-assemble（按表写 review-preview.edl）
  → p3-subs（冻结时间表，waiting-review 立刻交稿停门）
  → 并行：【人工②】用户改字幕 ∥ 后台 HUD --prep-alpha ∥ 音频降噪 prep
  → 改完自动推进：force_align → audio finalize → check_subs → SRT & plan.md
  → final_export.py --confirmed → p3-qc（抽帧通过直接衔接发布）
  → p3-publish（打包 → 自动开 plan.md 供发抖音 ∥ 云端发 B 站 & YouTube → 双链齐自动 published / 合 episode PR / 发布报告同步 Drive / 临时移废纸篓）
```

最终导出不读取 HUD preview、review preview 或 close-stats 视频。`assemble_episode.py --ass`、`burn_ass.py`、`loudness_only.py` 是历史旁路，不属于新流程。仓库只跟踪 `subtitles.txt`；SRT/ASS 是生成物。

时间表是媒体目录 `logs/program.json`。进度清单是 `logs/todo.md`，和 `logs/timeline.txt` 一起写到 `cleanup`。具体操作与规则一律以 `.claude/skills/p3-episode/SKILL.md` 及各 skill 为准。
