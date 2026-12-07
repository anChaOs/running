# GCP 账单审计与东京轻量机 B 站上传实测报告

日期：2026-12-07  
涉及项目：`andrew88100311`（结算账号 `0116E4-8C0F50-BD1BAB`）  
涉及工具：`tools/publish/youtube_cloud.py`、`tools/publish/bilibili_cloud.py`、`tools/publish/cloud_bili/`

## 1. 结论

1. **当前 GCP 账单 100% 来自 B 站上传的 Cloud Run 公网出站流量**：2026-12-01 至 2026-12-06（6 天发 6 期）原始使用费 **HK$14.59**（赠金/免费额度抵扣 **-HK$12.80**，12 月 1 日领赠金前实付 **HK$1.79**），全月预测原始费用约 **HK$46.72**。GCS 存储/读取与 YouTube 上传均为 **HK$0**。
2. **切到东京轻量机（`aliyun_jp`）拉 GCS 再传 B 站完全可行且更快**：
   - `us-west1` GCS → `aliyun_jp` 下载实测 **22.5 MiB/s（180 Mbps）**，日本地区享 **100 GB/月** GCS Always Free 出站，月更 30 期（约 75 GiB）**GCP 费用降为 HK$0**。
   - `aliyun_jp` → B 站 `member.bilibili.com/preupload` 无 `-412` 风控；**`-l qn`** 分配腾讯云海外节点 `upcdntxa`，单流 PUT 实测 **20.10 MiB/s（161 Mbps）**，比 `us-west1` Cloud Run 的 `ws`（3.64 MiB/s）快 **5.5 倍**。
3. **架构改造**：在 `bilibili_cloud.py` 新增 `--runner ssh` 模式（配合 `cloud_bili/ssh_worker.py` 和 `cloud_bili/deploy_ssh.sh`），保持与 YouTube 共用 GCS `staging/<slug>/video.mp4` 及触发后 Mac 立刻合盖断网的体验，同时完整保留 `--runner cloud-run` 作为回退选项。

## 2. GCP 账单拆解（2026-12-01 – 2026-12-06）

来源：Google Cloud Console 结算报告（项目 `andrew88100311`，分组依据：服务）。

| 费用环节 | 配置 | 12/1–12/6 费用 | 说明 |
| :--- | :--- | :--- | :--- |
| **GCS 存储与读取** | `us-west1` Standard + `staging/` 1 天自动删除 | **HK$0** | 入站免费；同区 Cloud Run 读取免费；日均存储远低于美区 5 GB-月免费额度 |
| **Cloud Run 算力** | 2 vCPU / 8 GiB RAM（按次执行，零空转） | **HK$0** | 内存免费额度 360,000 GiB·秒/月（够 8 GiB 跑 12.5 小时），日更用不完 |
| **YouTube 上传流量** | `running-yt-upload` → YouTube Data API v3 | **HK$0** | GCP 传往 YouTube 等 Google 自家产品免收出站流量费 |
| **B 站上传流量** | `running-bili-upload` (`us-west1`) → `upcdntxa` (`ws`) | 原始 **HK$14.59** / 实付 **HK$1.79** | SKU：`Cloud Run Network Internet Data Transfer Out North America to North America`；超 1 GiB/月免费额度后按 $0.12/GiB（约 HK$0.94/GiB）计费 |

核对用量：`tools/export-spec.json` 成片规格为 1080p30 HEVC `28M` 码率 + `192k` AAC（约 211 MB/分钟），单集 10–12 分钟约 **2.0–2.5 GiB**。12/1–12/6 连续发布 6 期，平均 **HK$2.43/期**（约 2.6 GiB/期），全月预测约 **HK$46.72**，与实际发布量严丝合缝。

## 3. 东京轻量机（`aliyun_jp`）实测数据（2026-12-07）

