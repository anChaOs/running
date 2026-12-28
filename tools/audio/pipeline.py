#!/usr/bin/env python3
"""Stage-cached declarative audio pipeline orchestrator & CLI.

Workflow split (zero-wait human/agent parallelism):
  1. `prep`     — run in background during `subs: waiting-review` (parallel with `hud --prep-alpha`):
                  extract_raw -> denoise (DeepFilterNet3) -> dynamics.
                  Cached by content hash in `audio-renders/`. Does NOT need `words.json`.
  2. `finalize` — run after `force_align` produces `words.json` (reuses cached denoise in ~0s):
                  de_event (Plan 4 guarded HF de-sniffle) -> sfx (whoosh) -> bgm -> 2-pass loudnorm.
                  Writes `audio-renders/program-audio.m4a`, `logs/audio-pipeline.json`,
                  and marks `loudness-measure: done` in `logs/todo.md`.
  3. `ab`       — generate loudness-matched A/B MP3s across profiles on any `[start, dur]` window.
  4. `status`   — print current cache readiness and stage metrics.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import log_timeline  # noqa: E402
import program_edl as edl  # noqa: E402
import todo_list  # noqa: E402

from audio.context import AudioContext, audio_renders_dir  # noqa: E402
from audio.spec import AudioPipelineSpec, StageSpec, list_profiles, load_audio_spec  # noqa: E402
from audio.stages import STAGE_RUNNERS, StageResult, extract_raw_program_wav  # noqa: E402

SH = ZoneInfo("Asia/Shanghai")
DEFAULT_FINAL_AUDIO_NAME = "program-audio.m4a"
PIPELINE_LOG_NAME = "audio-pipeline.json"
PREP_STAGE_NAMES = ("denoise", "dynamics")
FINALIZE_STAGE_NAMES = ("de_event", "sfx", "bgm", "loudnorm")


@dataclass(frozen=True)
class PipelineRun:
    mode: str
    output_path: Path
    spec: AudioPipelineSpec
    program_sig: str
    words_sig: str
    stages: tuple[StageResult, ...]
    manifest_path: Path

    @property
    def warnings(self) -> list[str]:
        out: list[str] = []
        for s in self.stages:
            out.extend(s.warnings)
        return out


def final_audio_path(media_dir: Path | str) -> Path:
    return audio_renders_dir(media_dir) / DEFAULT_FINAL_AUDIO_NAME


def pipeline_log_path(media_dir: Path | str) -> Path:
    return Path(media_dir).expanduser().resolve() / "logs" / PIPELINE_LOG_NAME


def _chain_hash(prev_sig: str, stage: StageSpec, extra: str = "") -> str:
    payload = f"{prev_sig}|{stage.name}|{stage.config_hash()}|{extra}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _stage_extra_sig(stage: StageSpec, ctx: AudioContext) -> str:
    if stage.name == "de_event":
        return f"words={ctx.words_sig}"
    if stage.name == "sfx":
        parts = [f"seams={ctx.whoosh_seam_frames()}"]
        if bool(stage.params.get("card_sfx_enabled", True)):
            cues = ctx.card_cue_times_s()
            if cues:
                parts.append(f"cards={cues}")
                parts.append(f"words={ctx.words_sig}")
                custom_pop = stage.params.get("card_sfx_path")
                pop_p = Path(str(custom_pop)).expanduser().resolve() if custom_pop else getattr(ctx, "card_sfx_path", None)
                if pop_p is not None and pop_p.is_file():
                    st = pop_p.stat()
                    parts.append(f"pop={st.st_size}:{st.st_mtime_ns}")
        return "|".join(parts)
    if stage.name == "bgm":
        parts = []
        segs = stage.params.get("segments")
        if isinstance(segs, list) and segs:
            for seg in segs:
                for key in ("path", "tail_path"):
                    sp = seg.get(key)
                    if sp and Path(str(sp)).is_file():
                        st = Path(str(sp)).stat()
                        parts.append(f"{key}={Path(str(sp)).name}:{st.st_size}:{st.st_mtime_ns}")
            parts.append(f"words={ctx.words_sig}")
            return "|".join(parts)
        p = stage.params.get("path")
        if p and Path(str(p)).is_file():
            st = Path(str(p)).stat()
            parts.append(f"bgm={st.st_size}:{st.st_mtime_ns}")
        if stage.params.get("start_s") is not None:
            parts.append(f"words={ctx.words_sig}")
        return "|".join(parts)
    return ""


def _spec_extra_sigs(spec: AudioPipelineSpec, ctx: AudioContext) -> dict[str, str]:
    """Collect extra input signatures (overlays/card SFX/BGM assets) for all enabled stages."""
    return {
        st.name: _stage_extra_sig(st, ctx)
        for st in spec.stages
        if st.enabled
    }


def resolve_bgm_segments(
    media_dir: Path | str,
    *,
    table: dict[str, Any] | None = None,
    bgm_plan: Path | str | None = None,
    bgm_auto: str | None = None,
    bgm_dir: Path | str | None = None,
    no_bgm: bool = False,
) -> list[dict[str, Any]] | None:
    """Resolve optional multi-segment BGM plan from --bgm-plan or --bgm-auto recipe."""
    if no_bgm:
        return None
    if bgm_plan is not None and bgm_auto is not None:
        raise ValueError("Cannot specify both --bgm-plan and --bgm-auto; choose one")
    if bgm_plan is None and bgm_auto is None:
        return None
    from audio import bgm_library

    if bgm_plan is not None:
        return bgm_library.resolve_bgm_plan(bgm_plan, bgm_dir=bgm_dir)
    md = Path(media_dir).expanduser().resolve()
    tbl = table if table is not None else edl.load_media(md)
    return bgm_library.build_chapter_bgm_plan(tbl, recipe=str(bgm_auto), bgm_dir=bgm_dir)


def _read_manifest(media_dir: Path) -> dict[str, Any] | None:
    p = pipeline_log_path(media_dir)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def recorded_profile(media_dir: Path | str) -> str | None:
    """Return the profile recorded in logs/audio-pipeline.json, if any."""
    manifest = _read_manifest(Path(media_dir).expanduser().resolve())
    if not manifest:
        return None
    prof = manifest.get("profile")
    return str(prof) if prof else None


def recorded_spec(media_dir: Path | str) -> AudioPipelineSpec | None:
    """Return the full AudioPipelineSpec recorded in logs/audio-pipeline.json (e.g. preserving BGM/SFX flags)."""
    manifest = _read_manifest(Path(media_dir).expanduser().resolve())
    if not manifest or not isinstance(manifest.get("spec"), dict):
        return None
    try:
        return AudioPipelineSpec.from_dict(manifest["spec"])
    except (ValueError, KeyError, TypeError):
        return None


@contextmanager
def _pipeline_lock(cache_dir: Path) -> Iterator[None]:
    """Serialize concurrent prep/finalize runs on the same media_dir via flock."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / ".lock"
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _write_manifest(media_dir: Path, payload: dict[str, Any]) -> Path:
    p = pipeline_log_path(media_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.part.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)
    return p


