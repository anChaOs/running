# 2026-12-31 hakone-lineup 素材索引

## 本地素材目录

`~/Movies/running-content/2026-12-31-hakone-lineup/`

## 重命名结果

### 视频素材

- `VID_20261231_041811_014.mp4` -> `raw/2026-12-31-open.mp4`
- `VID_20261231_042519_015.mp4` -> `raw/2026-12-31-run-a.mp4`
- `VID_20261231_061118_016.mp4` -> `raw/2026-12-31-run-b.mp4`
- `VID_20261231_072203_017.mp4` -> `raw/2026-12-31-close.mp4`

### 跑步数据

- `482827667933004088_26a788c6d5.fit` -> `data/2026-12-31-run-data.fit`（第 1 段 2026 跑，04:19:15–06:10:11，20.260 km）
- `482827667930906834_75639c7d96.fit` -> `data/2026-12-31-run2-1231.fit`（第 2 段 1231 跑，06:10:42–07:18:31，12.310 km）
- `Screenshot_2026-12-31-07-27-18-855_com.yf.smart.coros.dist.jpg` -> `data/2026-12-31-stats-01.jpg`（第 1 段 20.26 km 截图）
- `Screenshot_2026-12-31-07-27-26-093_com.yf.smart.coros.dist.jpg` -> `data/2026-12-31-stats-02.jpg`（第 2 段 12.31 km 截图）

## 时间顺序依据

- 04:18:11：`open`（61.067s 开表滴声起走 FIT1，校准 `clock_offset_s=+3.266s`）
- 04:25:19：`run-a`（FIT1 第 1 段 20.26 km 主口播）
- 06:11:18：`run-b`（FIT2 第 2 段 12.31 km 起跑记录）
- 07:22:03：`close`（两段停表后总结，均分叠 2 张高驰截图 + `outro-uplift-120bpm` 收尾 BGM）

## 素材关联

- `open`：`raw/2026-12-31-open.mp4`
- `run-a`：`raw/2026-12-31-run-a.mp4`
- `run-b`：`raw/2026-12-31-run-b.mp4`
- `close`：`raw/2026-12-31-close.mp4`
- FIT1（20.26 km）：`data/2026-12-31-run-data.fit`
- FIT2（12.31 km）：`data/2026-12-31-run2-1231.fit`
- 跑后截图：`data/2026-12-31-stats-01.jpg`、`data/2026-12-31-stats-02.jpg`
- 自拍原图：`stills/2026-12-31-selfie.jpg`
- 跑鞋 / HUD：`-sn "1080v14"`，FIT1 `open`/`run-a` `-sk 203.92` / FIT2 `run-b` `-sk 216.23`（`qtrle`，`--weather-city shanghai`，开表滴声校准 `clock_offset_s=+3.266s`）
- 封面（方向 A 午夜深蓝战术板三比例独立构图）：`covers/cover-16x9-1920x1080.jpg`、`covers/cover-4x3-1920x1440.jpg`、`covers/cover-3x4-1080x1440.jpg`

## 制作状态

- ingest: done
- shoes: done
- hud: done
- cover: done
- preview: done（冷开场 `raw/2026-12-31-run-a.mp4` 497.72–507.55s「如果是16个人选10个人然后再做全排列，那这个数字将达到291亿种组合」9.80s + `close-stats` 双截图；成片 18:34）
- qc: done
- subs: done（`gemini-4-neon-high`，`effort=high`，373 条，force_align 372/373 锚定 + check_subs 0 硬失败过门）
- loudness: done（`close` 段 `outro-uplift-120bpm` BGM `logs/close-bgm-plan.json`）
- burn: deprecated
- final: done（`2026-12-31-run-final.mp4`，18:34，1080p30 HEVC + AAC -16.0 LUFS，`final-qc` 10+7 帧全检通过）
- upload: done（YouTube: https://youtu.be/tWLLDC35LYY；Bilibili: https://www.bilibili.com/video/BV1512UzfEPv；抖音: https://v.douyin.com/cDDE7neutG4/）
