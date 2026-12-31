# `tools/workers` — 异构子代理统一调度与追溯封装

主控无关（无论主控是 AGY、Claude Code、Codex 还是 Grok）的子代理统一派发入口 `run_worker.py`。

## 核心保障

1. **全权限 + 严格非交互 + 宽裕超时**：所有 CLI 均自动附带全权限绕过参数，强制关闭 stdin（`DEVNULL`），默认超时 **1800s（30 分钟，适配 `--effort high` 深度思考与长视频分析）**，超时按进程组强杀不留孤儿进程。
2. **默认代理策略（基于本机实测）**：
   - `claude`：默认 `clear`（清除 `http_proxy/https_proxy/all_proxy` 等并设 `NO_PROXY='*'`）——本机指向 Tailscale 内网端点，带代理会卡死，清代理 ~3.7s 返回。
   - `grok`：默认 `inherit`（保留代理）——实测带代理 ~5.6s，清代理 ~12.3s，且外网检索更稳。
   - `codex` / `agy`：默认 `inherit`，均可通过 `--proxy-mode clear|inherit|auto` 覆盖。
3. **`codex` 默认组合**：`--profile fasthub --model gpt-6.3-astra`（原生多模态最强，可直接看完整视频理解内容）。
4. **全链路可追溯 + 完成后可 `resume`**：
   - 单次明细落盘：`<media_dir>/logs/workers/<run_id>/`（含 `meta.json`、`prompt.txt`、`stdout.txt`、`stderr.txt`、`output.txt`，自动记录底层 `session_id` 与续接时的 `parent_run_id`）。
   - 单期汇总索引：`<media_dir>/logs/workers-trace.json` 与 `workers-trace.md`（位于 `logs/` 顶层，会被 `sync_retrospect_drive.py` 自动同步到 Google Drive 复盘归档）。
   - 墙钟自动记入：`<media_dir>/logs/timeline.txt`（失败同步记 `logs/failures.md`）。
   - **支持 4 个 CLI 统一续接**：完成工作后可用 `run_worker.py resume <run_id> --prompt "..."` 沿原 `session_id` 继续追问/返工（`codex exec resume` / `claude --resume` / `grok --resume` / `agy --resume`），新生成的 `run_id` 会自动挂接 `parent_run_id` 形成追溯链。

## 常用命令

```bash
# 查看内置预设组合
python tools/workers/run_worker.py presets

# 预演命令与代理策略（不真实调用）
python tools/workers/run_worker.py run --preset video-astra --role final-qc \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
  --prompt "看完整成片并核查接缝与字幕安全区" --dry-run

# 实际调用并回写结果到文件（例：Claude 只读 review 代码，preset 默认 --effort high）
python tools/workers/run_worker.py run --preset review-claude --role code-review \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
  --prompt-file /path/to/review-prompt.txt \
  --out /tmp/code-review.md

# 子代理完成后沿原上下文继续追问 / 返工（自动复用 session_id 并串联 parent_run_id）
python tools/workers/run_worker.py resume <run_id> \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
  --prompt "把第 2 条问题再展开核对一下"

# 追溯历史调用与单次详情
python tools/workers/run_worker.py history --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
python tools/workers/run_worker.py show <run_id> --media-dir ~/Movies/running-content/YYYY-MM-DD-slug --with-output
```
