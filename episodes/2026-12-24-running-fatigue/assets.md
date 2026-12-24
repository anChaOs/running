# 2026-12-24 running-fatigue 素材索引

## 本地素材目录

`~/Movies/running-content/2026-12-24-running-fatigue/`

## 重命名结果

### 视频素材

- `VID_20261224_061158_022.mp4` -> `raw/2026-12-24-open.mp4`
- `VID_20261224_063813_023.mp4` -> `raw/2026-12-24-run-a.mp4`
- `VID_20261224_071539_024.mp4` -> `raw/2026-12-24-close.mp4`

### 跑步数据与图片

- 高驰 MCP FIT (`labelId=482665230927691780`) -> `data/2026-12-24-run-data.fit`（`9.687 km` / `57:18` / 均配 `5'55"` / 均心 `142`）
- `Screenshot_2026-12-24-07-21-50-292_com.yf.smart.coros.dist.jpg` -> `data/2026-12-24-stats-01.jpg`
- `1798068129997.jpg` -> `stills/2026-12-24-selfie.jpg`

## 时间顺序依据

- 06:11:58：`open`（开表滴声校准 `t=47.872s`，`clock_offset_s=+0.865s`）
- 06:38:13：`run-a`
- 07:15:39：`close`

## 素材关联

- `open`：`raw/2026-12-24-open.mp4`
- `run-a`：`raw/2026-12-24-run-a.mp4`
- `close`：`raw/2026-12-24-close.mp4`
- `FIT`：`data/2026-12-24-run-data.fit`
- `stats`：`data/2026-12-24-stats-01.jpg`
- `HUD`：`-sn "C202 7" -sk 421.17`（`qtrle`，`--weather-city shanghai`）

## 动效卡片（overlays，4 大类，共 8 条加长渐进滚动卡片）

详见 `~/Movies/running-content/2026-12-24-running-fatigue/overlays/render_overlays.py`（均按强制对齐后真实口型时间戳定制 32–42s 停留时长并入表 `logs/program.json`）：

- 01 酸爆了：`animated/fatigue-01-acidosis-0-overview-alpha.mov`（`02:33.5–03:05.5`，32s）/ `animated/fatigue-01-acidosis-a-fast-alpha.mov`（`05:35.5–06:09.5`，34s）/ `animated/fatigue-01-acidosis-b-slow-alpha.mov`（`07:02.0–07:40.0`，38s）
- 02 能量不足：`animated/fatigue-02-energy-a-pcr-alpha.mov`（`08:39.0–09:21.0`，42s）/ `animated/fatigue-02-energy-b-glycogen-alpha.mov`（`09:53.0–10:35.0`，42s）
- 03 肌肉受损：`animated/fatigue-03-muscle-a-damage-alpha.mov`（`11:22.0–12:04.0`，42s）
- 04 环境与大脑限速：`animated/fatigue-04-env-brain-a-heat-alpha.mov`（`13:39.5–14:19.5`，40s）/ `animated/fatigue-04-env-brain-b-brain-alpha.mov`（`14:21.5–15:01.5`，40s）

## 封面（已定稿：候选 A 深暖炭灰杂志拆解风）

- 16:9：`covers/cover-16x9-1920x1080.jpg`
- 4:3：`covers/cover-4x3-1920x1440.jpg`
- 3:4：`covers/cover-3x4-1080x1440.jpg`
- 候选存档：`cover-candidates/candidate-a-editorial.jpg` / `cover-candidates/candidate-b-track.jpg`

## 制作状态

- ingest: done
- shoes: done
- hud: done
- cover: done
- preview: done
- qc: done
- subs: done
- loudness: done
- burn: deprecated
- final: done
- upload: done