### 测试节点信息
- SSH 别名：`aliyun_jp`
- 出口 IP：`47.79.85.183`（Tokyo, JP，`AS45102 Alibaba (US) Technology Co., Ltd.`）

### 3.1 `us-west1` GCS → `aliyun_jp` 下载测速（50 MiB）
测试对象：`gs://running-yt-stage-andrew88100311/staging/` 真实 50 MiB 数据（HTTP Range `0-52428799`）。

| 并发模式 | HTTP 状态 | 字节数 | 耗时 | 实测速度 | 换算 2.5 GiB 成片 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 单线程 | `206` | 52,428,800 | 2.22s | **22.54 MiB/s（180.3 Mbps）** | 约 1 分 54 秒 |
| 4 线程 | `206` | 52,428,800 | 2.30s | **21.74 MiB/s（173.9 Mbps）** | 约 1 分 58 秒 |

结论：单线程即打满轻量机约 180–200 Mbps 带宽，无需在下载侧额外复杂分片。

### 3.2 `aliyun_jp` → B 站风控与 UPOS 线路测速（10 MiB 单分片 PUT，不提交）

| 线路 (`-l`) | `preupload` 状态 | 分配 `endpoint` | 解析 IP | 10 MiB PUT 实测速度 | 换算 2.5 GiB 成片 | 评价 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`qn`** | `HTTP 200 OK=1`（无 `-412`） | `upos-cs-upcdntxa.bilivideo.com` | `43.169.32.234`（腾讯云海外） | **20.10 MiB/s（160.8 Mbps, 0.50s）** | 约 **2 分钟** | **首选**（比美西 `ws` 快 5.5 倍） |
| `ws` | `HTTP 200 OK=1`（无 `-412`） | `upos-cs-upcdnalia.bilivideo.com` | `155.102.209.201`（阿里云海外） | 5.22 MiB/s（41.7 Mbps, 1.92s） | 约 8 分钟（单流） | 备用 |
| `bda2` | `HTTP 200 OK=1` | `upos-cs-upcdnbda2.bilivideo.com` | `61.147.237.41`（国内电信） | 写入超时（timed out） | 不可用 | 禁用 |

## 4. 方案对比（按月更 30 期 × 2.5 GiB = 75 GiB 估算）

| 指标 | 原方案：`us-west1` Cloud Run (`ws`) | 新方案：`aliyun_jp` SSH (`qn`) |
| :--- | :--- | :--- |
| 单集总耗时 | 约 3.5 分钟（12/7 实测 `3m23s`） | 约 **4 分钟**（下载 ~2m + 上传 ~2m） |
| GCP 费用 | 约 **HK$47–70/月**（消耗 HK$78.38 月度赠金） | **HK$0**（在 GCS 北美→日本 100 GB/月免费额度内） |
| 轻量机月流量消耗 | 0 | 约 **150 GiB/月**（双向 5 GiB/期） |
| Mac 触发后可合盖断网 | 是（`--async`） | 是（SSH `nohup` 后台异步） |
| 远端是否存永久 GCP 凭据 | Service Account | 否（每次仅通过 stdin 传短期 OAuth token，读取后立即删） |

## 5. 切换与回退方式

```bash
# 一次性部署到 aliyun_jp（自动写 ~/.bili-cloud/config.json: runner=ssh, default_line=qn）
chmod +x tools/publish/cloud_bili/deploy_ssh.sh
tools/publish/cloud_bili/deploy_ssh.sh aliyun_jp

# 日常上传与取结果命令不变（仍复用 YouTube 已传进 GCS 的 video.mp4）
.venv/bin/python tools/publish/bilibili_cloud.py upload --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
.venv/bin/python tools/publish/bilibili_cloud.py result --media-dir ~/Movies/running-content/YYYY-MM-DD-slug

# 如需临时切回 Cloud Run
.venv/bin/python tools/publish/bilibili_cloud.py upload --runner cloud-run -l ws --media-dir ~/Movies/running-content/YYYY-MM-DD-slug
```
