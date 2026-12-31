---
name: p3-episode
description: 一期跑步视频的调度入口、产物总序与全局协议真源。用户丢来未重命名的手机导出、VID_、FIT、跑鞋名和里程，或说做视频/成片/只做某一步时用。先盘点缺什么，向用户确认，再按需加载下一个 stage skill。不要一次加载全部 skill。
---

# 一期成片调度

用户典型输入只有：**未重命名的手机导出** + **跑鞋名和里程**。缺的信息逐步问，不要假设。一次只加载下一步 skill。还没有选题或 `talk.md` 时，先问要不要走 `/p3-topic`。60–90 秒短视频走 `/p3-jianying`，本调度默认全长成片。

## 不要做的事

- 不要一次把全部 stage skill 读进来；没确认目标阶段时不要从头跑到尾
- 不要把 FIT GPS 发给 Open-Meteo；不要用生涯总里程直接当 HUD `-sk`
- 不要覆盖已有原片、HUD、预览或最终成片，除非用户明确要重做
- 不要在成片流程里自行搬盘或删原片（归档走 `/p3-archive`，清临时走 `/p3-publish`）
- 不要在最终导出前单独烧字或对成片补跑响度；历史旁路 `assemble_episode.py --ass`、`burn_ass.py`、`loudness_only.py` 不属于新流程

## 全局协议（所有成片 skill 共用）

子 skill 不重复展开以下 4 条，统一以本节为准。各 skill 命令示例里的 `python` 均指安装了项目依赖（含 `fitdecode`、`gopro-overlay` 等）的 venv Python——venv 路径不固定，按「已激活 `$VIRTUAL_ENV` → 本仓 `.venv` → 主仓 `.venv`（worktree 用 `git rev-parse --git-common-dir` 找父目录）→ 其它已配置 venv」自行定位，勿误用系统裸 python：

1. **进度清单门闩（`logs/todo.md`）**：这是硬门闩，不是备忘；**不要拿文件名或 `assets.md` 当进度**。每跑完脚本或完成一步立刻读 `logs/todo.md`，该标的马上标；清单不对就停。前置未完成禁止打勾。手补命令：
   ```bash
   python tools/todo_list.py --media-dir ~/Movies/running-content/YYYY-MM-DD-slug mark <step> done
   ```
   字幕状态为 `waiting-review` / `aligned` / `confirmed`；用户回复「改好了」且对齐质检无硬失败后即可加 `--confirmed` 落账并自动推进。改刀点、冷开场、插入或重记 HUD 规格时，脚本会把已勾的准备步骤打回 `pending`。
2. **墙钟日志（`logs/timeline.txt` + `logs/failures.md`）**：Asia/Shanghai，`YYYY-MM-DD HH:MM:SS`（不知秒就别编），只追加不改旧行。`START`/`END`/`FAIL` 各一行，失败自动追加 `failures.md`。官方脚本会自动写，无脚本挂钩时用：
   ```bash
   python tools/log_timeline.py --media-dir ~/Movies/running-content/YYYY-MM-DD-slug start|end|fail <step>
   ```
   步名：`scaffold` `ingest` `shoes` `cover` `hud-render` `audio-prep` `review-preview` `draft-subs` `force-align` `final-export` `pack-upload` `drive-stage` `youtube-upload` `bilibili-upload` `published`（`p3-qc` 不单记）。
3. **唯二人工节点**（其余步骤无阻塞就自动推进到底；异常或硬失败才停）：
   - **封面定稿**：`p3-cover` 出候选供挑选，选定后展开三比例（与主链并行，不阻塞后续）。
   - **字幕改稿完成**：`subs: waiting-review` 初稿写完立刻停门，期间后台并行跑 HUD 透明层与音频降噪；用户改完后若无硬失败，自动推进对齐、音频收尾、导出、抽帧 QC、打包发布、合并 episode PR、同步复盘并清临时。
4. **打开应用约定**：不经同意不开音视频播放器（避免突然出声）。唯一默认自动打开：**发布打包完成后自动用 Typora 打开 `plan.md`**，方便用户对照发抖音，同时并发自动发 YouTube 和 B 站。需开编辑器或审片预览时先问用户，同意后：
   ```bash
   open -a TextEdit episodes/YYYY-MM-DD-slug/subtitles.txt   # .md 用 open -a Typora <path.md>
   iina --no-stdin ~/Movies/running-content/YYYY-MM-DD-slug/preview/YYYY-MM-DD-review-preview.edl
   # 有同名 sidecar 才加：-- --sub-files=~/Movies/running-content/YYYY-MM-DD-slug/preview/YYYY-MM-DD-review-preview.srt
   # 打开烧字成片：iina --no-stdin ~/Movies/running-content/YYYY-MM-DD-slug/YYYY-MM-DD-run-final.mp4（严禁旁边留同名 .srt）
   ```
   IINA 走 libmpv，不要用 `--mpv-sub-file`（会静默丢掉）；mpv 命令行则不加 `--no-stdin`、用 `--sub-file=`。

## 产物总序

```text
手机 VID_ / DCIM + 高驰 FIT
  p3-scaffold → episodes/YYYY-MM-DD-slug/ + 媒体目录 logs/todo.md（全 pending）
  p3-ingest   → open/run-*/close + FIT；锁原片↔FIT，句间刀只写 logs/program.json
  p3-shoes    → -sn / -sk
  p3-hud      → --record-only ∥ p3-cover（【人工①】选定封面后展开三比例）
  冷开场 / 贴图 / 插入入表（layout: done）
  p3-assemble → 写 review-preview.edl（不编预览 mp4）
  p3-subs     → 转写；冻结时间表；waiting-review 立刻交稿停门
  [并行] 【人工②】用户改字幕 ∥ 后台 HUD 透明层 ∥ 音频降噪 prep
  用户改完 → 自动推进：force_align → audio finalize → check_subs → SRT & plan.md
  → final_export.py --confirmed → p3-qc 抽帧验收
  → pack_upload.py → 自动打开 plan.md（供发抖音）∥ 自动上传 B 站 & YouTube
  → 双链齐 → published / squash 合 episode PR → 发布报告 & 同步 Google Drive → 临时移入废纸篓（cleanup: done）
```