def final_audio_reusable(
    media_dir: Path | str,
    spec: AudioPipelineSpec,
    *,
    table: dict[str, Any] | None = None,
    words_path: Path | str | None = None,
) -> bool:
    """Return True iff audio-renders/program-audio.m4a matches current program + words + spec."""
    md = Path(media_dir).expanduser().resolve()
    m4a = final_audio_path(md)
    if not m4a.is_file() or m4a.stat().st_size == 0:
        return False
    manifest = _read_manifest(md)
    if not manifest or manifest.get("mode") != "finalize":
        return False
    ctx = AudioContext.from_media_dir(
        md, sample_rate=spec.sample_rate, abitrate=spec.abitrate, words_path=words_path, table=table
    )
    return (
        manifest.get("program_sig") == ctx.program_sig
        and manifest.get("words_sig") == ctx.words_sig
        and manifest.get("spec_hash") == spec.config_hash()
        and manifest.get("stage_extra_sigs") == _spec_extra_sigs(spec, ctx)
    )


def _run_stages(
    ctx: AudioContext,
    spec: AudioPipelineSpec,
    stage_names: tuple[str, ...],
    *,
    force: bool = False,
) -> tuple[Path, str, list[StageResult]]:
    ctx.cache_dir.mkdir(parents=True, exist_ok=True)
    results: list[StageResult] = []

    raw_wav = ctx.cache_dir / f"00-raw-{ctx.program_sig}.wav"
    if raw_wav.is_file() and raw_wav.stat().st_size > 0 and not force:
        results.append(StageResult("extract_raw", raw_wav, cached=True, elapsed_s=0.0))
    else:
        results.append(extract_raw_program_wav(ctx, raw_wav))

    cur_wav = raw_wav
    cur_sig = ctx.program_sig

    for idx, st in enumerate(spec.stages, start=1):
        if st.name not in stage_names:
            continue
        if not st.enabled:
            results.append(StageResult(st.name, cur_wav, cached=True, elapsed_s=0.0, metrics={"enabled": False}))
            continue
        extra = _stage_extra_sig(st, ctx)
        cur_sig = _chain_hash(cur_sig, st, extra=extra)
        ext = ".m4a" if st.name == "loudnorm" else ".wav"
        target = ctx.cache_dir / f"{idx:02d}-{st.name}-{cur_sig}{ext}"
        if target.is_file() and target.stat().st_size > 0 and not force:
            results.append(StageResult(st.name, target, cached=True, elapsed_s=0.0))
            cur_wav = target
            continue
        runner = STAGE_RUNNERS[st.name]
        res = runner(cur_wav, target, ctx, st.params)
        results.append(res)
        cur_wav = res.output_path

    return cur_wav, cur_sig, results


