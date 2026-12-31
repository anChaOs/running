---
name: p3-workers
description: 可选的异构子代理（codex / claude / grok / agy）统一派发与追溯协议。委派并非必须：默认主控直做，仅在需要跨模型长板（如 gpt-6.3-astra 看完整视频、agy 听字幕/做封面、grok 查实时热点、claude 只读 review 代码）、上下文隔离或并行省时才调用。
---

# 异构子代理（按需委派）

**委派不是必须项。** 默认主控直做（主控已具备该能力、短步骤或纯脚本直接就地/后台完成）。仅在以下 3 种情况再经 `tools/workers/run_worker.py` 派发（主控无关，遵守 `p3-episode` 全局协议）：
- **跨模型硬能力差**：如完整视频理解用 `video-astra`、音频/封面生图用 `agy`、外网热点用 `grok`、只读代码审校用 `claude`。
- **上下文隔离**：封面多轮看图、大 diff review、长调研，避免撑爆主控上下文。
- **真并行省墙钟**：主链跑 ingest/EDL/字幕时，并行甩出封面或调研。

交互上**用户显式点将优先**；平时遇到明显跨模型长板时，主控问一句「这步要派 `<preset>` 吗？」即可，不强行拆派。

## 硬约束

1. **统一入口**：一律走 `python tools/workers/run_worker.py run|resume ...`（自动全权限、非交互、关 stdin、默认 1800s 超时、中断按进程组回收）。
2. **单写者**：`logs/todo.md`、`logs/program.json`、`episode.md`、`assets.md` **只由主控改**；子代理只写指定产物或 `--out` 并回传结论。
3. **默认代理**：`claude` 自动 `clear`（`NO_PROXY='*'`）；`codex`/`grok`/`agy` 默认 `inherit`（可 `--proxy-mode auto|inherit|clear` 覆写）。
4. **分工与 CR 红线**：Claude 仅限 `--effort high` 只读代码/skill review，**严禁派 Claude 写或打磨口播（`talk.md`）、简介文案（`plan.md`）或发布报告**；CR 与修复只盯真实 bug 与状态风险，不吹毛求疵、不做过度防御。

## 内置预设（`run_worker.py presets`）

| Preset | CLI & 模型 | 代理 | 适合干什么 |
| --- | --- | --- | --- |
| `video-astra` | `codex --profile fasthub --model gpt-6.3-astra` | `inherit` | 原生多模态看完整视频/抽帧：冷开场挑选、停顿动作审校、独立成片 QC |
| `subs-agy` | `agy --model gemini-4-hydrogen-medium` | `inherit` | 疑难音频复听与字幕核对（整片初稿仍走 `tools/subs/multimodal_subs.py`） |
| `cover-agy` | `agy --model gemini-4-neon-high` | `inherit` | 封面美术指导、三比例展开与 320px 小图自检 |
| `review-claude` | `claude --effort high`（禁写/执行/联网工具） | `clear` | 仅限只读代码 / skill review（不低于 `high`，严禁写文案/口播） |
| `code-codex` | `codex --profile fasthub --model gpt-6.3-astra` | `inherit` | `tools/` 排障修 bug、单测与复杂动效卡片 `cards.json` |
| `research-grok` | `grok` | `inherit` | 赛事/科技/金融实时热点与外网一手信源调研 |

## 常见组合（按需挑用）

- **看完整视频 / 独立成片 QC**：`video-astra` 直接读原片或成片 + `qc-sheet.jpg`，挑冷开场或输出按时间戳排序的问题表。
- **多模态并行出片**：整片字幕走 `multimodal_subs.py`（疑难段 `subs-agy`）∥ 封面 `cover-agy`；文案由主控或擅长中文的模型完成（勿派 Claude）。
- **热点选题 → 素材核对**：拍前 `research-grok` 查实时信源 → 拍后 `video-astra` 读原片核对口播与钩子。
- **工具改造 → 只读审查**：`code-codex` 改脚本跑单测 → diff 落文件交 `review-claude` 只读 review（不在其内调 `gh`）。

## 命令与追溯

传 `--media-dir` 自动写 `logs/workers/<run_id>/`、`logs/workers-trace.json/.md`（随复盘同步 Drive）与 `logs/timeline.txt`；派活 prompt 写清目标路径、写入白名单、禁止改共享台账与返回格式即可。

```bash
python tools/workers/run_worker.py run --preset video-astra --role final-qc \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug --prompt "..."
python tools/workers/run_worker.py resume <run_id> \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug --prompt "追问或返工指令..."
python tools/workers/run_worker.py history --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
```
