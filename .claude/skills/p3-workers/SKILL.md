---
name: p3-workers
description: 异构子代理（codex / claude / grok / agy）统一非交互派发与追溯协议。无论当前主控是哪一个 Agent，需要把特定视频环节（如 gpt-6.3-astra 看完整视频、agy 听字幕/做封面、grok 查实时热点、claude 只读 review 代码）委派给子代理时用。
---

# 异构子代理派发与常用组合

本协议**主控无关**——无论当前主控是 AGY、Claude Code、Codex 还是 Grok，均通过统一封装脚本 `tools/workers/run_worker.py` 派发子代理，保证**全权限、严格非交互、全程可追溯**，并遵守 `p3-episode` 全局协议。

## 核心硬约束

1. **统一入口（不手拼裸 CLI）**：一律通过 `python tools/workers/run_worker.py run ...` 调用，自动带上各 CLI 全权限参数并闭合 stdin（`DEVNULL`），默认超时 **1800s（30 分钟，覆盖 `high` 深度推理与看完整视频）**，杜绝卡权限确认、卡 EOF 或过早超时。
2. **共享真源单写者**：`logs/todo.md`、`logs/program.json`、`episodes/.../episode.md` 与 `assets.md` **只由主控统一读写**；子代理只写指定产物文件（或输出到 `--out` / `output.txt`）并回传结论，由主控验收后落账。
3. **默认代理策略（已在本机实测验证）**：
   - `claude`：默认 `clear`（自动清 `http_proxy/https_proxy/all_proxy` 并设 `NO_PROXY='*'`）——本机指向内网地址，带代理会卡死，清代理约 3–5 秒返回。
   - `grok`：默认 `inherit`（保留代理）——带代理更快且外网搜索更稳。
   - `codex` / `agy`：默认 `inherit`（均可用 `--proxy-mode clear|inherit|auto` 按需覆盖）。
4. **全程可追溯 + 完成后可 `resume`**：传 `--media-dir` 后自动落盘：
   - 单次明细：`logs/workers/<run_id>/`（`meta.json`、`prompt.txt`、`stdout.txt`、`stderr.txt`、`output.txt`，自动捕获底层 `session_id` 并记录续接链 `parent_run_id`）
   - 汇总索引：`logs/workers-trace.json` + `logs/workers-trace.md`（位于 `logs/` 顶层，随 `sync_retrospect_drive.py` 自动同步到 Google Drive）
   - 墙钟日志：`logs/timeline.txt`（失败自动追加 `logs/failures.md`）
   - 完成后如需追问或返工，直接 `run_worker.py resume <run_id> --prompt "..."` 沿原会话继续，无需重新喂全部上下文。

## 内置预设速查（`run_worker.py presets`）

| Preset | 底层 CLI & 模型 | 代理 | 最适合干什么 |
| --- | --- | --- | --- |
| `video-astra` | `codex --profile fasthub --model gpt-6.3-astra` | `inherit` | **原生多模态看完整视频/抽帧**：理解整段原片与成片内容、选冷开场钩子、审长停顿动作、做独立成片视觉 QC、查 HUD/字幕/动效卡片遮挡 |
| `subs-agy` | `agy --model gemini-4-hydrogen-medium` | `inherit` | **多模态听音频与字幕**：单段/疑难音频复听、专名与断行核查（整片初稿仍直接跑 `tools/subs/multimodal_subs.py`） |
| `cover-agy` | `agy --model gemini-4-neon-high` | `inherit` | **封面美术指导**：调 `image-generator` 出 2 版候选、展开三比例构图、审 320px 缩略图可读性与人脸相似度 |
| `review-claude` | `claude --effort high`（禁 `Skill,Agent,Bash,WebFetch,WebSearch,Edit,Write,NotebookEdit`） | `clear` | **仅限只读代码 / skill review**：默认 `effort=high`（review 严禁低于 `high`），单轮代码审查、diff 缺陷排查、skill 规范核对（**严禁派 Claude 写或打磨口播、简介文案与发布报告**） |
| `code-codex` | `codex --profile fasthub --model gpt-6.3-astra` | `inherit` | **工程排障与脚本改造**：修 `tools/` 脚本与单测、排查 FFmpeg/导出报错、编排复杂动效卡片 `cards.json` |
| `research-grok` | `grok` | `inherit` | **实时热点与外网调研**：赛事动态（箱根/马拉松）、科技/金融新闻、X/外网一手信源检索 |