def _format_manifest(
    mode: str,
    ctx: AudioContext,
    spec: AudioPipelineSpec,
    output_path: Path,
    results: list[StageResult],
) -> dict[str, Any]:
    return {
        "version": 1,
        "mode": mode,
        "updated_at": datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S"),
        "profile": spec.profile,
        "spec_hash": spec.config_hash(),
        "program_sig": ctx.program_sig,
        "words_sig": ctx.words_sig,
        "stage_extra_sigs": _spec_extra_sigs(spec, ctx),
        "words_path": str(ctx.words_path) if ctx.words_path else None,
        "output": str(output_path),
        "spec": spec.to_dict(),
        "stages": [
            {
                "name": r.name,
                "cached": r.cached,
                "elapsed_s": r.elapsed_s,
                "output": str(r.output_path),
                "metrics": r.metrics,
                "warnings": list(r.warnings),
            }
            for r in results
        ],
    }


def run_prep(
    media_dir: Path | str,
    spec: AudioPipelineSpec | None = None,
    *,
    force: bool = False,
    dry_run: bool = False,
    log_wall: bool = True,
) -> PipelineRun:
    """Run heavy pre-subtitle-confirmation stages (extract_raw -> denoise -> dynamics)."""
    md = Path(media_dir).expanduser().resolve()
    sp = spec or load_audio_spec()
    ctx = AudioContext.from_media_dir(md, sample_rate=sp.sample_rate, abitrate=sp.abitrate)
    problems = edl.validate(ctx.table, require_frozen=False, check_subs_stale=False)
    if problems:
        raise ValueError("program timeline: " + "; ".join(problems))

    if dry_run:
        return PipelineRun(
            mode="prep",
            output_path=ctx.cache_dir / f"prep-{ctx.program_sig}.wav",
            spec=sp,
            program_sig=ctx.program_sig,
            words_sig=ctx.words_sig,
            stages=(),
            manifest_path=pipeline_log_path(md),
        )

    with log_timeline.span(md, "audio-prep", enabled=log_wall) as wall:
        with _pipeline_lock(ctx.cache_dir):
            out_path, _sig, results = _run_stages(ctx, sp, PREP_STAGE_NAMES, force=force)
            manifest_path = _write_manifest(md, _format_manifest("prep", ctx, sp, out_path, results))
        wall.note = f"profile={sp.profile}"
    return PipelineRun(
        mode="prep",
        output_path=out_path,
        spec=sp,
        program_sig=ctx.program_sig,
        words_sig=ctx.words_sig,
        stages=tuple(results),
        manifest_path=manifest_path,
    )


