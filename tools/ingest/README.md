# ingest

把手机未重命名导出收进 `~/Movies/running-content/YYYY-MM-DD-slug/`。

```bash
.venv/bin/python tools/ingest/ingest_run_media.py \
  --src <导出目录> \
  --date YYYY-MM-DD \
  --slug topic \
  --episode-dir episodes/YYYY-MM-DD-slug
```

默认 dry-run。确认角色后加 `--apply`。`VID_` 文件若 mtime 和「开始 + 时长」差超过 5 分钟，会把 mtime 改成结束时间，供 HUD `file-modified` 对齐。

`--apply` 后会锁原片↔FIT（写入 `logs/program.json` 的 `source_sync`），并自动对 `open`/`close`/`run` 做句间停顿检测（默认 Silero VAD），**只把保留区间写入 `logs/program.json`（`--record`），不重编码原片**，并写 `logs/pause-cuts.txt`。冻结前把 `cut` 改成 `keep` 再 `--apply-cuts`。再跑 `--record` 会保留清单里已经写成 `keep`、且原片时间没变的那一刀。还没有字幕初稿时 `--apply-cuts` 不会把时间表标成字幕过期。有初稿且刀真的变了才标过期；已经过期的，再空跑一次也不会清掉。已经有审片清单的，会重写清单并重抽音频；贴图签名过期也不中断这次重写，过期贴图留到确认导出时拒绝。不需要句间刀时加 `--skip-pause-trim`。

已收过素材需单独补跑句间刀（默认 dry-run，确认后加 `--record`）：

```bash
.venv/bin/python tools/ingest/trim_talk_pauses.py \
  --media-dir ~/Movies/running-content/YYYY-MM-DD-slug \
  --record \
  --targets open,close,run
```

流程见 skill `p3-ingest`。
