#!/usr/bin/env python3
"""Unified cloud publishing orchestrator built on atomic publish scripts.

Underlying atomic scripts:
  1. stage_gcs.py       Upload shared episode assets to GCS once (idempotent)
  2. youtube_cloud.py   Trigger YouTube Cloud Run Job / fetch result
  3. bilibili_cloud.py  Trigger Bilibili SSH or Cloud Run upload / fetch result

Default `upload` flow (single command, fully automated end-to-end):
  preflight (both platforms) -> stage_gcs -> concurrent(youtube, bilibili) -> poll results & record

Flexible controls:
  --steps stage,youtube,bilibili,result   Run only selected steps
  --platforms youtube,bilibili            Select target platform(s) (order preserved when --no-parallel)
  --skip-stage                            Skip GCS staging (verifies remote video already matches)
  --parallel / --no-parallel              Trigger YouTube & Bilibili concurrently (default: True)
  --wait / --no-wait                      Poll results & record todo/timeline automatically (default: True)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bilibili_cloud as bc  # noqa: E402
import bilibili_upload as bu  # noqa: E402
import log_timeline  # noqa: E402
import stage_gcs  # noqa: E402
import todo_list  # noqa: E402
import youtube_cloud as yt  # noqa: E402
from _google_common import DEFAULT_CONFIG_PATH as YT_CONFIG_PATH, DEFAULT_LOCAL_TOKEN, find_gcloud  # noqa: E402

ALL_PLATFORMS = ("youtube", "bilibili")
ALL_STEPS = ("stage", "youtube", "bilibili", "result")
_PRINT_LOCK = threading.Lock()


def _log(msg: str, *, err: bool = False) -> None:
    stream = sys.stderr if err else sys.stdout
    with _PRINT_LOCK:
        print(msg, file=stream, flush=True)


def parse_csv_choices(raw: str, valid: tuple[str, ...], *, flag_name: str) -> list[str]:
    items: list[str] = []
    for part in raw.split(","):
        token = part.strip().lower()
        if not token:
            continue
        if token not in valid:
            raise SystemExit(f"Invalid value {token!r} for {flag_name}; choose from {', '.join(valid)}")
        if token not in items:
            items.append(token)
    if not items:
        raise SystemExit(f"{flag_name} must not be empty; choose from {', '.join(valid)}")
    return items


def resolve_execution_plan(args: argparse.Namespace, *, yt_source: str | None = None) -> dict[str, Any]:
    """Compute ordered execution plan from --steps / --platforms / --skip-stage / --wait."""
    explicit_steps = getattr(args, "steps", "") or ""
    explicit_platforms = getattr(args, "platforms", "") or ""
    resolved_yt_source = yt_source or getattr(args, "yt_source", None) or "gcs"

    if explicit_steps:
        raw_steps = [s.strip().lower() for s in explicit_steps.split(",") if s.strip()]
        if raw_steps == ["all"]:
            steps = list(ALL_STEPS)
        else:
            steps = parse_csv_choices(explicit_steps, ALL_STEPS, flag_name="--steps")
        if getattr(args, "skip_stage", False) and "stage" in steps:
            steps = [s for s in steps if s != "stage"]
        if getattr(args, "wait", None) is False and "result" in steps:
            steps = [s for s in steps if s != "result"]
        step_platforms = [s for s in steps if s in ALL_PLATFORMS]
        if explicit_platforms:
            wanted = parse_csv_choices(explicit_platforms, ALL_PLATFORMS, flag_name="--platforms")
            if step_platforms:
                step_platforms = [p for p in step_platforms if p in wanted]
                steps = [s for s in steps if s not in ALL_PLATFORMS or s in step_platforms]
            else:
                # e.g. --steps result --platforms bilibili
                step_platforms = wanted
        result_platforms = step_platforms if step_platforms else list(ALL_PLATFORMS)
        return {
            "do_stage": "stage" in steps,
            "trigger_platforms": [s for s in steps if s in ALL_PLATFORMS],
            "do_result": "result" in steps,
            "result_platforms": result_platforms,
        }

    platforms = (
        parse_csv_choices(explicit_platforms, ALL_PLATFORMS, flag_name="--platforms")
        if explicit_platforms
        else list(ALL_PLATFORMS)
    )
    needs_gcs = ("bilibili" in platforms) or ("youtube" in platforms and resolved_yt_source == "gcs")
    do_stage = needs_gcs and not getattr(args, "skip_stage", False)
    do_result = True if getattr(args, "wait", True) else False
    return {
        "do_stage": do_stage,
        "trigger_platforms": platforms,
        "do_result": do_result,
        "result_platforms": platforms,
    }


def _resolve_yt_settings(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = Path(args.yt_config).expanduser()
    cfg = yt.load_cloud_config(cfg_path)
    source = getattr(args, "yt_source", None) or cfg.get("default_source") or "gcs"
    project = args.project or cfg.get("project") or ""
    region = args.region or cfg.get("region") or "us-west1"
    bucket = args.bucket or cfg.get("bucket") or (f"running-yt-stage-{project}" if project else "")
    job = cfg.get("job") or "running-yt-upload"
    drive_root = cfg.get("drive_root") or "跑步成片"
    return {
        "config_path": str(cfg_path),
        "source": source,
        "project": project,
        "region": region,
        "bucket": bucket,
        "job": job,
        "drive_root": drive_root,
        "token_file": str(Path(args.token_file).expanduser()),
    }


def _resolve_bili_settings(args: argparse.Namespace) -> dict[str, Any]:
    cfg_path = Path(args.bili_config).expanduser()
    cfg = stage_gcs.load_json_config(cfg_path)
    if not cfg:
        cfg = bc.load_config()
    bili_ns = argparse.Namespace(
        runner=getattr(args, "bili_runner", None),
        line=getattr(args, "bili_line", None),
        limit=getattr(args, "bili_limit", None),
    )
    runner = bc.resolve_runner(bili_ns, cfg)
    project = args.project or cfg.get("project") or ""
    region = args.region or cfg.get("region") or bc.DEFAULT_REGION
    job = cfg.get("job") or bc.DEFAULT_JOB
    ssh_host = getattr(args, "bili_ssh_host", None) or cfg.get("ssh_host") or bc.DEFAULT_SSH_HOST
    remote_dir = getattr(args, "bili_remote_dir", None) or cfg.get("remote_dir") or bc.DEFAULT_REMOTE_DIR
    bucket = args.bucket or cfg.get("bucket") or (f"running-yt-stage-{project}" if project else "")
    line = bc.resolve_line(bili_ns, cfg, runner)
    limit = bc.resolve_limit(bili_ns, cfg)
    return {
        "runner": runner,
        "project": project,
        "region": region,
        "job": job,
        "ssh_host": ssh_host,
        "remote_dir": remote_dir,
        "bucket": bucket,
        "line": line,
        "limit": limit,
    }


def _resolve_shared_bucket(
    args: argparse.Namespace,
    yt_cfg: dict[str, Any],
    bili_cfg: dict[str, Any],
    *,
    need_yt_gcs: bool,
    need_bili_gcs: bool,
) -> str:
    if not need_yt_gcs and not need_bili_gcs:
        return args.bucket or ""
    candidates: list[tuple[str, str]] = []
    if need_yt_gcs and yt_cfg["bucket"]:
        candidates.append(("youtube", yt_cfg["bucket"]))
    if need_bili_gcs and bili_cfg["bucket"]:
        candidates.append(("bilibili", bili_cfg["bucket"]))
    unique = {b for _who, b in candidates}
    if len(unique) > 1:
        detail = ", ".join(f"{who}={b}" for who, b in candidates)
        raise SystemExit(f"Conflicting GCS buckets across platforms ({detail}); pass --bucket explicitly.")
    if unique:
        return next(iter(unique))
    return stage_gcs.resolve_bucket(
        bucket=args.bucket,
        project=args.project,
        yt_config=Path(args.yt_config).expanduser(),
        bili_config=Path(args.bili_config).expanduser(),
    )


def preflight_validate(
    media_dir: Path,
    episode_dir: Path | None,
    plan: dict[str, Any],
    args: argparse.Namespace,
    yt_cfg: dict[str, Any],
    bili_cfg: dict[str, Any],
    bucket: str,
) -> dict[str, Any]:
    """Fail-fast validation of all selected steps/platforms before uploading 1 byte."""
    if not args.dry_run and (plan["do_stage"] or plan["trigger_platforms"]):
        status = todo_list.load(media_dir)
        if status.get("pack-upload") != "done":
            raise SystemExit(
                f"logs/todo.md requires pack-upload: done before publishing "
                f"(current: {status.get('pack-upload', 'missing')}). Run pack_upload.py first."
            )

    assets: dict[str, Any] | None = None
    if plan["do_stage"] or plan["trigger_platforms"]:
        assets = stage_gcs.resolve_shared_assets(media_dir)

    need_gcs = plan["do_stage"] or (
        ("bilibili" in plan["trigger_platforms"])
        or ("youtube" in plan["trigger_platforms"] and yt_cfg["source"] == "gcs")
    )
    if need_gcs and not bucket:
        raise SystemExit("Missing GCS bucket. Pass --bucket or configure .yt-cloud / .bili-cloud config.json.")

    both_gcs = (
        "youtube" in plan["trigger_platforms"]
        and yt_cfg["source"] == "gcs"
        and "bilibili" in plan["trigger_platforms"]
    )
    if both_gcs and not args.keep_staging:
        raise SystemExit(
            "Cannot use --no-keep-staging when publishing to both YouTube and Bilibili via GCS "
            "(risk of deleting shared video.mp4 mid-upload). Leave --keep-staging enabled "
            "(GCS 1-day lifecycle cleans staging/) or run publish_cloud.py cleanup afterwards."
        )

    if "youtube" in plan["trigger_platforms"]:
        assert episode_dir is not None
        yt.refuse_duplicate_upload(media_dir, args.force)
        if not yt_cfg["project"]:
            raise SystemExit("Missing GCP project for YouTube. Configure .yt-cloud/config.json or pass --project.")
        yt.build_metadata(media_dir, episode_dir, privacy=args.yt_privacy)

    if "bilibili" in plan["trigger_platforms"]:
        assert episode_dir is not None
        bc.refuse_duplicate_upload(media_dir, args.force)
        if bili_cfg["runner"] not in bc.RUNNERS:
            raise SystemExit(f"Unknown Bilibili runner {bili_cfg['runner']}; choose from {', '.join(bc.RUNNERS)}")
        if bili_cfg["runner"] == "cloud-run" and not bili_cfg["project"]:
            raise SystemExit("Missing GCP project for Bilibili cloud-run runner.")
        if bili_cfg["runner"] == "ssh" and not bili_cfg["ssh_host"]:
            raise SystemExit("Missing SSH host for Bilibili ssh runner.")
        if bili_cfg["line"] not in bu.LINES:
            raise SystemExit(f"Unknown Bilibili line {bili_cfg['line']}; choose from {', '.join(bu.LINES)}")
        if bili_cfg["limit"] < 1:
            raise SystemExit(f"--bili-limit must be >= 1, got {bili_cfg['limit']}")
        bc.prepare_metadata(media_dir, episode_dir, tid=args.bili_tid, copyright=args.bili_copyright)

    return {"assets": assets}


def _trigger_youtube(
    media_dir: Path,
    episode_dir: Path,
    args: argparse.Namespace,
    yt_cfg: dict[str, Any],
    bucket: str,
) -> tuple[bool, str]:
    ns = argparse.Namespace(
        media_dir=str(media_dir),
        episode_dir=str(episode_dir),
        config=yt_cfg["config_path"],
        project=yt_cfg["project"],
        region=yt_cfg["region"],
        bucket=bucket,
        job=yt_cfg["job"],
        drive_root=yt_cfg["drive_root"],
        token_file=yt_cfg["token_file"],
        source=yt_cfg["source"],
        privacy=args.yt_privacy,
        wait=False,
        stage=False,
        keep_staging=args.keep_staging if yt_cfg["source"] == "gcs" else False,
        force=args.force,
        no_verify_drive=args.no_verify_drive,
        drive_wait_s=args.drive_wait_s,
        dry_run=args.dry_run,
    )
    try:
        rc = yt.cmd_upload(ns)
    except SystemExit as exc:
        return False, str(exc) or "youtube upload aborted"
    except Exception as exc:
        return False, str(exc)
    if rc != 0:
        return False, f"youtube upload exited with rc={rc}"
    return True, "triggered"


def _trigger_bilibili(
    media_dir: Path,
    episode_dir: Path,
    args: argparse.Namespace,
    bili_cfg: dict[str, Any],
    bucket: str,
) -> tuple[bool, str]:
    ns = argparse.Namespace(
        media_dir=str(media_dir),
        episode_dir=str(episode_dir),
        project=bili_cfg["project"],
        region=bili_cfg["region"],
        job=bili_cfg["job"],
        bucket=bucket,
        runner=bili_cfg["runner"],
        ssh_host=bili_cfg["ssh_host"],
        remote_dir=bili_cfg["remote_dir"],
        line=bili_cfg["line"],
        limit=bili_cfg["limit"],
        tid=args.bili_tid,
        copyright=args.bili_copyright,
        stage=False,
        keep_staging=args.keep_staging,
        wait=False,
        force=args.force,
        dry_run=args.dry_run,
    )
    try:
        rc = bc.cmd_upload(ns)
    except SystemExit as exc:
        return False, str(exc) or "bilibili upload aborted"
    except Exception as exc:
        return False, str(exc)
    if rc != 0:
        return False, f"bilibili upload exited with rc={rc}"
    return True, "triggered"


def trigger_platforms(
    platforms: list[str],
    *,
    parallel: bool,
    media_dir: Path,
    episode_dir: Path,
    args: argparse.Namespace,
    yt_cfg: dict[str, Any],
    bili_cfg: dict[str, Any],
    bucket: str,
) -> dict[str, tuple[bool, str]]:
    """Trigger selected platform uploaders concurrently or sequentially."""
    if not platforms:
        return {}

    def run_one(name: str) -> tuple[bool, str]:
        _log(f"\n[publish] >>> Triggering {name}...")
        if name == "youtube":
            return _trigger_youtube(media_dir, episode_dir, args, yt_cfg, bucket)
        return _trigger_bilibili(media_dir, episode_dir, args, bili_cfg, bucket)

    outcomes: dict[str, tuple[bool, str]] = {}
    if parallel and len(platforms) > 1:
        _log(f"\n[publish] Triggering {', '.join(platforms)} concurrently...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(platforms)) as pool:
            futs = {pool.submit(run_one, p): p for p in platforms}
            for fut in concurrent.futures.as_completed(futs):
                name = futs[fut]
                try:
                    outcomes[name] = fut.result()
                except Exception as exc:
                    outcomes[name] = (False, str(exc))
    else:
        for name in platforms:
            outcomes[name] = run_one(name)
    return outcomes


def _saved_result_url(media_dir: Path, platform: str) -> str:
    fname = "youtube-upload-result.json" if platform == "youtube" else "bilibili-upload-result.json"
    path = media_dir / "logs" / fname
    if not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return ""
    return str(data.get("url") or "") if isinstance(data, dict) else ""


def notify_safe_to_close_lid(slug: str, platforms: list[str], *, enabled: bool = True) -> bool:
    """Print an unmistakable banner and fire a macOS notification once cloud jobs are triggered."""
    joined = ", ".join(platforms)
    _log(
        f"\n[publish] ✅ GCS 暂存与云端任务已全部触发（{joined}），现在可以放心合盖！"
    )
    if not enabled or sys.platform != "darwin":
        return False
    title = "跑步成片云端发布"
    body = f"{slug} 已触发 {joined}，现在可以放心合盖"
    script = (
        f"display notification {json.dumps(body, ensure_ascii=False)} "
        f"with title {json.dumps(title, ensure_ascii=False)} sound name \"Glass\""
    )
    try:
        subprocess.run(["osascript", "-e", script], check=False, timeout=5, capture_output=True)
        return True
    except Exception:
        return False


def collect_results(
    media_dir: Path,
    platforms: list[str],
    *,
    gcloud: str,
    bucket: str,
    yt_cfg: dict[str, Any],
    bili_cfg: dict[str, Any] | None = None,
    wait: bool,
    poll_interval: int,
    wait_timeout: int,
    ssh_check_interval: int = 60,
    check_stale_yt: bool = True,
    close_inflight: bool = False,
) -> dict[str, tuple[str, str]]:
    """Fetch (and optionally poll for) upload results and record timeline/todo.

    Returns mapping platform -> (status, detail_or_url) where status is
    'ok' | 'pending' | 'error' | 'timeout'.
    """
    results: dict[str, tuple[str, str]] = {}
    pending: list[str] = []

    todo = todo_list.load(media_dir)
    for p in platforms:
        if todo.get(p) == "done" and not (
            (p == "youtube" and yt.youtube_inflight(media_dir))
            or (p == "bilibili" and bc.bilibili_inflight(media_dir))
        ):
            url = _saved_result_url(media_dir, p)
            results[p] = ("ok", url or "(already done)")
        else:
            pending.append(p)

    start_mono = time.monotonic()
    deadline = start_mono + max(0, wait_timeout)
    yt_run_rec = yt.read_run_record(media_dir) if "youtube" in pending else {}
    yt_exec_name = str(yt_run_rec.get("execution_name") or "")
    bili_run_id = bc.read_run_id(media_dir) or "" if "bilibili" in pending else ""
    last_ssh_check = start_mono - max(0, ssh_check_interval - 30)

    while pending:
        still_pending: list[str] = []
        for p in pending:
            try:
                if p == "youtube":
                    state, payload, detail = yt.fetch_result_once(
                        media_dir,
                        gcloud=gcloud,
                        bucket=bucket,
                        drive_root=yt_cfg["drive_root"],
                        token_file=Path(yt_cfg["token_file"]),
                        source=yt_cfg.get("source"),
                        check_stale=check_stale_yt,
                    )
                    if state == "ok" and payload is not None:
                        yt.record_upload_result(media_dir, payload, close_inflight=close_inflight)
                        url = str(payload.get("url") or "")
                        _log(f"[publish] YouTube DONE: {url}")
                        results["youtube"] = ("ok", url)
                    elif state == "error":
                        if payload is not None:
                            out_log = media_dir / "logs" / "youtube-upload-result.json"
                            out_log.parent.mkdir(parents=True, exist_ok=True)
                            out_log.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        log_timeline.fail(media_dir, "youtube-upload", rc=1, note=detail)
                        _log(f"[publish] YouTube FAILED: {detail}", err=True)
                        results["youtube"] = ("error", detail)
                    elif state == "invalid":
                        _log(f"[publish] YouTube INVALID RESULT: {detail}", err=True)
                        results["youtube"] = ("error", detail)
                    else:
                        if yt_exec_name and yt_cfg["project"]:
                            exec_state, exec_detail = yt.check_execution_status(
                                gcloud,
                                execution_name=yt_exec_name,
                                project=yt_cfg["project"],
                                region=yt_cfg["region"],
                            )
                            if exec_state == "failed":
                                log_timeline.fail(media_dir, "youtube-upload", rc=1, note=exec_detail)
                                _log(f"[publish] YouTube FAILED ({yt_exec_name}): {exec_detail}", err=True)
                                results["youtube"] = ("error", exec_detail)
                                continue
                        still_pending.append("youtube")
                else:
                    state, payload, detail = bc.fetch_result_once(
                        media_dir,
                        gcloud=gcloud,
                        bucket=bucket,
                    )
                    if state == "ok" and payload is not None:
                        bc.record_bilibili_result(
                            media_dir, payload, state="ok", close_inflight=close_inflight
                        )
                        url = str(payload.get("url") or "")
                        _log(f"[publish] Bilibili DONE: {url}")
                        results["bilibili"] = ("ok", url)
                    elif state == "error" and payload is not None:
                        bc.record_bilibili_result(media_dir, payload, state="error")
                        _log(f"[publish] Bilibili FAILED: {detail}", err=True)
                        results["bilibili"] = ("error", detail)
                    elif state == "invalid":
                        _log(f"[publish] Bilibili INVALID RESULT: {detail}", err=True)
                        results["bilibili"] = ("error", detail)
                    else:
                        if (
                            wait
                            and bili_cfg is not None
                            and bili_cfg.get("runner") == "ssh"
                            and bili_cfg.get("ssh_host")
                            and (time.monotonic() - last_ssh_check) >= max(1, ssh_check_interval)
                        ):
                            last_ssh_check = time.monotonic()
                            ssh_state, ssh_detail = bc.check_ssh_worker_status(
                                str(bili_cfg["ssh_host"]),
                                slug=media_dir.name,
                                run_id=bili_run_id,
                            )
                            if ssh_state == "running" and ssh_detail:
                                _log(f"[publish] Bilibili ({bili_cfg['ssh_host']}) progress: {ssh_detail}")
                            elif ssh_state == "dead":
                                # Re-check GCS once to avoid race if worker exited right after writing result.
                                r_state, r_payload, r_detail = bc.fetch_result_once(
                                    media_dir, gcloud=gcloud, bucket=bucket
                                )
                                if r_state == "ok" and r_payload is not None:
                                    bc.record_bilibili_result(
                                        media_dir, r_payload, state="ok", close_inflight=close_inflight
                                    )
                                    url = str(r_payload.get("url") or "")
                                    _log(f"[publish] Bilibili DONE: {url}")
                                    results["bilibili"] = ("ok", url)
                                    continue
                                if r_state == "error" and r_payload is not None:
                                    bc.record_bilibili_result(media_dir, r_payload, state="error")
                                    _log(f"[publish] Bilibili FAILED: {r_detail}", err=True)
                                    results["bilibili"] = ("error", r_detail)
                                    continue
                                err_msg = f"remote ssh worker exited without result ({bili_cfg['ssh_host']}): {ssh_detail or 'no log'}"
                                log_timeline.fail(media_dir, bu.STEP, rc=1, note=err_msg)
                                _log(f"[publish] Bilibili FAILED: {err_msg}", err=True)
                                results["bilibili"] = ("error", err_msg)
                                continue
                        still_pending.append("bilibili")
            except Exception as exc:
                if wait:
                    _log(f"[publish] {p} transient poll error (will retry): {exc}", err=True)
                    still_pending.append(p)
                else:
                    _log(f"[publish] {p} poll error: {exc}", err=True)
                    results[p] = ("error", str(exc))

        pending = still_pending
        if not pending:
            break
        if not wait:
            for p in pending:
                results[p] = ("pending", "result not ready yet")
            break
        now = time.monotonic()
        if now >= deadline:
            for p in pending:
                results[p] = ("timeout", f"timed out after {wait_timeout}s")
            break
        elapsed = int(now - start_mono)
        sleep_s = min(max(1, poll_interval), max(1.0, deadline - now))
        _log(f"[publish] Waiting for {', '.join(pending)}... ({elapsed}s elapsed; next poll in {int(sleep_s)}s)")
        time.sleep(sleep_s)

    return results


def print_summary(slug: str, rows: dict[str, tuple[str, str]]) -> None:
    _log(f"\n=== Publish Summary ({slug}) ===")
    for name, (status, detail) in rows.items():
        _log(f"  {name:<10}: {status:<10} {detail}")


def cmd_upload(args: argparse.Namespace) -> int:
    media_dir = Path(args.media_dir).expanduser().resolve()
    slug = media_dir.name

    yt_cfg = _resolve_yt_settings(args)
    bili_cfg = _resolve_bili_settings(args)
    plan = resolve_execution_plan(args, yt_source=yt_cfg["source"])
    episode_dir = bc.resolve_episode_dir(media_dir, args.episode_dir) if plan["trigger_platforms"] else None
    need_yt_gcs = (
        ("youtube" in plan["trigger_platforms"] or "youtube" in plan["result_platforms"])
        and yt_cfg["source"] == "gcs"
    )
    need_bili_gcs = (
        plan["do_stage"]
        or "bilibili" in plan["trigger_platforms"]
        or "bilibili" in plan["result_platforms"]
    )
    bucket = _resolve_shared_bucket(
        args,
        yt_cfg,
        bili_cfg,
        need_yt_gcs=need_yt_gcs,
        need_bili_gcs=need_bili_gcs,
    )

    pre = preflight_validate(media_dir, episode_dir, plan, args, yt_cfg, bili_cfg, bucket)
    gcloud = "gcloud" if args.dry_run else find_gcloud()

    steps_desc: list[str] = []
    if plan["do_stage"]:
        steps_desc.append("stage")
    if plan["trigger_platforms"]:
        joiner = " || " if (args.parallel and len(plan["trigger_platforms"]) > 1) else " -> "
        steps_desc.append("(" + joiner.join(plan["trigger_platforms"]) + ")")
    if plan["do_result"]:
        steps_desc.append("result")

    _log(f"=== Cloud Publish ({slug}) ===")
    _log(f"Plan   : {' -> '.join(steps_desc) if steps_desc else '(none)'}")
    if bucket:
        _log(f"Bucket : gs://{bucket}/staging/{slug}/")

    summary: dict[str, tuple[str, str]] = {}

    # Step 1: GCS staging (or verify pre-staged if stage was skipped)
    if plan["do_stage"]:
        _log("\n[publish] >>> Step 1: Staging shared assets to GCS...")
        res = stage_gcs.stage_episode(
            media_dir,
            bucket=bucket,
            gcloud=gcloud,
            force=args.force,
            dry_run=args.dry_run,
        )
        tag = "dry-run" if args.dry_run else ("reused" if res["reused_video"] else "uploaded")
        summary["stage"] = ("ok", f"{res['prefix']}/ ({tag})")
    elif plan["trigger_platforms"] and not args.dry_run:
        need_gcs_trigger = ("bilibili" in plan["trigger_platforms"]) or (
            "youtube" in plan["trigger_platforms"] and yt_cfg["source"] == "gcs"
        )
        if need_gcs_trigger and pre["assets"] is not None:
            matched, existing_size, _ = stage_gcs.check_staged_video(
                gcloud,
                bucket,
                slug,
                expected_bytes=pre["assets"]["video_bytes"],
                expected_sha256=pre["assets"]["sha256"],
            )
            if not matched:
                raise SystemExit(
                    f"GCS staging video not ready at gs://{bucket}/staging/{slug}/video.mp4 "
                    f"(remote_size={existing_size}, expected={pre['assets']['video_bytes']}).\n"
                    f"Run: python tools/publish/stage_gcs.py upload --media-dir {media_dir}"
                )
            _log(f"[publish] Verified existing GCS staging: gs://{bucket}/staging/{slug}/video.mp4")

    # Step 2 & 3: Trigger platform uploaders (concurrent by default, or sequential with --no-parallel)
    triggered_ok: list[str] = []
    any_error = False
    if plan["trigger_platforms"]:
        assert episode_dir is not None
        trigger_outcomes = trigger_platforms(
            plan["trigger_platforms"],
            parallel=args.parallel,
            media_dir=media_dir,
            episode_dir=episode_dir,
            args=args,
            yt_cfg=yt_cfg,
            bili_cfg=bili_cfg,
            bucket=bucket,
        )
        for p in plan["trigger_platforms"]:
            ok, detail = trigger_outcomes[p]
            if ok:
                triggered_ok.append(p)
                summary[p] = ("dry-run" if args.dry_run else "triggered", detail)
            else:
                any_error = True
                summary[p] = ("error", detail)

    if args.dry_run:
        print_summary(slug, summary)
        return 1 if any_error else 0

    if triggered_ok and not any_error:
        notify_safe_to_close_lid(slug, triggered_ok, enabled=bool(getattr(args, "notify", True)))

    # Step 4: Automatically poll & record results (unless --no-wait or result omitted from --steps)
    if plan["do_result"]:
        poll_targets = triggered_ok if plan["trigger_platforms"] else plan["result_platforms"]
        if poll_targets:
            _log(f"\n[publish] >>> Polling cloud results for {', '.join(poll_targets)}...")
            res_map = collect_results(
                media_dir,
                poll_targets,
                gcloud=gcloud,
                bucket=bucket,
                yt_cfg=yt_cfg,
                bili_cfg=bili_cfg,
                wait=True,
                poll_interval=args.poll_interval,
                wait_timeout=args.wait_timeout,
                check_stale_yt=True,
                close_inflight=bool(triggered_ok),
            )
            for p, (st, detail) in res_map.items():
                summary[p] = (st, detail)
                if st != "ok":
                    any_error = True
    elif triggered_ok:
        _log(
            "\nCloud upload(s) triggered asynchronously! You can safely close/sleep your Mac now.\n"
            f"Fetch results later with:\n"
            f"  python tools/publish/publish_cloud.py result --media-dir {media_dir}"
        )

    print_summary(slug, summary)
    return 1 if any_error else 0


def cmd_result(args: argparse.Namespace) -> int:
    media_dir = Path(args.media_dir).expanduser().resolve()
    slug = media_dir.name
    platforms = (
        parse_csv_choices(args.platforms, ALL_PLATFORMS, flag_name="--platforms")
        if args.platforms
        else list(ALL_PLATFORMS)
    )
    yt_cfg = _resolve_yt_settings(args)
    bili_cfg = _resolve_bili_settings(args)
    bucket = _resolve_shared_bucket(
        args,
        yt_cfg,
        bili_cfg,
        need_yt_gcs="youtube" in platforms and yt_cfg["source"] == "gcs",
        need_bili_gcs="bilibili" in platforms,
    )
    if "bilibili" in platforms and not bucket:
        raise SystemExit("Missing GCS bucket for Bilibili result fetch.")
    gcloud = find_gcloud()
    res_map = collect_results(
        media_dir,
        platforms,
        gcloud=gcloud,
        bucket=bucket,
        yt_cfg=yt_cfg,
        bili_cfg=bili_cfg,
        wait=args.wait,
        poll_interval=args.poll_interval,
        wait_timeout=args.wait_timeout,
        check_stale_yt=True,
        close_inflight=True,
    )
    print_summary(slug, res_map)
    statuses = [st for st, _ in res_map.values()]
    if all(st == "ok" for st in statuses):
        return 0
    if any(st in ("error", "timeout") for st in statuses):
        return 1
    return 2


def cmd_cleanup(args: argparse.Namespace) -> int:
    media_dir = Path(args.media_dir).expanduser().resolve()
    bucket = stage_gcs.resolve_bucket(
        bucket=args.bucket,
        project=args.project,
        yt_config=Path(args.yt_config).expanduser(),
        bili_config=Path(args.bili_config).expanduser(),
    )
    if not bucket:
        raise SystemExit("Missing GCS bucket. Pass --bucket or configure .yt-cloud / .bili-cloud config.json.")
    gcloud = "gcloud" if args.dry_run else find_gcloud()
    return stage_gcs.cleanup_staging(gcloud, bucket, media_dir.name, dry_run=args.dry_run)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Unified cloud publishing orchestrator: stage GCS -> (YouTube || Bilibili) -> auto result"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--media-dir", required=True, help="~/Movies/running-content/YYYY-MM-DD-slug")
        sp.add_argument("--bucket", default="", help="Override shared GCS bucket")
        sp.add_argument("--project", default="", help="Override GCP project")
        sp.add_argument("--region", default="", help="Override GCP region")
        sp.add_argument("--yt-config", default=str(YT_CONFIG_PATH))
        sp.add_argument("--bili-config", default=str(stage_gcs.BILI_CONFIG_PATH))
        sp.add_argument("--token-file", default=str(DEFAULT_LOCAL_TOKEN))

    sp_up = sub.add_parser(
        "upload",
        help="Full automated publish (preflight -> stage GCS -> concurrent YT & Bili -> wait & record results)",
    )
    add_common(sp_up)
    sp_up.add_argument("--episode-dir", default="", help="Default: episodes/<slug>")
    sp_up.add_argument(
        "--steps",
        default="",
        help="Run only selected steps (comma-separated: stage,youtube,bilibili,result or all)",
    )
    sp_up.add_argument(
        "--platforms",
        default="",
        help="Target platforms (comma-separated: youtube,bilibili; default: both)",
    )
    sp_up.add_argument(
        "--skip-stage",
        action="store_true",
        help="Skip GCS staging step (verifies existing GCS video matches before triggering)",
    )
    sp_up.add_argument(
        "--parallel",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Trigger YouTube and Bilibili concurrently (default: True; use --no-parallel for sequential)",
    )
    sp_up.add_argument(
        "--wait",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Poll cloud results automatically and record todo/timeline (default: True; use --no-wait to exit right after triggering)",
    )
    sp_up.add_argument(
        "--notify",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Send a macOS notification with sound once cloud uploaders are triggered and it is safe to close the lid (default: True)",
    )
    sp_up.add_argument("--poll-interval", type=int, default=15, help="Seconds between result polls (default: 15)")
    sp_up.add_argument("--wait-timeout", type=int, default=1800, help="Max seconds to wait for cloud results (default: 1800)")
    sp_up.add_argument("--keep-staging", action=argparse.BooleanOptionalAction, default=True)
    sp_up.add_argument("--yt-source", choices=("gcs", "drive"), default=None, help="YouTube staging backend (default: gcs)")
    sp_up.add_argument("--yt-privacy", choices=("public", "unlisted", "private"), default="public")
    sp_up.add_argument("--no-verify-drive", action="store_true")
    sp_up.add_argument("--drive-wait-s", type=int, default=600)
    sp_up.add_argument("--bili-runner", choices=bc.RUNNERS, default=None)
    sp_up.add_argument("--bili-ssh-host", default=None)
    sp_up.add_argument("--bili-remote-dir", default=None)
    sp_up.add_argument("--bili-line", choices=tuple(bu.LINES.keys()), default=None)
    sp_up.add_argument("--bili-limit", type=int, default=None)
    sp_up.add_argument("--bili-tid", type=int, default=bu.TID)
    sp_up.add_argument("--bili-copyright", type=int, default=bu.COPYRIGHT)
    sp_up.add_argument("--force", action="store_true", help="Override duplicate upload guard / force re-upload video")
    sp_up.add_argument("--dry-run", action="store_true")
    sp_up.set_defaults(func=cmd_upload)

    sp_res = sub.add_parser("result", help="Fetch (or wait for) cloud upload results and record todo/timeline")
    add_common(sp_res)
    sp_res.add_argument("--platforms", default="", help="Target platforms (default: youtube,bilibili)")
    sp_res.add_argument("--yt-source", choices=("gcs", "drive"), default=None, help="YouTube result backend (default: gcs)")
    sp_res.add_argument("--wait", action=argparse.BooleanOptionalAction, default=False, help="Keep polling until ready (default: False)")
    sp_res.add_argument("--poll-interval", type=int, default=15)
    sp_res.add_argument("--wait-timeout", type=int, default=1800)
    sp_res.set_defaults(func=cmd_result)

    sp_cln = sub.add_parser("cleanup", help="Manually delete gs://<bucket>/staging/<slug>/")
    add_common(sp_cln)
    sp_cln.add_argument("--dry-run", action="store_true")
    sp_cln.set_defaults(func=cmd_cleanup)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