def run_finalize(
    media_dir: Path | str,
    spec: AudioPipelineSpec | None = None,
    *,
    words_path: Path | str | None = None,
    force: bool = False,
    dry_run: bool = False,
    mark_todo: bool = True,
    log_wall: bool = True,
    require_frozen: bool = True,
) -> PipelineRun:
    """Run full audio pipeline (reusing cached denoise/dynamics) -> audio-renders/program-audio.m4a."""
    md = Path(media_dir).expanduser().resolve()
    sp = spec or load_audio_spec()
    ctx = AudioContext.from_media_dir(md, sample_rate=sp.sample_rate, abitrate=sp.abitrate, words_path=words_path)
    problems = edl.validate(ctx.table, require_frozen=require_frozen, check_subs_stale=require_frozen)
    if problems:
        raise ValueError("program timeline: " + "; ".join(problems))

    out_m4a = final_audio_path(md)
    if dry_run:
        return PipelineRun(
            mode="finalize",
            output_path=out_m4a,
            spec=sp,
            program_sig=ctx.program_sig,
            words_sig=ctx.words_sig,
            stages=(),
            manifest_path=pipeline_log_path(md),
        )

    if not force and final_audio_reusable(md, sp, table=ctx.table, words_path=ctx.words_path):
        manifest = _read_manifest(md) or {}
        if mark_todo and todo_list.todo_path(md).is_file():
            todo_list.mark(md, "loudness-measure", "done")
        return PipelineRun(
            mode="finalize",
            output_path=out_m4a,
            spec=sp,
            program_sig=ctx.program_sig,
            words_sig=ctx.words_sig,
            stages=(StageResult("finalize_cache", out_m4a, cached=True, elapsed_s=0.0, metrics=manifest),),
            manifest_path=pipeline_log_path(md),
        )

    all_names = PREP_STAGE_NAMES + FINALIZE_STAGE_NAMES
    with log_timeline.span(md, "loudness-measure", enabled=log_wall) as wall:
        with _pipeline_lock(ctx.cache_dir):
            produced, _sig, results = _run_stages(ctx, sp, all_names, force=force)
            if produced != out_m4a:
                out_m4a.parent.mkdir(parents=True, exist_ok=True)
                tmp = out_m4a.with_name(f"{out_m4a.name}.part.{os.getpid()}")
                tmp.write_bytes(produced.read_bytes())
                tmp.replace(out_m4a)
            manifest_path = _write_manifest(md, _format_manifest("finalize", ctx, sp, out_m4a, results))
        if mark_todo and todo_list.todo_path(md).is_file():
            todo_list.mark(md, "loudness-measure", "done")
        wall.note = f"profile={sp.profile}"

    return PipelineRun(
        mode="finalize",
        output_path=out_m4a,
        spec=sp,
        program_sig=ctx.program_sig,
        words_sig=ctx.words_sig,
        stages=tuple(results),
        manifest_path=manifest_path,
    )


