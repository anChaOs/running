---
name: p3-subs
description: 字幕支路：AGY 多模态原生听音频直出已断行字幕（默认 gemini-4-hydrogen-medium，支持提示词自定义模型与思考级别；离线回退 faster-whisper）→ 初稿立刻停门交人核对（后台零等待并行跑 HUD 透明层 ∥ 音频降噪 prep）→ force_align → 音频 finalize（复用降噪缓存 + 词级保护柔化吸鼻 + 响度）→ check_subs → 用户确认后出 SRT 并写 plan.md 简介/抖音/标签。用户说字幕、转写、whisper、对口型、改字幕时用。没有审片清单先走 p3-assemble。
---

# 字幕（忠于原句）

识别稿只提供初稿与草稿时间。**校正不是润色**：字必须跟嘴里说的走，切条只断开不改字。本步遵守 `p3-episode` 的全局协议（进度门闩、墙钟日志、不自动开播放器/编辑器）。

**读源码门槛：** 默认只调脚本看退出码；只有改算法、排错或解释切法时才读 `tools/subs/` 源码。

## 不要做的事

- 不要用 `talk.md` / `script.md` 估时间、改口播用词或写简介
- 不要换一种表达、压缩口语/口头禅（「完全」「其实」「大概」等），或自己加括号注释；**用户手改加的括号注释必须原样保留**
- 不要信任多模态 LLM 自估时间戳直接交成片；真实口型时间一律交阶段二 `force_align.py` 对齐
- 不要用非多模态模型（如 `claude-*`）听音频；离线回退 Whisper 时不要用 tiny / small（只用 `large-v3-turbo`）；不要在这里烧字或修响度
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
   - **同时后台并行启动准备（零等待重叠）**：AGY 听音频走云端推理、几乎不占本机 CPU；启动 `multimodal_subs.py` 的同时（或写完初稿后立刻）在**后台**并行触发 HUD 透明层与音频降噪准备（`prep` 只跑 `extract_raw → DeepFilterNet3 → dynamics`，不依赖 `words.json`，8 核机 `-j 5` ∥ DF3 单路 CPU 互不抢核）：
   ```bash
   python tools/hud/render_running_hud.py \
     --media-dir ~/Movies/running-content/YYYY-MM-DD-slug --prep-alpha -j 5
   python tools/audio/pipeline.py prep \
     --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
   # 特殊场景可传：--profile outdoor-gentle | indoor-talk | raw-bypass，或 --no-denoise
   ```
2. **离线回退路径（仅当 `agy` 不可用或用户明确要求用 Whisper 时）**：
   - 先用 `draft_subs.py` 跑 `faster-whisper large-v3-turbo` 出初稿与 `asr/*.pause.txt`，再参考 [split-checklist.md](references/split-checklist.md) 与 `tools/subs/running_glossary.txt` 做语义断行与极简纠错，最后跑 `refine_subs.py --draft ... --txt ... --report .../asr/review-focus.md` 过拼音锁护栏。
3. **立刻停门交稿（不等后台 HUD / 降噪跑完）**：写完 `subtitles.txt` 并确认后台任务已挂起后，**立刻**停门交给用户核对（`assets.md` 写 `subs: waiting-review`），**不要等 HUD 透明层或降噪跑完才回消息**——让「人校对字幕」与「机器后台算 HUD ∥ 降噪」真正重叠。**不要对口型、不要写简介、不要自动打开编辑器或播放器**。把 `asr/multimodal-report.md` 的摘要、模型存疑项、硬切接缝与全部偏长行/单字条一并发给用户，并附：
   > 已用多模态听音频（模型：`<实际模型>`）直出并完成断行，上面列出了模型自报存疑、硬切接缝与偏长/切条提醒（可优先逐项核对）。后台已同时启动 HUD 透明层与音频降噪预处理，不会挡你审稿。这一轮改错字和换行即可，优先动 `episodes/YYYY-MM-DD-slug/subtitles.txt`，时间先别动。要不要打开这份 txt 和审片预览？改好了直接发：
   >
   > `改好了`

