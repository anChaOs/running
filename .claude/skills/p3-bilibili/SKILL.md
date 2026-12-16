---
name: p3-bilibili
description: 用 tools/publish/bilibili_cloud.py 经 GCS + 东京 SSH（默认 aliyun_jp + qn，备用 Cloud Run us-west1 + ws）把本期 upload/ 成片双封面投到 B 站（16:9 cover + 4:3 cover43），与 p3-youtube 共用 GCS staging 并行触发。用户说 B 站上传、投 B 站、自动发 B 站时用。独立于 p3-publish：只负责投稿拿 BV；双链齐后走 p3-publish。
---

# B 站自动投稿

默认走 **GCS + 东京 SSH（`tools/publish/bilibili_cloud.py`，`aliyun_jp` + `qn` 线路，备用 `--runner cloud-run` `us-west1` + `ws`）**：与 `/p3-youtube` 复用 `gs://<bucket>/staging/<slug>/video.mp4` 并行触发，一次提交双封面（16:9 `cover` + 4:3 `cover43`），触发后 Mac 可合盖断网。本 skill 只上传，不写 `published`、不合 PR、不清临时。

## 不要做的事

- **严禁未经用户明确同意回退到 Mac 本机直传**：远端失败时只报告日志与原因并停下
- 缺成片、缺 16:9 或 4:3 封面、标题 > 80 / 简介 > 2000 码位、标签 > 10 条或单条 > 20 码位、cookie 缺失或过期时，不要硬传
- 已标 `bilibili: done` 或已有 `END bilibili-upload` 时不要重复投稿

## 前置

1. `logs/todo.md` 已有 `pack-upload: done`，`upload/` 含唯一烧字 `.mp4`、`cover-16x9-1920x1080.jpg`、`cover-4x3-1920x1440.jpg`。
2. `episodes/<slug>/plan.md` 已有「## 标题」、「### B 站」简介、「## 标签」B 站段（脚本自动定位并校字数）。
3. Cookie：`~/Movies/running-content/.biliup/cookies.json`（已同步到远端 `aliyun_jp:~/bili-uploader/cookies.json` 或 GCP Secret Manager）。

## 远端投稿（推荐统一编排；也可单跑原子脚本）

默认按 `~/.bili-cloud/config.json` 走 `ssh`（`aliyun_jp` + `-l qn`，首次部署见 `tools/publish/cloud_bili/deploy_ssh.sh`；备用 Cloud Run `us-west1` + `-l ws` 见 `deploy.sh`）。

### 推荐：双平台统一全自动（GCS 只传 1 次 → 并发 YT & B 站 → 自动落账）

```bash
python tools/publish/publish_cloud.py upload \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
# 只发 B 站：加 --platforms bilibili；触发完立刻合盖：加 --no-wait（回头跑 publish_cloud.py result）
```

### 原子脚本单跑（Step 1 stage → Step 3 B 站）

```bash
# 0. 如尚未上传 GCS，先执行 Step 1（幂等复用）
python tools/publish/stage_gcs.py upload \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug

# 1. 触发投稿（默认校验 GCS 已就绪，只传 bili_metadata.json；单跑自动补传可加 --stage）
python tools/publish/bilibili_cloud.py upload \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug

# 2. 取回 BV 并标 bilibili: done
python tools/publish/bilibili_cloud.py result \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug

# 3. 本机 cookies 更新后同步到远端（按当前 runner 自动同步到 SSH 或 Secret Manager）
python tools/publish/bilibili_cloud.py sync-cookies

# 如需临时回退到 Cloud Run
python tools/publish/bilibili_cloud.py upload \
  --runner cloud-run -l ws \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
```

## 默认参数

分区 `tid=238`（运动）、自制 `copyright=1`、并发 `--limit 6`、线路 `ssh` 默认 `-l qn`（`cloud-run` 默认 `-l ws`）、接口 `web/add/v3`（一次带 `cover` + `cover43`，投稿后改封面常报 `-400`）。

## Cookie 续期（仅失效时）

```bash
biliup -u ~/Movies/running-content/.biliup/cookies.json renew   # 失效则改 login 扫码
python tools/publish/bilibili_cloud.py sync-cookies
```

## 成功后

1. 把 `https://www.bilibili.com/video/BV…` 写入 `episode.md`「发布」栏（YouTube 仍空则保持 `status: edited`、不合 PR）。
2. 双链齐后走 `/p3-publish`。