def run_ab(
    media_dir: Path | str,
    *,
    start_s: float,
    dur_s: float,
    profiles: list[str],
    out_dir: Path | str,
    words_path: Path | str | None = None,
    bgm_path: Path | str | None = None,
) -> list[Path]:
    """Generate loudness-matched A/B comparison MP3s on a [start_s, start_s + dur_s] slice."""
    md = Path(media_dir).expanduser().resolve()
    dst_dir = Path(out_dir).expanduser().resolve()
    dst_dir.mkdir(parents=True, exist_ok=True)

    # Extract full raw wav once (reuses cache), then slice [start_s, dur_s]
    base_spec = load_audio_spec(profiles[0])
    ctx_full = AudioContext.from_media_dir(
        md, sample_rate=base_spec.sample_rate, abitrate=base_spec.abitrate, words_path=words_path
    )
    raw_full = ctx_full.cache_dir / f"00-raw-{ctx_full.program_sig}.wav"
    if not raw_full.is_file():
        extract_raw_program_wav(ctx_full, raw_full)

    # Shift word spans into [0, dur_s]
    from audio.context import load_word_spans

    shifted_words = [
        [round(max(0.0, s - start_s), 3), round(min(dur_s, e - start_s), 3)]
        for s, e in load_word_spans(ctx_full.words_path)
        if e > start_s and s < start_s + dur_s
    ]

    outputs: list[Path] = []
    with tempfile.TemporaryDirectory(prefix="audio-ab-") as tmp:
        tmp_dir = Path(tmp)
        slice_wav = tmp_dir / "slice.wav"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-v",
                "error",
                "-ss",
                f"{start_s:.3f}",
                "-t",
                f"{dur_s:.3f}",
                "-i",
                str(raw_full),
                "-ac",
                "2",
                "-ar",
                str(base_spec.sample_rate),
                str(slice_wav),
            ],
            check=True,
        )
        words_slice = tmp_dir / "words_slice.json"
        if shifted_words:
            words_slice.write_text(json.dumps(shifted_words), encoding="utf-8")

        for idx, prof in enumerate(profiles):
            sp = load_audio_spec(prof, bgm_path=bgm_path)
            sub_dir = tmp_dir / f"p{idx}"
            sub_dir.mkdir()
            ctx_s = AudioContext(
                media_dir=md,
                table={"program": [], "transitions": []},
                fps=ctx_full.fps,
                sample_rate=sp.sample_rate,
                abitrate=sp.abitrate,
                cache_dir=sub_dir,
                program_sig=f"ab-{idx}",
                words_path=words_slice if shifted_words else None,
                words_sig="ab",
            )
            cur = slice_wav
            for s_idx, st in enumerate(sp.stages, start=1):
                if not st.enabled or st.name == "sfx":
                    continue
                ext = ".m4a" if st.name == "loudnorm" else ".wav"
                nxt = sub_dir / f"{s_idx:02d}-{st.name}{ext}"
                cur = STAGE_RUNNERS[st.name](cur, nxt, ctx_s, st.params).output_path
            mp3_out = dst_dir / f"{idx:02d}_{prof}.mp3"
            subprocess.run(
                ["ffmpeg", "-y", "-hide_banner", "-v", "error", "-i", str(cur), "-b:a", "192k", str(mp3_out)],
                check=True,
            )
            outputs.append(mp3_out)
    return outputs


