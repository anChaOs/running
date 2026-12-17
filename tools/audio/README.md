# `tools/audio/` — 声明式音频后期管线

为「边跑边说」路跑口播设计的分层、可插拔、按 Stage 内容哈希缓存的音频后期管线，配置真源在 `tools/export-spec.json` 的 `audio` 节。Python 依赖见 `tools/audio/requirements.txt`（`numpy`、`scipy`），系统依赖为 `ffmpeg`。

## Stage 顺序

1. `extract_raw`：按 `logs/program.json` 帧边界抽 48 kHz 立体声原始节目音频（不含 `whoosh.wav`）。
2. `denoise`：可插拔语音增强引擎（默认 `deepfilternet3`，`-a 12 dB` 温和压低大车突兀峰，保留户外空气感）。二进制默认定位 `~/Movies/running-content/.models/bin/deep-filter`（可用 `DEEP_FILTER_BIN` 覆盖）。
3. `dynamics`：`highpass=90` + 不抬静音段的 `acompressor`（替代旧 `dynaudnorm m=8`）。
4. `de_event`：基于 `words.json` 词级保护（`pad_l=45ms, pad_r=70ms`）的高频频段柔化（`1300 Hz` 零相位分频，低中频 `0 dB` 不动，仅非说话间隙内短促高频吸鼻压 `-15 dB`）；缺 `words.json` 时自动安全跳过。
5. `sfx`：在降噪之后按 `logs/program.json` 的 `wind` 接缝精确混回 `whoosh.wav`。
6. `bgm`：预留极轻铺底混音 Stage（默认关闭；传入 `--bgm <path>` 时自动 `1600 Hz -4 dB` 挖槽 + `-33 LUFS` 铺底）。
7. `loudnorm`：两遍线性响度校准（`-16 LUFS / -1.5 dBTP / LRA 7`）→ `audio-renders/program-audio.m4a`。

## 与成片工作流并行使用

```bash
# 1. 审字幕期间（subs: waiting-review），与 hud --prep-alpha 并行提前跑重计算缓存：
python tools/audio/pipeline.py prep --media-dir ~/Movies/running-content/YYYY-MM-DD-slug

# 2. force_align 产出 words.json 后，复用 DF3 缓存约 20–30s 收尾（含去吸鼻、whoosh、两遍响度）：
python tools/audio/pipeline.py finalize --media-dir ~/Movies/running-content/YYYY-MM-DD-slug

# 3. A/B 对比任意片段的不同 Profile：
python tools/audio/pipeline.py ab \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
  --start 475 --dur 50 --profiles raw-bypass,outdoor-run \
  --out-dir /tmp/audio-ab
```

`final_export.py --confirmed` 会自动复用已缓存的 `audio-renders/program-audio.m4a`（或按需自动补跑）；需要回退旧纯 ffmpeg 音频链时加 `--no-audio-pipeline`。
