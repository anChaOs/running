# `tools/audio/` — 声明式音频后期管线

为「边跑边说」路跑口播设计的分层、可插拔、按 Stage 内容哈希缓存的音频后期管线，配置真源在 `tools/export-spec.json` 的 `audio` 节。Python 依赖见 `tools/audio/requirements.txt`（`numpy`、`scipy`），系统依赖为 `ffmpeg`。

## Stage 顺序

1. `extract_raw`：按 `logs/program.json` 帧边界抽 48 kHz 立体声原始节目音频（不含 `whoosh.wav`）。
2. `denoise`：可插拔语音增强引擎（默认 `deepfilternet3`，`-a 12 dB` 温和压低大车突兀峰，保留户外空气感）。二进制默认定位 `~/Movies/running-content/.models/bin/deep-filter`（可用 `DEEP_FILTER_BIN` 覆盖）。
3. `dynamics`：`highpass=90` + 不抬静音段的 `acompressor`（替代旧 `dynaudnorm m=8`）。
4. `de_event`：基于 `words.json` 词级保护（`pad_l=45ms, pad_r=70ms`）的高频频段柔化（`1300 Hz` 零相位分频，低中频 `0 dB` 不动，仅非说话间隙内短促高频吸鼻压 `-15 dB`）；缺 `words.json` 时自动安全跳过。
5. `sfx`：在降噪之后按 `logs/program.json` 的 `wind` 接缝精确混回 `whoosh.wav`，并在动效卡片（`overlays[]` 中 `role="graphic"`）的 `program_start_s` 自动叠加极轻的 `card-pop.wav` 提示音（说话瞬间自动压低 `-3.5 dB`；可用 `--no-card-sfx` 关闭）。
6. `bgm`：支持单曲全片铺底（`--bgm`）、单段定时 BGM（`--bgm` + `--bgm-start`）以及**按章节多段 BGM 自动编排**（`--bgm-auto story|steady|interval` 或 `--bgm-plan <json>`，自动读取 `~/Movies/running-content/.bgm/manifest.json`、做中频 `1600 Hz` 挖槽与词级说话自动压低，并支持无缝 Loop + 自然 Tail；用 `--no-bgm` 一键关闭）。
7. `loudnorm`：两遍线性响度校准（`-16 LUFS / -1.5 dBTP / LRA 7`）→ `audio-renders/program-audio.m4a`。

## 与成片工作流并行使用

```bash
# 0. 首次初始化本地公共零版权器乐 BGM 曲库（~/Movies/running-content/.bgm/manifest.json）：
python tools/audio/generate_bgm_library.py

# 1. 审字幕期间（subs: waiting-review），与 hud --prep-alpha 并行提前跑重计算缓存：
python tools/audio/pipeline.py prep --media-dir ~/Movies/running-content/YYYY-MM-DD-slug

# 2. force_align 产出 words.json 后，复用 DF3 缓存约 20–30s 收尾（可选 --bgm-auto story 开启开场+收尾多段 BGM，--no-bgm 关闭）：
python tools/audio/pipeline.py finalize --media-dir ~/Movies/running-content/YYYY-MM-DD-slug --bgm-auto story

# 3. A/B 对比任意片段的不同 Profile：
python tools/audio/pipeline.py ab \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
  --start 475 --dur 50 --profiles raw-bypass,outdoor-run \
  --out-dir /tmp/audio-ab
```

`final_export.py --confirmed` 会自动复用已缓存的 `audio-renders/program-audio.m4a`（或按需自动补跑）；需要回退旧纯 ffmpeg 音频链时加 `--no-audio-pipeline`。