## 阶段二：用户说「改好了」→ 对口型、音频收尾与确认

0. **按空格切行（如用户提出）**：若用户用空格标了换行，在 `force_align.py` 前按空格拆条（保留数字/英文间空格，只断开不改字）。
1. **强制对齐**（只改时间、不改字；`interp`/`unanchored` 必须对着音频核对）：
   ```bash
   python tools/subs/force_align.py \
     --txt episodes/YYYY-MM-DD-slug/subtitles.txt \
     --audio ~/Movies/running-content/YYYY-MM-DD-slug/asr/YYYY-MM-DD-run-final.wav
   ```
   跑完核对 `logs/todo.md`（`subs: aligned`）。
2. **音频管线收尾（复用降噪缓存）**：`force_align.py` 产出 `asr/*.words.json` 后，立刻执行 `audio/pipeline.py finalize`（秒级命中 `prep` 缓存，做词级保护高频柔化吸鼻 + 混回 `whoosh` + 两遍线性响度，写出 `audio-renders/program-audio.m4a` 并自动标 `loudness-measure: done`；可与下步 `check_subs.py` 并行）：
   ```bash
   python tools/audio/pipeline.py finalize \
     --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
   ```
   如用户仅需旧版纯 ffmpeg 混音，改为跑 `final_export.py --measure-only` 并在最终导出加 `--no-audio-pipeline`。
3. **质检门**：
   ```bash
   python tools/subs/check_subs.py \
     --subs episodes/YYYY-MM-DD-slug/subtitles.txt \
     --audio ~/Movies/running-content/YYYY-MM-DD-slug/asr/YYYY-MM-DD-run-final.wav
   ```
   机器过门 ≠ 可写 `confirmed`：硬失败行必须列给人听（未经同意不开播放器）；`check_subs.py` 报用户手加括号时保留。
4. **用户明确确认后落账**：改 `assets.md` 为 `subs: done`、`episode.md` 为 `status: edited`，并执行（agent 禁止擅自加 `--confirmed`）：
   ```bash
   python tools/todo_list.py \
     --media-dir ~/Movies/running-content/YYYY-MM-DD-slug mark subs confirmed --confirmed
   ```
5. **生成外挂 SRT**（分类目录写进 `upload/subtitles.srt`，并按 `preview/*.edl` 同名同步 sidecar `.srt`；旧平铺期写根；勿在烧字成片旁留同名 `.srt`）：
   ```bash
   python tools/subs/txt_to_subs.py \
     --txt episodes/YYYY-MM-DD-slug/subtitles.txt --media-dir auto
   ```
6. **写 `plan.md` 简介、抖音文案与标签**：读取 [plan-copywriting.md](references/plan-copywriting.md)，严格按校准后的 `subtitles.txt` 写入 `plan.md`。

## 记日志

`multimodal_subs.py` 自动写 `multimodal-subs`（离线回退 `draft_subs.py` 写 `draft-subs`），`force_align.py` 自动写 `force-align`；未跑脚本的手做步骤用 `tools/log_timeline.py` 补。

## 完成后（字幕已 confirmed）

> 下一步走最终导出：`final_export.py --confirmed`（缺的透明层或响度会自动补齐）。还要 60–90 秒短视频才提 `/p3-jianying`。

烧字 ASS 由 `final_export.py` 调 `txt_to_ass.py` 生成，样式以 `tools/export-spec.json` 的 `subtitle` 为准：Source Han Sans SC Heavy，字号 **80**（原先 72），字间距 Spacing **3**（ASS `\fsp`，中文也拉开；原先 0），Outline 3，MarginV 100。不要在 `subtitles.txt` 里写样式，也不要回改已发布成片的字幕。
