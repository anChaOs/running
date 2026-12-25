---
name: p3-subs
description: 字幕支路：AGY 多模态直出已断行字幕（支持自定义模型与思考级别；离线回退 faster-whisper）→ 初稿立刻停门交人改稿（后台并行跑 HUD 透明层与音频降噪 prep）→ 改完后自动完成对齐、音频 finalize、质检、出 SRT 并写 plan.md。用户说字幕、转写、whisper、对口型、改字幕时用。
---

# 字幕（忠于原句）

识别稿只提供初稿与草稿时间。**校正不是润色**：字必须跟嘴里说的走，切条只断开不改字。本步遵守 `p3-episode` 的全局协议（进度门闩、墙钟日志、不自动开播放器/编辑器）。

**读源码门槛：** 默认只调脚本看退出码；只有改算法、排错或解释切法时才读 `tools/subs/` 源码。

## 不要做的事

- 不要用 `talk.md` / `script.md` 估时间、改口播用词或写简介
- 不要换一种表达、压缩口语/口头禅（「完全」「其实」「大概」等），或自己加括号注释；**用户手改加的括号注释必须原样保留**
- 不要信任多模态 LLM 自估时间戳直接交成片；真实口型时间一律交阶段二 `force_align.py` 对齐
- 不要用非多模态模型（如 `claude-*`）听音频；阶段二对齐或离线回退 Whisper 时禁止 `tiny/base/small/medium`（默认 `large-v3-turbo`，词级缓存绑定引擎与模型文件大小）；不要在这里烧字或修响度
- 不要为了转写去拼 `review-preview.mp4`；没有对得上当前时间表的 wav / edl 就停

## 前置与依赖

- 需要 `logs/program.json` 和 `YYYY-MM-DD-review-preview.edl`（缺则先 `/p3-assemble`）。对口型前必须冻结时间表（`program_edl.py freeze`，`force_align.py` 也会自动冻）。若冻后改了刀点导致 `subs_stale`，必须用对得上新表的 wav 重跑对齐。
- 主路径依赖本机 `agy` CLI（`agy models` 可看可用 Gemini 多模态模型）；阶段二对口型依赖 `python -m pip install -r tools/subs/requirements.txt`（确保装进同一项目 venv；模型自动从 ModelScope 拉到 `~/Movies/running-content/.models/faster-whisper-large-v3-turbo/`）。
- **先在 `episode.md` 填好 `专名：`**（顿号分隔），脚本会自动读作防拼写听错参考；未填也不阻塞流程。

## 阶段一：多模态听音频直出初稿与停门

1. **AGY 多模态原生听音频（主路径，默认 `gemini-4-hydrogen-medium`）**：
   - 脚本会自动按 Silero VAD 静音空隙把音频切成 ~2.5 分钟 mp3 分段（存入 `asr/chunks/`），并发调用 `agy -p` 通过云端 Gemini 模型听音频（注意：音频分片会发往云端，如对隐私有纯本地要求请改用离线 Whisper 回退路径），直接输出忠于原句且已断行（目标 7～14 字、无中文标点）的 `episodes/YYYY-MM-DD-slug/subtitles.txt`，并生成 `asr/multimodal-report.md`（列出模型自报存疑、硬切接缝与偏长/切条提醒）。
   - **支持通过提示词自定义模型与思考级别**：用户如果在对话里指定了模型或思考级别（例如「用 `gemini-4-neon-high` 做字幕」「换 `gemini-4-carbon-medium`」「思考级别开 `high`」），透传 `--model <模型名>` / `--effort <none|low|medium|high|xhigh|max>`；未指定时保持默认 `gemini-4-hydrogen-medium`（可用 `agy models` 查询可选 Gemini 模型）。
   ```bash
   python tools/subs/multimodal_subs.py \
     --audio ~/Movies/running-content/YYYY-MM-DD-slug/asr/YYYY-MM-DD-run-final.wav \
     --txt episodes/YYYY-MM-DD-slug/subtitles.txt
   # 如用户指定模型/思考级别，追加：--model <model> [--effort <level>]
   ```
   产物唯一源稿：`episodes/YYYY-MM-DD-slug/subtitles.txt`（单行格式 `0:00:00.00–0:00:02.44  正文`，横屏底栏有 HUD 严禁两行）。跑完核对 `logs/todo.md`（`subs: waiting-review`）。
   - **后台并行准备**：写初稿的同时或完成后，立刻在后台并行启动 HUD 透明层与音频降噪准备（`prep` 不依赖 `words.json`，按机器负载自选 `-j` 路数即可）：
   ```bash
   python tools/hud/render_running_hud.py \
     --media-dir ~/Movies/running-content/YYYY-MM-DD-slug --prep-alpha
   python tools/audio/pipeline.py prep \
     --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
   ```