def _print_run(run: PipelineRun) -> None:
    print(f"audio {run.mode} profile={run.spec.profile} output={run.output_path}")
    for st in run.stages:
        tag = "cached" if st.cached else f"{st.elapsed_s:.1f}s"
        extra = ""
        if st.name == "de_event" and "windows" in st.metrics:
            extra = (
                f" windows={st.metrics['windows']}"
                f" affected={st.metrics.get('affected_s', 0)}s"
                f" ({st.metrics.get('affected_ratio', 0)*100:.1f}%)"
            )
        elif st.name == "sfx" and ("whoosh_count" in st.metrics or "card_sfx_count" in st.metrics):
            extra = f" whoosh={st.metrics.get('whoosh_count', 0)} cards={st.metrics.get('card_sfx_count', 0)}"
        elif st.name == "bgm" and st.metrics.get("mode") == "multi-segment":
            extra = f" segments={st.metrics.get('segment_count', 0)}"
        elif st.name == "loudnorm" and "output_i" in st.metrics:
            extra = f" I={st.metrics['output_i']} TP={st.metrics.get('output_tp')} LRA={st.metrics.get('output_lra')}"
        print(f"  - {st.name:12s} [{tag}]{extra}")
        for w in st.warnings:
            print(f"    WARNING: {w}")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--media-dir", required=True)
        sp.add_argument("--profile", default=None, help="Audio profile from tools/export-spec.json")
        sp.add_argument("--no-denoise", action="store_true")
        sp.add_argument("--no-de-sniffle", action="store_true")
        sp.add_argument("--no-card-sfx", action="store_true", help="Disable subtle UI pop on graphic card entries")
        sp.add_argument("--atten-lim-db", type=float, default=None)
        sp.add_argument("--no-bgm", action="store_true", help="Force disable all BGM (overrides --bgm/--bgm-plan/--bgm-auto)")
        sp.add_argument("--bgm", default=None, help="Optional single AI BGM file path")
        sp.add_argument("--bgm-lufs", type=float, default=None)
        sp.add_argument("--bgm-start", type=float, default=None, help="Place BGM once at program timestamp (sec), no loop/fade")
        sp.add_argument("--bgm-duck-db", type=float, default=None, help="Voice ducking dB during segment BGM (default -8)")
        sp.add_argument("--bgm-plan", default=None, help="Multi-segment BGM JSON plan path")
        sp.add_argument(
            "--bgm-auto",
            choices=("story", "steady", "interval"),
            default=None,
            help="Auto-build chapter BGM plan from logs/program.json using .bgm/manifest.json",
        )
        sp.add_argument("--bgm-dir", default=None, help="Override BGM library dir (default ~/Movies/running-content/.bgm)")
        sp.add_argument("--force", action="store_true")
        sp.add_argument("--dry-run", action="store_true")

    sp_prep = sub.add_parser("prep", help="Run heavy denoise+dynamics cache (parallel with HUD during waiting-review)")
    add_common(sp_prep)

    sp_fin = sub.add_parser("finalize", help="Run de_event+sfx+bgm+loudnorm -> audio-renders/program-audio.m4a")
    add_common(sp_fin)
    sp_fin.add_argument("--words", default=None, help="Explicit words.json path")
    sp_fin.add_argument("--no-mark-todo", action="store_true")
    sp_fin.add_argument("--allow-unfrozen", action="store_true")

    sp_ab = sub.add_parser("ab", help="Generate loudness-matched A/B comparison MP3s on a window")
    sp_ab.add_argument("--media-dir", required=True)
    sp_ab.add_argument("--start", type=float, required=True)
    sp_ab.add_argument("--dur", type=float, default=45.0)
    sp_ab.add_argument("--profiles", default="raw-bypass,outdoor-run")
    sp_ab.add_argument("--out-dir", required=True)
    sp_ab.add_argument("--words", default=None)
    sp_ab.add_argument("--bgm", default=None)

    sp_st = sub.add_parser("status", help="Show audio pipeline cache status and profiles")
    sp_st.add_argument("--media-dir", required=True)
    sp_st.add_argument("--profile", default=None)
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.cmd == "status":
        spec = load_audio_spec(args.profile)
        md = Path(args.media_dir).expanduser().resolve()
        reusable = final_audio_reusable(md, spec)
        print(f"profile={spec.profile} reusable={reusable} final={final_audio_path(md)}")
        print("profiles:")
        for name, desc in list_profiles():
            print(f"  - {name}: {desc}")
        manifest = _read_manifest(md)
        if manifest:
            print(f"last_run: mode={manifest.get('mode')} at={manifest.get('updated_at')} sig={manifest.get('program_sig')}")
        return 0

    if args.cmd == "ab":
        profs = [x.strip() for x in args.profiles.split(",") if x.strip()]
        outs = run_ab(
            args.media_dir,
            start_s=args.start,
            dur_s=args.dur,
            profiles=profs,
            out_dir=args.out_dir,
            words_path=args.words,
            bgm_path=args.bgm,
        )
        for p in outs:
            print(p)
        return 0

    bgm_segments = resolve_bgm_segments(
        args.media_dir,
        bgm_plan=args.bgm_plan,
        bgm_auto=args.bgm_auto,
        bgm_dir=args.bgm_dir,
        no_bgm=args.no_bgm,
    )
    spec = load_audio_spec(
        args.profile,
        no_denoise=args.no_denoise,
        no_de_sniffle=args.no_de_sniffle,
        no_card_sfx=args.no_card_sfx,
        no_bgm=args.no_bgm,
        atten_lim_db=args.atten_lim_db,
        bgm_path=args.bgm,
        bgm_lufs=args.bgm_lufs,
        bgm_start_s=args.bgm_start,
        bgm_duck_db=args.bgm_duck_db,
        bgm_segments=bgm_segments,
    )
    if args.cmd == "prep":
        run = run_prep(args.media_dir, spec, force=args.force, dry_run=args.dry_run)
        _print_run(run)
        return 0
    if args.cmd == "finalize":
        run = run_finalize(
            args.media_dir,
            spec,
            words_path=args.words,
            force=args.force,
            dry_run=args.dry_run,
            mark_todo=not args.no_mark_todo,
            require_frozen=not args.allow_unfrozen,
        )
        _print_run(run)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