> **分工红线**：Claude 当前文案能力较差，**严禁**派给口播打磨（`talk.md`）、简介/抖音文案（`plan.md`）或发布报告，仅用于代码与 skill 只读 review。

## 常见封装组合（按场景选用，不必照搬全套）

### 组合 1：完整视频理解 + 独立成片 QC（`video-astra`）
- **适用**：想让模型真正“看完整段视频”而不仅看几张静态抽帧——例如挑冷开场原句/画面、核查长停顿是否误切动作（看表/掏胶/风景）、或在 `final_export.py --confirmed` 后由独立视角验收成片。
- **调用示例**：
  ```bash
  python tools/workers/run_worker.py run \
    --preset video-astra \
    --role final-qc \
    --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
    --episode-dir episodes/YYYY-MM-DD-slug \
    --prompt "读取成片 YYYY-MM-DD-run-final.mp4 与 qc/qc-sheet.jpg，逐项核查：字幕是否撞 HUD 或出画、甩镜接缝有无黑边、动效卡片是否遮脸、画面与口播内容是否一致。只输出通过/不通过与按时间戳排序的问题表，不要修改 todo.md。"
  ```

### 组合 2：字幕听写 + 封面并行（`subs-agy` ∥ `cover-agy`）
- **适用**：标准边跑边说日常出片，把重多模态的音频与封面拆开并行：
  - 整片字幕初稿跑 `tools/subs/multimodal_subs.py`（AGY 多模态）；疑难片段复听可调 `--preset subs-agy`。
  - 封面并行派 `--preset cover-agy`（只写 `covers/`、`cover-candidates/`、`cover-work/`）。
  - 口播与 `plan.md` 简介/抖音文案由主控（或指定擅长中文的模型，**勿派 Claude**）基于校准字幕直接产出。

### 组合 3：选题热点调研 + 视频素材理解（`research-grok` → `video-astra`）
- **适用**：聊赛事、聊科技、聊金融或需要最新论文/数据的期数。
  1. 拍前先派 `--preset research-grok` 查外网与实时信源，要求带来源链接输出要点，供主控和用户对谈收敛 `talk.md`。
  2. 拍完收素材后派 `--preset video-astra` 读完整原片，核对实拍中脱口而出的数字/观点并挑选最佳冷开场片段。

### 组合 4：管线脚本排障与代码 Review（`code-codex` → `review-claude`）
- **适用**：导出/对齐/卡片渲染报错或升级 `tools/` 工具时，派 `--preset code-codex` 修代码并跑单测；改动落地后把 `git diff` 落本地文件，派 `--preset review-claude` 做只读代码 review（默认 `--effort high`，遵守清代理规则，不在其内部调 `gh`；review 与修复都只盯真实 bug 与状态风险，不吹毛求疵、不做过度防御性编程）。

## 主控派活 5 要素 Brief 规范

给任意子代理下发 `--prompt` / `--prompt-file` 时，尽量写齐：
1. **目标路径**：明确给出 `media_dir`、`episode_dir` 及输入文件绝对路径。
2. **规则真源**：指明该读哪个 stage `SKILL.md`（或 `references/*.md`）。
3. **写入白名单**：明确只允许写哪个目录/文件，或只输出文本到 stdout/`--out`。
4. **明确禁止**：不改 `logs/todo.md`、`logs/program.json`、`assets.md`、`episode.md`，不自行打开播放器，不替用户做人工门闩决策。
5. **返回格式**：要求返回产物路径、自检结论、遗留风险或待主控落账的摘要。

## 追溯、续接与排错命令

```bash
# 沿已完成的子代理会话继续追问/返工（4 个 CLI 均支持，自动串联 parent_run_id）
python tools/workers/run_worker.py resume <run_id> \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
  --prompt "把第 2 条问题按时间戳再放大核对一下"

# 查看本期所有子代理调用记录（时间、模型、代理模式、Session、Parent、耗时、状态、产物路径）
python tools/workers/run_worker.py history --media-dir ~/Movies/running-content/YYYY-MM-DD-slug

# 查看单次调用的完整元数据、原始 prompt 与输出
python tools/workers/run_worker.py show <run_id> \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
  --with-prompt --with-output

# 预演实际 CLI 命令与环境变量（不真实执行）
python tools/workers/run_worker.py run --preset video-astra --role test \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug --prompt "..." --dry-run
```
