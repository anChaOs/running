# 发布后清临时文件清单

`published` 之后准备清理 `~/Movies/running-content/YYYY-MM-DD-slug/` 时按需加载。

## 保留（KEEP）

| 保留 | 说明 |
| --- | --- |
| 原片 | `raw/` 下的 `open-raw` / `run-*` / `close-raw`（旧期在根目录；无 `*-raw` 则留 `open`/`close`） |
| 成片 | **仅一份**：`upload/<标题>.mp4`；根目录不要再留同名成片；勿留 `*-no-burn` / 额外 `run-final` |
| 封面 / 外挂 | `upload/` 内三封面 + `subtitles.srt`；正式封面在 `covers/`（与 `upload/` 须为硬链同 inode，旧期可能在根） |
| 审片播放清单 | `preview/YYYY-MM-DD-review-preview.edl`（旧期在根） |
| 封面自拍原图 | `stills/`（或旧期根目录）里的自拍源照片 |
| 数据 | `data/`（或旧期根目录）里的 FIT、`weather-hourly.json`、`stats-*.jpg` |
| `logs/` | 制作日志。已同步到 Google Drive `running-retrospect/`；本地留到满 7 天归档，清临时不删 |
| `publish-report.html` | 发布报告，在素材根目录。清临时不删 |

仓库只保留 `subtitles.txt`，清理媒体临时文件时不要改它。跑鞋账本一律不动。

## 删除（DELETE）

缺了就跳过，不要报错停住：

| 删 | 说明 |
| --- | --- |
| `*-no-burn.mp4` | 无字幕备份；**永远不留**。烧字成片定稿/改名后立刻进废纸篓，不必等抖音 |
| 多余 `YYYY-MM-DD-run-final.mp4` | 已有标题烧字成片时的旧名/无字幕备份 |
| `*-run-final-pre-*.mp4` | 拼片备份（冷开场前、修剪前等） |
| `close-stats` 等渲染中间件 | 叠了数据的 close 中间件、其它可再生成的渲染产物 |
| 剪过的 `open` / `close` | **仅当**已有对应 `open-raw` / `close-raw` 时删；没有 `-raw` 则上面 KEEP 已要求保留 |
| `hud-renders/` | HUD preview / 透明层；可再跑 `p3-hud` |
| `audio-renders/` | 音频降噪分段缓存与 `program-audio.m4a`；可再跑 `tools/audio/pipeline.py` |
| `asr/` | 转写中间产物 |
| `qc/` | 抽帧核对图 |
| `cover-candidates/` / `cover-work/` | 封面候选帧与抠图工作目录 |
| `cold-open/` | 冷开场中间件 |
| `yt-drive-chunks/` | Drive 分块本地暂存工作目录 |
| `preview/*.srt`（或根 `YYYY-MM-DD-review-preview.srt`） | 审片清单旁的外挂。用户说留下才留 |
| 其它预览旁路 | 旧的 `*-review-preview.mp4` 等可再生成的预览片。`YYYY-MM-DD-review-preview.edl` 不在此列 |
| `*.bak`、`.DS_Store` | 备份后缀与系统垃圾 |

## 流程（PROCESS）

1. **只进废纸篓，禁止 `rm`。** 按上面 KEEP / DELETE 清单，把确认可清的临时目录/文件移入 `~/.Trash/`（同名冲突先改名再移），严禁动 KEEP 项（含 `raw/`、`upload/`、`covers/`、`preview/*.edl`、`stills/`、`data/`、`logs/`、`publish-report.html`）。
2. 移完后执行 `todo_list.py mark cleanup done`，把实际移入废纸篓的项与腾出的体积报给用户（若用户事先要求先审清单再清，则先列体积等确认）。
3. 这里**不要**整夹归档或删掉整个媒体目录；满 7 天整夹搬走走 `p3-archive`。