2. **离线回退路径（仅当 `agy` 不可用或用户要求用 Whisper 时）**：
   - 跑 `draft_subs.py`（`large-v3-turbo`）→ 参考 [split-checklist.md](references/split-checklist.md) 断行纠错 → `refine_subs.py` 过拼音锁护栏。
3. **立刻停门交稿**：写完 `subtitles.txt` 且后台任务已挂起后**立刻**停门（`assets.md` 写 `subs: waiting-review`），不等 HUD/降噪跑完，也不提前对齐、写简介或打开播放器。把 `asr/multimodal-report.md` 存疑摘要发给用户，问是否打开 `subtitles.txt` / 审片预览；用户改完回复「改好了」即进入阶段二。

## 阶段二：用户改完 → 自动推进对齐、音频收尾与落账

0. **按空格切行（如有）**：若用户用空格标了换行，对齐前只断开不改字（保留数字/英文间空格）。
1. **强制对齐**（只改时间、不改字）：
   ```bash
   python tools/subs/force_align.py \
     --txt episodes/YYYY-MM-DD-slug/subtitles.txt \
     --audio ~/Movies/running-content/YYYY-MM-DD-slug/asr/YYYY-MM-DD-run-final.wav
   ```
2. **音频收尾 ∥ 质检门**：对齐产出 `words.json` 后并行跑两步（`finalize` 复用降噪缓存，做词级保护柔化吸鼻 + `whoosh` + 两遍响度，写出 `audio-renders/program-audio.m4a` 并标 `loudness-measure: done`）：
   ```bash
   python tools/audio/pipeline.py finalize \
     --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
   python tools/subs/check_subs.py \
     --subs episodes/YYYY-MM-DD-slug/subtitles.txt \
     --audio ~/Movies/running-content/YYYY-MM-DD-slug/asr/YYYY-MM-DD-run-final.wav
   ```
   - 仅当 `check_subs.py` 出现硬失败或严重漂移时停下报给用户处理（保留用户手加括号）；否则直接落账继续。
3. **落账、出 SRT 与写 `plan.md`**：改 `assets.md` 为 `subs: done`、`episode.md` 为 `status: edited`，执行：
   ```bash
   python tools/todo_list.py \
     --media-dir ~/Movies/running-content/YYYY-MM-DD-slug mark subs confirmed --confirmed
   python tools/subs/txt_to_subs.py \
     --txt episodes/YYYY-MM-DD-slug/subtitles.txt --media-dir auto
   ```
   再按 [plan-copywriting.md](references/plan-copywriting.md) 基于校准后的 `subtitles.txt` 写 `plan.md` 简介、抖音文案与标签，随即直接进入 `final_export.py --confirmed`。

## 记日志

`multimodal_subs.py` 自动写 `multimodal-subs`（离线回退 `draft_subs.py` 写 `draft-subs`），`force_align.py` 自动写 `force-align`；未跑脚本的手做步骤用 `tools/log_timeline.py` 补。

## 完成后（字幕已 confirmed）

> 下一步走最终导出：`final_export.py --confirmed`（缺的透明层或响度会自动补齐）。还要 60–90 秒短视频才提 `/p3-jianying`。

烧字 ASS 由 `final_export.py` 调 `txt_to_ass.py` 生成，样式以 `tools/export-spec.json` 的 `subtitle` 为准：Source Han Sans SC Heavy，字号 **80**（原先 72），字间距 Spacing **3**（ASS `\fsp`，中文也拉开；原先 0），Outline 3，MarginV 100。不要在 `subtitles.txt` 里写样式，也不要回改已发布成片的字幕。
