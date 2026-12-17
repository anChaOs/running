---
name: p3-publish
description: 发布收尾：final-qc 通过后自动打包 upload/、用 Typora 打开 plan.md（方便用户发抖音）并并行触发 B 站 & YouTube 云端发布；双链齐后自动写 published、squash 合 episode PR、出发布报告并同步复盘到 Google Drive、将临时中间产物移入废纸篓。抖音短链不挡 published。满 7 天归档见 p3-archive。
---

# 发布收尾

本步遵守 `p3-episode` 全局协议。流程：**自动打包 `upload/` → 自动打开 `plan.md`（供用户发抖音）∥ 云端上传 B 站 & YouTube → 双链齐自动 `published` & squash 合 episode PR → `/p3-publish-report` 并同步复盘到 Google Drive → 临时目录移入废纸篓**。

## 不要做的事

- 缺 B 站或 YouTube 任一链接时不要写 `published` 或合 PR（抖音短链不挡 `published`，随后补写）
- 只自动合 **episode 内容 PR**；skill / 工具类 PR 必须等用户合
- 清临时严禁 `rm` / `rm -rf`，只移入 `~/.Trash/`，且绝不动原片、`upload/`、`covers/`、`preview/*.edl`、`logs/`、`publish-report.html`
- 云端上传失败时停下报日志，禁止未经同意回退本机直传；满 7 天整夹搬盘走 `/p3-archive`

## 打包与云端发布

核对 `logs/todo.md` 中 `final-export` 与 `final-qc` 均为 `done` 后打包 `upload/`（不重编码）：

```bash
python tools/publish/pack_upload.py \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
  --episode-dir episodes/YYYY-MM-DD-slug
```

确认 `upload/` 含烧字 `.mp4`、三封面（4:3 / 3:4 / 16:9）与 `subtitles.srt` 后：
1. **自动打开 `plan.md`**，方便用户直接对照发抖音（成片取 `upload/` 那份，短链发完后随时补写）：
   ```bash
   open -a Typora episodes/YYYY-MM-DD-slug/plan.md
   ```
2. **并行自动发 B 站 & YouTube**：
   ```bash
   python tools/publish/publish_cloud.py upload \
     --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
   ```

## 双链齐 → 自动收尾

B 站 BV 与 YouTube 链接齐备（`logs/todo.md` 中 `bilibili`、`youtube` 均为 `done`）后自动执行：

1. 写入 `episode.md`「发布」栏并改 `status: published`，记墙钟日志并 `todo_list.py mark published done`。
2. **squash 合并该期 episode PR**：`gh pr merge --squash --delete-branch`。
3. **出发布报告并同步复盘到 Google Drive**：走 `/p3-publish-report` 生成 `publish-report.html`，并跑：
   ```bash
   python tools/publish/sync_retrospect_drive.py \
     --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
   ```
4. **清临时进废纸篓**：按 [cleanup-checklist.md](references/cleanup-checklist.md) 的 DELETE 项将临时渲染/缓存目录移入 `~/.Trash/`（严禁 `rm`），标 `todo_list.py mark cleanup done`，把最终双链、PR、Drive 同步结果与清理明细一并汇报给用户。
