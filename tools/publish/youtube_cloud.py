#!/usr/bin/env python3
"""Local CLI to trigger remote YouTube upload via GCP Cloud Run Jobs.

Supports two staging backends (default: gcs; manually switchable to drive):
  - gcs   (default): upload directly to GCS bucket staging/<slug>/, then fire Cloud Run Job async.
  - drive (manual) : stage chunks via stage_drive_chunks.py + metadata.json into Google Drive,
                     verify cloud readiness via Drive API, then fire Cloud Run Job async.

After the async trigger returns, the Mac can safely sleep or go offline.
Run `youtube_cloud.py result --media-dir ...` later to fetch the YouTube URL and mark todo done.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import log_timeline  # noqa: E402
import stage_gcs  # noqa: E402
import todo_list  # noqa: E402
from _google_common import (  # noqa: E402
    DEFAULT_CONFIG_PATH,
    DEFAULT_LOCAL_TOKEN,
    FOLDER_MIME,
    drive_download_bytes,
    drive_find_child,
    drive_list_children_map,
    find_gcloud,
    load_drive_service,
)

DRIVE_LEAVES = ("我的云端硬盘", "My Drive")
RUN_RECORD = "youtube-upload-run.json"
_EXEC_NAME_RE = re.compile(r"Execution \[([^\]]+)\]|executions/([A-Za-z0-9][A-Za-z0-9._-]*)")


def load_cloud_config(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _extract_section(markdown: str, heading_pattern: str, stop_pattern: str) -> str:
    lines = markdown.splitlines()
    in_section = False
    out: list[str] = []
    for line in lines:
        if not in_section:
            if re.match(heading_pattern, line.strip()):
                in_section = True
            continue
        if re.match(stop_pattern, line.strip()):
            break
        out.append(line)
    return "\n".join(out).strip()


def parse_plan_youtube(plan_path: Path) -> dict[str, Any]:
    """Parse title, YouTube description, and YouTube tags from episodes/<slug>/plan.md."""
    text = plan_path.read_text(encoding="utf-8")

    # 1. Title
    title_sec = _extract_section(text, r"^##\s+标题\s*$", r"^##\s+")
    title = ""
    for line in title_sec.splitlines():
        s = line.strip().lstrip(">").strip()
        if not s:
            continue
        if "发这个" in s:
            m = re.search(r"发这个[：:]\s*(.+)$", s)
            if m and m.group(1).strip():
                title = m.group(1).strip()
                break
            continue
        if not title:
            title = s
    if not title:
        raise ValueError(f"Could not parse ## 标题 from {plan_path}")

    # 2. YouTube description (must not contain http:// or https:// per p3-subs)
    desc = _extract_section(text, r"^###\s+YouTube\s*$", r"^#{2,3}\s+")
    if not desc:
        raise ValueError(f"Could not parse ### YouTube description from {plan_path}")
    if re.search(r"https?://", desc, flags=re.IGNORECASE):
        raise ValueError("YouTube description in plan.md must not contain http:// or https:// links")

    # 3. YouTube tags
    tags_sec = _extract_section(text, r"^##\s+标签\s*$", r"^##\s+")
    yt_tags: list[str] = []
    m_yt = re.search(r"YouTube\s*标签[：:]\s*```[^\n]*\n(.*?)```", tags_sec, flags=re.DOTALL)
    if m_yt:
        raw_tags = m_yt.group(1).strip()
        yt_tags = [t.strip().lstrip("#") for t in re.split(r"[,，\n]+", raw_tags) if t.strip()]
    if not yt_tags:
        raise ValueError(f"Could not parse YouTube tags from {plan_path}")

    return {"title": title, "description": desc, "tags": yt_tags}


def read_pack_sha256(media_dir: Path, video_name: str) -> str | None:
    sha_file = media_dir / "logs" / "pack-sha256.txt"
    if not sha_file.is_file():
        return None
    for raw in sha_file.read_text(encoding="utf-8").splitlines():
        parts = raw.strip().split(None, 1)
        if len(parts) == 2 and len(parts[0]) == 64:
            if Path(parts[1].strip()).name == video_name:
                return parts[0].lower()
    return None


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def resolve_upload_assets(media_dir: Path) -> tuple[Path, Path, Path | None]:
    upload_dir = media_dir / "upload"
    if not upload_dir.is_dir():
        raise FileNotFoundError(f"upload/ directory not found in {media_dir}; run pack_upload.py first")
    mp4s = sorted(p for p in upload_dir.glob("*.mp4") if p.is_file())
    if len(mp4s) != 1:
        raise ValueError(f"Expected exactly 1 .mp4 in {upload_dir}, found {len(mp4s)}: {[p.name for p in mp4s]}")
    cover = upload_dir / "cover-16x9-1920x1080.jpg"
    if not cover.is_file():
        raise FileNotFoundError(f"Missing 16:9 cover in upload/: {cover}")
    srt = upload_dir / "subtitles.srt"
    return mp4s[0], cover, (srt if srt.is_file() else None)


def build_metadata(
    media_dir: Path,
    episode_dir: Path,
    *,
    privacy: str = "public",
    category_id: str = "22",
    language: str = "zh-Hans",
) -> tuple[dict[str, Any], Path, Path, Path | None]:
    slug = media_dir.name
    plan_path = episode_dir / "plan.md"
    if not plan_path.is_file():
        raise FileNotFoundError(f"plan.md not found: {plan_path}")
    parsed = parse_plan_youtube(plan_path)
    video_path, cover_path, srt_path = resolve_upload_assets(media_dir)
    sha256 = read_pack_sha256(media_dir, video_path.name) or compute_sha256(video_path)
    meta = {
        "slug": slug,
        "title": parsed["title"],
        "description": parsed["description"],
        "tags": parsed["tags"],
        "privacy_status": privacy,
        "category_id": category_id,
        "language": language,
        "video_filename": video_path.name,
        "video_bytes": video_path.stat().st_size,
        "sha256": sha256,
        "gcs_video_object": f"staging/{slug}/video.mp4",
        "gcs_cover_object": f"staging/{slug}/cover-16x9.jpg",
        "gcs_srt_object": f"staging/{slug}/subtitles.srt" if srt_path else None,
    }
    return meta, video_path, cover_path, srt_path


def find_local_drive_root(drive_root_name: str) -> Path:
    cloud = Path("~/Library/CloudStorage").expanduser()
    if cloud.is_dir():
        for account in sorted(cloud.glob("GoogleDrive-*")):
            for leaf in DRIVE_LEAVES:
                candidate = account / leaf / drive_root_name
                if candidate.is_dir():
                    return candidate
    raise FileNotFoundError(f"Could not locate local Google Drive folder '{drive_root_name}' under ~/Library/CloudStorage")


def build_execute_cmd(
    gcloud: str,
    *,
    project: str,
    region: str,
    job: str,
    slug: str,
    source: str,
    bucket: str,
    drive_root: str,
    wait: bool,
    keep_staging: bool,
) -> list[str]:
    env_pairs = [
        f"YT_SLUG={slug}",
        f"YT_SOURCE={source}",
        f"YT_DRIVE_ROOT={drive_root}",
    ]
    if bucket:
        env_pairs.append(f"YT_GCS_BUCKET={bucket}")
    if keep_staging:
        env_pairs.append("YT_KEEP_STAGING=1")
    cmd = [
        gcloud, "run", "jobs", "execute", job,
        "--project", project,
        "--region", region,
        "--update-env-vars", ",".join(env_pairs),
    ]
    cmd.append("--wait" if wait else "--async")
    return cmd


def youtube_inflight(media_dir: Path) -> bool:
    """True when timeline has a START youtube-upload that no later END/FAIL closed."""
    path = Path(media_dir) / "logs" / "timeline.txt"
    if not path.is_file():
        return False
    return log_timeline.unmatched_start(path.read_text(encoding="utf-8"), "youtube-upload") is not None


def refuse_duplicate_upload(media_dir: Path, force: bool) -> None:
    if force:
        return
    status = todo_list.load(media_dir)
    if status.get("youtube") == "done":
        raise SystemExit("logs/todo.md youtube is already done; pass --force to override")
    if youtube_inflight(media_dir):
        raise SystemExit(
            "logs/timeline.txt has START youtube-upload without END/FAIL; pass --force to override"
        )


def write_run_record(
    media_dir: Path,
    *,
    slug: str,
    started_at: str,
    execution_name: str = "",
) -> Path:
    path = Path(media_dir) / "logs" / RUN_RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "slug": slug,
        "started_at": started_at,
        "execution_name": execution_name,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def read_run_record(media_dir: Path) -> dict[str, Any]:
    path = Path(media_dir) / "logs" / RUN_RECORD
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def parse_execution_name(output: str) -> str:
    m = _EXEC_NAME_RE.search(output or "")
    if not m:
        return ""
    return (m.group(1) or m.group(2) or "").strip()


def check_execution_status(
    gcloud: str,
    *,
    execution_name: str,
    project: str,
    region: str,
) -> tuple[str, str]:
    """Return ('running'|'succeeded'|'failed'|'unknown', detail) for a Cloud Run execution."""
    if not execution_name or not project:
        return "unknown", ""
    proc = subprocess.run(
        [
            gcloud,
            "run",
            "jobs",
            "executions",
            "describe",
            execution_name,
            "--project",
            project,
            "--region",
            region,
            "--format=json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return "unknown", ""
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return "unknown", ""
    conditions = (data.get("status") or {}).get("conditions") or []
    for cond in conditions:
        if cond.get("type") == "Completed":
            st = str(cond.get("status") or "").lower()
            msg = str(cond.get("message") or cond.get("reason") or "").strip()
            if st == "true":
                return "succeeded", msg
            if st == "false":
                return "failed", msg or "Cloud Run execution failed"
            return "running", msg
    return "running", ""


def stage_to_gcs(
    gcloud: str,
    bucket: str,
    slug: str,
    meta: dict[str, Any],
    video_path: Path,
    cover_path: Path,
    srt_path: Path | None,
    *,
    dry_run: bool,
    require_staged: bool = False,
    metadata_only: bool = False,
) -> bool:
    """Upload YouTube metadata.json (and shared assets unless already staged in GCS).

    Returns True when remote video.mp4 was reused without re-uploading.
    """
    prefix = f"gs://{bucket}/staging/{slug}"
    video_dst = f"{prefix}/video.mp4"
    reused_video = False
    manifest: dict[str, Any] | None = None

    if not dry_run:
        matched, existing_size, manifest = stage_gcs.check_staged_video(
            gcloud,
            bucket,
            slug,
            expected_bytes=int(meta["video_bytes"]),
            expected_sha256=str(meta.get("sha256") or ""),
        )
        if matched:
            reused_video = True
            print(
                f"[gcs] Reusing existing {video_dst} ({existing_size} bytes, sha256 matches)",
                flush=True,
            )
        elif require_staged:
            raise RuntimeError(
                f"GCS staging video not ready at {video_dst} "
                f"(remote_size={existing_size}, expected={meta['video_bytes']}). "
                f"Run stage_gcs.py upload first or pass --stage."
            )
        elif existing_size is not None:
            print(
                f"[gcs] Not reusing {video_dst}: size or sha256 does not match the local video",
                flush=True,
            )

    skip_shared_media = metadata_only or (
        reused_video
        and isinstance(manifest, dict)
        and bool(manifest.get("gcs_cover_16x9_object"))
        and (srt_path is None or bool(manifest.get("gcs_srt_object")))
    )

    with tempfile.TemporaryDirectory(prefix="yt-meta-") as tmp:
        meta_path = Path(tmp) / "metadata.json"
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        transfers: list[tuple[Path, str]] = []
        if not reused_video and not metadata_only:
            transfers.append((video_path, video_dst))
        if not skip_shared_media:
            transfers.append((cover_path, f"{prefix}/cover-16x9.jpg"))
            if srt_path:
                transfers.append((srt_path, f"{prefix}/subtitles.srt"))
        transfers.append((meta_path, f"{prefix}/metadata.json"))

        gcs_env = stage_gcs.gcs_transfer_env()
        for src, dst in transfers:
            cmd = [gcloud, "storage", "cp", str(src), dst]
            print(f"[gcs] $ {' '.join(cmd)}", flush=True)
            if not dry_run:
                subprocess.run(cmd, check=True, env=gcs_env)
    return reused_video


def stage_to_drive(
    media_dir: Path,
    slug: str,
    drive_root_name: str,
    meta: dict[str, Any],
    video_path: Path,
    cover_path: Path,
    srt_path: Path | None,
    *,
    dry_run: bool,
) -> tuple[Path, bool]:
    drive_root = find_local_drive_root(drive_root_name)
    ep_drive = drive_root / slug
    chunks_dir = ep_drive / "chunks"
    work_dir = media_dir / "yt-drive-chunks"

    # Reuse existing Drive chunks if manifest.txt already matches our current SHA-256.
    reuse_chunks = False
    existing_manifest = chunks_dir / "manifest.txt"
    if existing_manifest.is_file():
        if meta["sha256"] in existing_manifest.read_text(encoding="utf-8"):
            reuse_chunks = True
            print(f"[drive] Reusing existing chunks in {chunks_dir} (SHA-256 matches)", flush=True)

    if not reuse_chunks:
        stage_script = Path(__file__).resolve().parent / "stage_drive_chunks.py"
        cmd = [
            sys.executable, str(stage_script),
            "--src", str(video_path),
            "--drive-folder", f"{drive_root_name}/{slug}/chunks",
            "--work-dir", str(work_dir),
        ]
        print(f"[drive] $ {' '.join(cmd)}", flush=True)
        if not dry_run:
            subprocess.run(cmd, check=True)

    if not dry_run:
        ep_drive.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cover_path, ep_drive / cover_path.name)
        if srt_path:
            shutil.copy2(srt_path, ep_drive / srt_path.name)
        (ep_drive / "metadata.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"[drive] Staged cover, subtitles, and metadata.json into {ep_drive}", flush=True)
    return ep_drive, reuse_chunks


def verify_drive_cloud_ready(token_path: Path, drive_root_name: str, slug: str, timeout_s: int = 600) -> bool:
    """Verify via Drive API that metadata.json and all manifest chunks have stable cloud ids & full sizes."""
    if not token_path.is_file():
        print(f"[drive] Local token not found at {token_path}; skipping local Drive API verification (Cloud Run Job will wait/verify).", flush=True)
        return False

    sys.path.insert(0, str(Path(__file__).resolve().parent / "cloud_yt"))
    from job_main import parse_manifest  # noqa: E402

    drive = load_drive_service(token_path)
    deadline = time.monotonic() + timeout_s
    while True:
        root = drive_find_child(drive, None, drive_root_name, mime_type=FOLDER_MIME)
        ep = drive_find_child(drive, root["id"], slug, mime_type=FOLDER_MIME) if root else None
        if ep:
            children = drive_list_children_map(drive, ep["id"])
            chunks_folder = children.get("chunks")
            if chunks_folder and "metadata.json" in children:
                cfiles = drive_list_children_map(drive, chunks_folder["id"])
                if "manifest.txt" in cfiles:
                    manifest_text = drive_download_bytes(drive, cfiles["manifest.txt"]["id"]).decode("utf-8")
                    chunks, _, _ = parse_manifest(manifest_text)
                    missing = [
                        f"{n}({cfiles.get(n, {}).get('size', -1)}/{sz})"
                        for n, sz in chunks
                        if n not in cfiles or int(cfiles[n].get("size", -1)) != sz
                    ]
                    if not missing:
                        print(f"[drive] Drive API confirmed all {len(chunks)} chunks + metadata.json synced!", flush=True)
                        return True
                    status = f"{len(chunks) - len(missing)}/{len(chunks)} chunks synced (missing: {', '.join(missing[:3])})"
                else:
                    status = "waiting for chunks/manifest.txt in Drive API"
            else:
                status = "waiting for chunks/ and metadata.json in Drive API"
        else:
            status = f"waiting for {drive_root_name}/{slug} folder in Drive API"

        if time.monotonic() >= deadline:
            raise TimeoutError(f"Drive API sync check timed out after {timeout_s}s: {status}")
        print(f"[drive] {status}; rechecking in 10s...", flush=True)
        time.sleep(10)


def fetch_drive_result(token_path: Path, drive_root_name: str, slug: str) -> dict[str, Any] | None:
    """Fallback result fetch from Google Drive `<drive_root>/<slug>/upload_result.json`."""
    if not token_path.is_file():
        return None
    drive = load_drive_service(token_path)
    root = drive_find_child(drive, None, drive_root_name, mime_type=FOLDER_MIME)
    if not root:
        return None
    ep = drive_find_child(drive, root["id"], slug, mime_type=FOLDER_MIME)
    if not ep:
        return None
    res_file = drive_find_child(drive, ep["id"], "upload_result.json")
    if not res_file:
        return None
    return json.loads(drive_download_bytes(drive, res_file["id"]).decode("utf-8"))


def record_upload_result(
    media_dir: Path,
    result: dict[str, Any],
    *,
    close_inflight: bool = False,
) -> Path:
    """Write result JSON to logs/youtube-upload-result.json and mark timeline + todo idempotently."""
    out_log = media_dir / "logs" / "youtube-upload-result.json"
    out_log.parent.mkdir(parents=True, exist_ok=True)
    out_log.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    url = result.get("url", "")
    if url:
        status = todo_list.load(media_dir)
        timeline_path = media_dir / "logs" / "timeline.txt"
        existing_tl = timeline_path.read_text(encoding="utf-8") if timeline_path.is_file() else ""
        if status.get("youtube") != "done":
            if log_timeline.unmatched_start(existing_tl, "youtube-upload"):
                log_timeline.end(media_dir, "youtube-upload", note=f"{url} ({result.get('source', 'cloud')})")
            todo_list.mark(media_dir, "youtube", "done")
        elif close_inflight and log_timeline.unmatched_start(existing_tl, "youtube-upload"):
            log_timeline.end(media_dir, "youtube-upload", note=f"{url} ({result.get('source', 'cloud')})")
    return out_log


def cmd_upload(args: argparse.Namespace) -> int:
    media_dir = Path(args.media_dir).expanduser().resolve()
    slug = media_dir.name
    refuse_duplicate_upload(media_dir, getattr(args, "force", False))
    episode_dir = Path(args.episode_dir).expanduser().resolve() if args.episode_dir else Path("episodes") / slug

    cfg = load_cloud_config(Path(args.config).expanduser())
    project = args.project or cfg.get("project") or ""
    region = args.region or cfg.get("region") or "us-west1"
    bucket = args.bucket or cfg.get("bucket") or ""
    job = args.job or cfg.get("job") or "running-yt-upload"
    drive_root = args.drive_root or cfg.get("drive_root") or "跑步成片"
    source = args.source or cfg.get("default_source") or "gcs"
    keep_staging = (
        args.keep_staging
        if args.keep_staging is not None
        else (source == "gcs")
    )
    auto_stage = bool(getattr(args, "stage", False))

    if not project:
        raise SystemExit("Missing GCP project. Run tools/publish/cloud_yt/deploy.sh first or pass --project.")
    if source == "gcs" and not bucket:
        raise SystemExit("Missing GCS bucket for --source gcs. Pass --bucket or set it in config.json.")

    if not args.dry_run:
        status = todo_list.load(media_dir)
        if status.get("pack-upload") != "done":
            raise SystemExit("logs/todo.md requires pack-upload: done before uploading to YouTube.")

    meta, video_path, cover_path, srt_path = build_metadata(
        media_dir, episode_dir, privacy=args.privacy
    )
    gcloud = "gcloud" if args.dry_run else find_gcloud()

    print(f"Slug    : {slug}")
    print(f"Source  : {source} (default=gcs; switchable via --source gcs|drive)")
    print(f"Title   : {meta['title']}")
    print(f"Video   : {video_path.name} ({meta['video_bytes'] / (1024**3):.2f} GiB, sha256={meta['sha256'][:12]}...)")
    print(f"Tags    : {', '.join(meta['tags'])}")

    if source == "gcs":
        if auto_stage:
            stage_gcs.stage_episode(
                media_dir,
                bucket=bucket,
                gcloud=gcloud,
                force=bool(getattr(args, "force", False)),
                dry_run=args.dry_run,
            )
            stage_to_gcs(
                gcloud,
                bucket,
                slug,
                meta,
                video_path,
                cover_path,
                srt_path,
                dry_run=args.dry_run,
                require_staged=not args.dry_run,
                metadata_only=True,
            )
        else:
            stage_to_gcs(
                gcloud,
                bucket,
                slug,
                meta,
                video_path,
                cover_path,
                srt_path,
                dry_run=args.dry_run,
                require_staged=not args.dry_run,
                metadata_only=args.dry_run,
            )
            if not args.dry_run and todo_list.load(media_dir).get("drive") != "done":
                todo_list.mark(media_dir, "drive", "done")
    else:
        _ep_drive, reused = stage_to_drive(
            media_dir, slug, drive_root, meta, video_path, cover_path, srt_path, dry_run=args.dry_run
        )
        if not args.dry_run:
            if reused:
                log_timeline.start(media_dir, "drive-stage")
                log_timeline.end(media_dir, "drive-stage", note=f"reused existing drive chunks ({drive_root}/{slug})")
            if not args.no_verify_drive:
                verify_drive_cloud_ready(Path(args.token_file).expanduser(), drive_root, slug, timeout_s=args.drive_wait_s)
            todo_list.mark(media_dir, "drive", "done")

    exec_cmd = build_execute_cmd(
        gcloud,
        project=project,
        region=region,
        job=job,
        slug=slug,
        source=source,
        bucket=bucket,
        drive_root=drive_root,
        wait=args.wait,
        keep_staging=keep_staging,
    )
    print(f"[cloud-run] $ {' '.join(exec_cmd)}", flush=True)
    if args.dry_run:
        return 0

    started_at = datetime.now(timezone.utc).isoformat()
    # Persist started_at BEFORE launching Cloud Run so even an interrupted trigger
    # prevents stale pre-run result JSON from being mistaken for this run.
    write_run_record(media_dir, slug=slug, started_at=started_at, execution_name="")
    log_timeline.start(media_dir, "youtube-upload")
    proc = subprocess.run(exec_cmd, capture_output=True, text=True)
    if proc.stdout:
        print(proc.stdout, end="", flush=True)
    if proc.stderr:
        print(proc.stderr, end="", file=sys.stderr, flush=True)
    if proc.returncode != 0:
        log_timeline.fail(media_dir, "youtube-upload", rc=proc.returncode, note=f"cloud run execute failed ({source})")
        return proc.returncode

    exec_name = parse_execution_name((proc.stdout or "") + "\n" + (proc.stderr or ""))
    if exec_name:
        write_run_record(media_dir, slug=slug, started_at=started_at, execution_name=exec_name)

    if args.wait:
        return cmd_result(args)

    print(
        "\nCloud Run Job triggered asynchronously! You can safely close/sleep your Mac now.\n"
        f"Check result later with:\n"
        f"  python tools/publish/youtube_cloud.py result --media-dir {media_dir}",
        flush=True,
    )
    return 0


def _parse_utc_timestamp(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _result_is_stale(media_dir: Path, result: dict[str, Any]) -> bool:
    """Return True if a run record exists and the result predates (or lacks) finished_at."""
    rec = read_run_record(media_dir)
    started_raw = str(rec.get("started_at") or "").strip()
    if not started_raw:
        return False
    started_dt = _parse_utc_timestamp(started_raw)
    if started_dt is None:
        return False
    finished_dt = _parse_utc_timestamp(str(result.get("finished_at") or ""))
    if finished_dt is None:
        return True
    return finished_dt < started_dt


def _load_gcs_result(gcloud: str, bucket: str, slug: str) -> tuple[str, dict[str, Any] | None, str]:
    result_uri = f"gs://{bucket}/results/{slug}.json"
    proc = subprocess.run(
        [gcloud, "storage", "cat", result_uri],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return "missing", None, ""
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return "invalid", None, f"Corrupt JSON at {result_uri}: {exc}"
    if not isinstance(data, dict):
        return "invalid", None, f"Unexpected JSON payload at {result_uri}"
    return "found", data, ""


def _validate_yt_result(
    media_dir: Path,
    result: dict[str, Any],
    *,
    check_stale: bool,
) -> tuple[str, dict[str, Any] | None, str]:
    slug = media_dir.name
    got_slug = str(result.get("slug") or "").strip()
    if got_slug and got_slug != slug:
        return "invalid", result, f"Result slug mismatch: expected {slug}, got {got_slug!r}"
    if check_stale and _result_is_stale(media_dir, result):
        return "pending", None, "stale YouTube result from earlier run"
    if str(result.get("status") or "").lower() == "error":
        err = str(result.get("error") or "youtube upload failed")
        return "error", result, err
    url = str(result.get("url") or "").strip()
    if not url:
        return "invalid", result, "YouTube result missing url"
    return "ok", result, url


def fetch_result_once(
    media_dir: Path,
    *,
    gcloud: str,
    bucket: str,
    drive_root: str,
    token_file: Path,
    source: str | None = None,
    check_stale: bool = False,
) -> tuple[str, dict[str, Any] | None, str]:
    """Fetch and validate YouTube upload result once without printing diagnostics.

    Returns (state, payload_or_None, detail):
      - ('ok', payload, url)        valid completed upload
      - ('error', payload, err)     remote reported error
      - ('invalid', payload, msg)   corrupt JSON, slug mismatch, or missing url
      - ('pending', None, reason)   not ready yet or stale
    """
    slug = media_dir.name

    def try_drive() -> tuple[str, dict[str, Any] | None, str]:
        try:
            data = fetch_drive_result(token_file, drive_root, slug)
        except json.JSONDecodeError as exc:
            return "invalid", None, f"Corrupt Drive upload_result.json: {exc}"
        if data is None:
            return "missing", None, ""
        if not isinstance(data, dict):
            return "invalid", None, "Unexpected Drive upload_result.json payload"
        return "found", data, ""

    candidates: list[tuple[str, dict[str, Any] | None, str]] = []
    if source == "drive":
        candidates.append(try_drive())
        if bucket and candidates[-1][0] == "missing":
            candidates.append(_load_gcs_result(gcloud, bucket, slug))
    elif source == "gcs":
        if bucket:
            candidates.append(_load_gcs_result(gcloud, bucket, slug))
        else:
            candidates.append(try_drive())
    else:
        if bucket:
            candidates.append(_load_gcs_result(gcloud, bucket, slug))
        if not candidates or candidates[-1][0] == "missing":
            candidates.append(try_drive())

    stale_detail = ""
    for st, data, err in candidates:
        if st == "invalid":
            return "invalid", None, err
        if st == "found" and data is not None:
            val_state, val_payload, val_detail = _validate_yt_result(
                media_dir, data, check_stale=check_stale
            )
            if val_state != "pending":
                return val_state, val_payload, val_detail
            stale_detail = val_detail
    return "pending", None, stale_detail or "result not ready yet"


def cmd_result(args: argparse.Namespace) -> int:
    media_dir = Path(args.media_dir).expanduser().resolve()
    slug = media_dir.name
    cfg = load_cloud_config(Path(args.config).expanduser())
    project = args.project or cfg.get("project") or ""
    region = args.region or cfg.get("region") or "us-west1"
    bucket = args.bucket or cfg.get("bucket") or ""
    job = args.job or cfg.get("job") or "running-yt-upload"
    drive_root = getattr(args, "drive_root", "") or cfg.get("drive_root") or "跑步成片"
    source = getattr(args, "source", None)
    token_file = Path(getattr(args, "token_file", str(DEFAULT_LOCAL_TOKEN))).expanduser()
    gcloud = find_gcloud()

    state, result, detail = fetch_result_once(
        media_dir,
        gcloud=gcloud,
        bucket=bucket,
        drive_root=drive_root,
        token_file=token_file,
        source=source,
        check_stale=True,
    )

    if state in ("error", "invalid"):
        if result is not None:
            if state == "error":
                out_log = media_dir / "logs" / "youtube-upload-result.json"
                out_log.parent.mkdir(parents=True, exist_ok=True)
                out_log.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(result, ensure_ascii=False, indent=2))
        if state == "error":
            log_timeline.fail(media_dir, "youtube-upload", rc=1, note=detail)
        print(f"YouTube result error: {detail}", file=sys.stderr)
        return 1

    if state != "ok" or result is None:
        where = f"gs://{bucket}/results/{slug}.json" if bucket else f"Drive {drive_root}/{slug}/upload_result.json"
        print(f"Result not ready yet at {where}. Checking recent Cloud Run Job executions...", flush=True)
        if project:
            subprocess.run(
                [gcloud, "run", "jobs", "executions", "list", "--job", job, "--project", project, "--region", region, "--limit", "5"],
                check=False,
            )
        return 1

    record_upload_result(media_dir, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    url = result.get("url", "")
    if url:
        print(f"\nVerified youtube: done in {media_dir / 'logs' / 'todo.md'} ({url})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cloud Run Jobs YouTube upload trigger (GCS default, Drive switchable)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--media-dir", required=True, help="~/Movies/running-content/YYYY-MM-DD-slug")
        sp.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
        sp.add_argument("--project", default="")
        sp.add_argument("--region", default="")
        sp.add_argument("--bucket", default="")
        sp.add_argument("--job", default="")
        sp.add_argument("--drive-root", default="", help="Drive root folder name (default: 跑步成片)")
        sp.add_argument("--token-file", default=str(DEFAULT_LOCAL_TOKEN))

    sp_up = sub.add_parser("upload", help="Trigger YouTube Cloud Run Job (requires GCS staged unless --stage or --source drive)")
    add_common(sp_up)
    sp_up.add_argument("--episode-dir", default="", help="Default: episodes/<slug>")
    sp_up.add_argument("--source", choices=("gcs", "drive"), default=None, help="Staging backend: gcs (default) or drive")
    sp_up.add_argument("--privacy", choices=("public", "unlisted", "private"), default="public")
    sp_up.add_argument("--wait", action="store_true", help="Wait for Cloud Run Job to finish instead of async return")
    sp_up.add_argument(
        "--stage",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Automatically run stage_gcs before triggering (default: False; requires stage_gcs.py upload first)",
    )
    sp_up.add_argument(
        "--keep-staging",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Keep staging files after upload (default: True for gcs, False for drive)",
    )
    sp_up.add_argument("--force", action="store_true", help="Allow re-upload even if todo/timeline already recorded youtube")
    sp_up.add_argument("--no-verify-drive", action="store_true", help="Skip local Drive API sync wait in --source drive mode")
    sp_up.add_argument("--drive-wait-s", type=int, default=600)
    sp_up.add_argument("--dry-run", action="store_true")
    sp_up.set_defaults(func=cmd_upload)

    sp_res = sub.add_parser("result", help="Fetch Cloud Run YouTube upload result JSON and mark todo done")
    add_common(sp_res)
    sp_res.add_argument("--source", choices=("gcs", "drive"), default=None, help="Prefer result from gcs or drive")
    sp_res.set_defaults(func=cmd_result)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