## 时间表、过渡与贴图

`logs/program.json` 管两套时钟：`source_sync`（原片对 FIT 偏移，HUD 永远按原片取样）和 `program`（成片时间线）。预览与 `final_export.py` 共用同一张表（schema 见 `tools/program_edl.py`）。

- **默认**：换原片，或冷开场进正片（`lead → open`、`open → run-*`、`run-a → run-b`、`run-* → close`），接缝走 `wind`。默认 `0.23s`（30fps 下单侧 7 帧 / 总 14 帧零黑边无缝甩镜，峰值对齐 `whoosh.wav`），不缩短总时长，预览清单仍是硬切。同原片句间刀和插入段默认硬切。叠化 `xfade` 只在旧表或显式指定时生效。
- **自由度**：审片或排表时，按接缝语义连贯度与情绪节奏决定是否改默认：情绪沉或上下句咬紧改硬切；节奏紧把甩镜压到 `0.10–0.13s`。
  ```bash
  python tools/program_edl.py \
    --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
    transition --before <seg_id> --type cut|wind [--duration <秒>]
  ```
  `--clear` 删掉这一条覆盖，接缝回到默认。`wind` 和 `cut` 都不改成片时长，也不把字幕标成过期。
- **冷开场**：优先取带钩子的完整原句（反常数字、当场矛盾或一句判断，不留寒暄），保留自然呼吸，只在明显口误或超长空白时修剪。从成片时间反查原片并生成命令用 `tools/program_edl.py --media-dir <dir> locate-lead --start <秒> --end <秒>`。转场默认落在 `lead → open` 交界处，冷开场内部不另加转场。
- 手写贴图若按某版成片量秒数，必须带 `--expect-duration`（差超 0.15s 拒绝写入）；数据图用 `close-stats` 自动均分：
  ```bash
  python tools/program_edl.py \
    --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
    overlay --asset <图> --start <秒> --end <秒> \
    --expect-duration <当时的成片秒数> --role graphic
  ```
  冷开场、贴图、插入都入表后 `layout` 才标 `done`。

## 目标与前置路由

| 目标 | 最低前置 | 加载 |
| --- | --- | --- |
| 只收素材 | 原始视频 | `p3-ingest`（缺目录先 `p3-scaffold`） |
| 只记鞋 | 鞋名 + 里程口径 | `p3-shoes` |
| 只做 HUD | `run-*` + FIT + `-sk` + `source_sync` | `p3-shoes` → `p3-hud` |
| 只做预览 | `logs/program.json`（`layout: done`） | `p3-assemble` |
| 动效信息卡片 | `logs/program.json`（对齐后最准） | `p3-visuals` |
| 只做字幕 | `review-preview.edl` 且刀点定稿 | `p3-subs` |
| 冻结后准备 | 时间表冻结且 `preview: done` | HUD `--prep-alpha` ∥ `tools/audio/pipeline.py prep`（对齐后 `finalize`） |
| 最终导出 | `subs: confirmed` 且时间表冻结 | `final_export.py --confirmed`（自动复用 `audio-renders/program-audio.m4a`） |
| 再核对 | 审片清单或最终片 | `p3-qc` |
| 投 B 站 / YouTube | `pack-upload: done` | `p3-bilibili` / `p3-youtube` |
| 发布收尾 / 清临时 | `final-qc: done` 自动打包并开 `plan.md`；双链齐自动收尾 | `p3-publish` |
| 发布报告 | `published: done` | `p3-publish-report` |
| 只换封面 | 自拍 + 封面句 | `p3-cover` |
| 剪映短片 | HUD alpha | `p3-jianying` |
| 满 7 天归档 | 满 7 天本地媒体目录 | `p3-archive` |
| 分环节派子代理 | 任意阶段需委派外部 CLI（`codex`/`claude`/`grok`/`agy`） | `p3-workers`（`tools/workers/run_worker.py`，主控单写共享台账） |

> **子代理按需委派（非必须）**：默认主控直做（确定性脚本直接后台跑）。仅在 **① 跨模型硬能力差**（看完整视频用 `video-astra`、音频/生图用 `agy`、实时热点用 `grok`、只读代码审校用 `claude`）、**② 上下文隔离**（多轮看图/大 diff 审校/长调研）或 **③ 真并行省墙钟** 时再加载 `p3-workers`；用户点将优先，遇明显跨模型长板时主控可先问一句是否派发。

用户没说目标时，列出已有产物和缺的阶段，请他们选今天停在哪一步。

## 最终导出（唯一入口）

确认字幕（`subs: confirmed`）后，只跑一次 `final_export.py --confirmed`（缺的透明层或响度会自动补齐，内部编排与规格见 `tools/assemble/final_export.py` 与 `tools/export-spec.json`，默认 1080p30 HEVC）：

```bash
python tools/assemble/final_export.py \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
  --episode-dir episodes/YYYY-MM-DD-slug \
  --out ~/Movies/running-content/YYYY-MM-DD-slug/YYYY-MM-DD-run-final.mp4 \
  --confirmed
```

跑完核对 `logs/todo.md`（`final-export: done`），转 `/p3-qc` 抽帧通过后直接进入 `/p3-publish`。
