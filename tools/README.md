# tools

- `media_layout.py`：新期默认分类媒体目录（`raw/`、`data/`、`stills/`、`covers/`、`preview/`、`upload/`、`logs/`）路径解析与旧平铺期兼容层。
- `ingest/`：手机 `VID_` / FIT 收进素材目录并命名；`trim_talk_pauses.py` 句间刀入表并支持 `--inspect-long-cuts` 长停顿抽帧审校。
- `audio/`：声明式分层音频管线（DF3 温和压大车 + 词级保护柔化吸鼻 + 动效卡片提示音 + 多段章节 BGM 编排与 `.bgm/` 零版权器乐曲库 + 两遍响度，支持 `--no-bgm` / `--no-card-sfx`）。
- `hud/`：用 FIT 给跑中素材叠配速、心率、距离、地图、天气。成片先 `--record-only` 记进时间表；冻结后 `--prep-alpha` 按留下的区间直接画透明层，不写 `hud-renders/keeps/`。8 核机器加 `-j 6`（默认 2）。同一条原片加载一次 FIT，再按窗口写出各自的 alpha。
- `subs/`：多模态原生听音频出初稿（`multimodal_subs.py`，默认 `gemini-4-hydrogen-medium`，支持自定义模型）、离线 Whisper 初稿与拼音锁护栏（`draft_subs.py` / `refine_subs.py`）、改字后强制对齐（`force_align.py`）、质检门（`check_subs.py`）、txt 收成外挂 SRT/ASS 生成物。
- `assemble/preview_episode.py`：有 `logs/program.json` 时按时间表写 mpv EDL 审片清单，不拼预览成片。没有这张表时才拼接已渲 HUD 片段。不生成最终成片，不从原片和 alpha 重压。
- `assemble/final_export.py`：字幕人工确认后的唯一最终导出入口。`--measure-only` 可在校对时先测成片混音。`--confirmed` 从原片、HUD alpha 和 stats 图片一次完成裁切、叠加、拼接、烧字幕、套用已测响度与 HEVC 输出；缺准备会先补上。
- `assemble/assemble_episode.py`、`burn_ass.py`、`loudness_only.py`：历史旁路，仅供旧期维护，不属于新流程。
- `cover/`：三比例备用封面排版（`compose_cover.py`，默认无贴纸描边与金色大字）与手机信息流 320px 小图/时长角标自检拼图（`preview_thumb.py`）。
- `visuals/`：暖墨沙多模板透明动效信息卡片（`render_cards.py`：支持 `list` / `compare` / `callout` / `interval` 四套模板，默认短入场 `.mov` 配合 `hold_last` + 安全区硬校验）。
- `qc/`：成片高风险帧自动定位抽帧与标注拼图（`extract_qc_frames.py`：HUD 首现、最宽字幕 Top 2、甩镜接缝、贴图/动效卡片、收尾段），供 `p3-qc` 多模态 Agent 一次看图验收。
- `publish/`：上传打包（`pack_upload.py` → 媒体目录 `upload/`）；统一全自动云端发布编排（`publish_cloud.py`：双平台预检 → 传 GCS 一次 → 默认并发触发 YouTube + B 站 → 自动轮询结果并落账，支持 `--steps` / `--platforms` / `--no-parallel` / `--no-wait` 灵活拆步）及底层三个原子脚本：`stage_gcs.py`（GCS 暂存）、`youtube_cloud.py`（+ `cloud_yt/` Cloud Run Job，支持 `--source drive` 备用）、`bilibili_cloud.py`（+ `cloud_bili/` 东京 SSH / Cloud Run）；复盘日志与发布报告同步到 Google Drive（`sync_retrospect_drive.py`）。
- `kb_lint.py`：轻量知识库体检脚本，校验 `knowledge/wiki/` 的 frontmatter（含 `aliases`）、`index.md` 同步、`[[wikilink]]` / `related` 断链、`sources` 路径合法性、超长页与历史残留。
- `workers/`：异构子代理统一非交互、全权限、可追溯派发脚本（`run_worker.py`：支持 `codex` 默认 `--profile fasthub --model gpt-6.3-astra`、`claude` 自动清代理、`grok`、`agy`，自动写 `logs/workers/<run_id>/`、`logs/workers-trace.json/.md` 与 `logs/timeline.txt`）。

规格统一配置：`tools/export-spec.json`。默认最终规格为 1080p30 HEVC；切换 4K 时先改配置并重新渲 HUD/预览，当前不做完整 4K 验收。
