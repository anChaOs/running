# 远端 B 站双封面上传器（共用 GCS staging：支持东京 SSH 与 Cloud Run）

与 `cloud_yt/` 共用同一套 `us-west1` GCS Bucket（`gs://running-yt-stage-<project>/staging/<slug>/video.mp4`）。Mac 只需上传一次视频到 GCS，即可同时触发 YouTube 和 B 站远端投稿并立刻合盖断网。

支持两种执行器（通过 `config.json` 的 `runner` 或 CLI `--runner` 切换）：
- **`ssh`（推荐，`aliyun_jp` 东京轻量机，默认线路 `qn`）**：利用 GCS 北美→日本每月 **100 GB Always Free** 出站额度，月更 30 期（约 75 GiB）**GCP 费用为 HK$0**，且不需在东京机安装 `gcloud` 或保存永久 GCP 凭据（每次触发通过 stdin 传短期 OAuth token，读取后立即删除）。
- **`cloud-run`（备用，`us-west1` Cloud Run Job，默认线路 `ws`）**：免维护，但公网出站超出 1 GiB/月后按 `$0.12/GiB` 计费（消耗月度赠金）。

## 线路实测记录

- **2026-12-07 东京轻量机 `aliyun_jp`（`47.79.85.183`）实测**（完整报告见 [`docs/2026-12-07-gcp-billing-and-tokyo-bili-bench.md`](../../../docs/2026-12-07-gcp-billing-and-tokyo-bili-bench.md)）：
  - `us-west1` GCS → `aliyun_jp` 下载 50 MiB：单线程 **22.54 MiB/s（180.3 Mbps）**；
  - `member.bilibili.com/preupload` 无 `-412` 风控；
  - **`qn`**（分配 `upcdntxa`，`43.169.32.234`）10 MiB PUT 实测 **20.10 MiB/s（160.8 Mbps）**；
  - `ws`（分配 `upcdnalia`，`155.102.209.201`）实测 **5.22 MiB/s（41.7 Mbps）**；`bda2`（国内 IP）超时。
- **2026-11-27 美西 `us-west1` Cloud Run 实测**：
  - 出口 IP 调 `member.bilibili.com` 未触发 `-412` 异地风控；
  - `ws`（`zone=cs`，分配 `upcdntxa`）10 MiB PUT 实测 `3.64 MiB/s`（`qn` 分配 `upcdnalia` 为 `2.15 MiB/s`），`bda2` 仅 `0.13 MiB/s`、`tx` 超时、`bldsa` 证书过期。

## 一次性部署

### 方式一：东京 SSH（推荐，零 GCP 出站费）

```bash
chmod +x tools/publish/cloud_bili/deploy_ssh.sh
tools/publish/cloud_bili/deploy_ssh.sh aliyun_jp
```

### 方式二：GCP Cloud Run Job（备用）

```bash
chmod +x tools/publish/cloud_bili/deploy.sh
tools/publish/cloud_bili/deploy.sh <GCP_PROJECT_ID>
```

## 日常使用

```bash
# 1. 触发远端投稿（若 YouTube 已把 video.mp4 传进 GCS staging，自动跳过视频重传）
.venv/bin/python tools/publish/bilibili_cloud.py upload \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug

# 2. 稍后取回 BV 号与链接并标 bilibili: done
.venv/bin/python tools/publish/bilibili_cloud.py result \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug

# 3. 本机 cookies.json renew/重新扫码后同步到远端（按当前 runner 自动同步到 SSH 或 Secret Manager）
.venv/bin/python tools/publish/bilibili_cloud.py sync-cookies

# 如需临时切换执行器（例如从 ssh 切回 cloud-run）
.venv/bin/python tools/publish/bilibili_cloud.py upload \
  --runner cloud-run -l ws \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
```
