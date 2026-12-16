#!/usr/bin/env python3
"""Atomic Step 1: stage shared episode assets to GCS once for all cloud uploaders.

Uploads upload/ artifacts to gs://<bucket>/staging/<slug>/:
  - video.mp4           (shared large video; reused when remote size & sha256 match)
  - cover-16x9.jpg      (if present in upload/)
  - cover-4x3.jpg       (if present in upload/)
  - subtitles.srt       (if present in upload/)
  - stage_manifest.json (neutral manifest recording video_bytes, sha256, and staged objects)

Subcommands:
  upload   Upload (or reuse) shared episode assets to GCS and mark todo drive: done
  verify   Verify remote staging/<slug>/video.mp4 matches local size and sha256
  cleanup  Manually delete gs://<bucket>/staging/<slug>/ (bucket also has 1-day lifecycle)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import log_timeline  # noqa: E402
import todo_list  # noqa: E402
from _google_common import DEFAULT_CONFIG_PATH as YT_CONFIG_PATH, find_gcloud  # noqa: E402

BILI_CONFIG_PATH = Path("~/Movies/running-content/.bili-cloud/config.json").expanduser()
STAGE_MANIFEST = "stage_manifest.json"
COVER_16X9 = "cover-16x9-1920x1080.jpg"
COVER_4X3 = "cover-4x3-1920x1440.jpg"
SUBTITLES_SRT = "subtitles.srt"


def load_json_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Invalid JSON in config file {path}: {exc}") from None
    if not isinstance(data, dict):
        raise SystemExit(f"Expected JSON object in config file {path}")
    return data


def resolve_bucket(
    *,
    bucket: str = "",
    project: str = "",
    yt_config: Path = YT_CONFIG_PATH,
    bili_config: Path = BILI_CONFIG_PATH,
) -> str:
    """Resolve GCS staging bucket from CLI args or cloud config files.

    Raises SystemExit if both config files specify different non-empty buckets.
    """
    if bucket:
        return bucket
    yt_cfg = load_json_config(yt_config)
    bili_cfg = load_json_config(bili_config)
    yt_bkt = str(yt_cfg.get("bucket") or "").strip()
    bili_bkt = str(bili_cfg.get("bucket") or "").strip()
    if yt_bkt and bili_bkt and yt_bkt != bili_bkt:
        raise SystemExit(
            f"Conflicting GCS buckets in configs (youtube={yt_bkt}, bilibili={bili_bkt}); "
            f"pass --bucket explicitly."
        )
    if yt_bkt or bili_bkt:
        return yt_bkt or bili_bkt
    proj = project or str(yt_cfg.get("project") or bili_cfg.get("project") or "")
    if proj:
        return f"running-yt-stage-{proj}"
    return ""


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
        for block in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def resolve_shared_assets(media_dir: Path) -> dict[str, Any]:
    """Locate shared upload/ artifacts and compute/read video sha256."""
    upload_dir = media_dir / "upload"
    if not upload_dir.is_dir():
        raise FileNotFoundError(f"upload/ directory not found in {media_dir}; run pack_upload.py first")
    mp4s = sorted(p for p in upload_dir.glob("*.mp4") if p.is_file())
    if len(mp4s) != 1:
        raise ValueError(
            f"Expected exactly 1 .mp4 in {upload_dir}, found {len(mp4s)}: {[p.name for p in mp4s]}"
        )
    video_path = mp4s[0]
    video_bytes = video_path.stat().st_size
    sha256 = read_pack_sha256(media_dir, video_path.name) or compute_sha256(video_path)

    cover16 = upload_dir / COVER_16X9
    cover43 = upload_dir / COVER_4X3
    srt = upload_dir / SUBTITLES_SRT
    return {
        "slug": media_dir.name,
        "video_path": video_path,
        "video_bytes": video_bytes,
        "sha256": sha256,
        "cover16_path": cover16 if cover16.is_file() else None,
        "cover43_path": cover43 if cover43.is_file() else None,
        "srt_path": srt if srt.is_file() else None,
    }


def gcs_transfer_env() -> dict[str, str]:
    """Tuned GCS composite upload settings for ~100ms RTT proxy links."""
    env = os.environ.copy()
    env.setdefault("CLOUDSDK_STORAGE_PROCESS_COUNT", "4")
    env.setdefault("CLOUDSDK_STORAGE_THREAD_COUNT", "2")
    env.setdefault("CLOUDSDK_STORAGE_PARALLEL_COMPOSITE_UPLOAD_COMPONENT_SIZE", "20M")
    return env


def gcs_object_size(gcloud: str, gs_uri: str) -> int | None:
    res = subprocess.run(
        [gcloud, "storage", "ls", "-l", gs_uri],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return None
    for line in res.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 3 and parts[-1] == gs_uri and parts[0].isdigit():
            return int(parts[0])
    return None


def fetch_remote_manifest(gcloud: str, bucket: str, slug: str) -> dict[str, Any] | None:
    uri = f"gs://{bucket}/staging/{slug}/{STAGE_MANIFEST}"
    res = subprocess.run(
        [gcloud, "storage", "cat", uri],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not (res.stdout or "").strip():
        return None
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def remote_staged_sha256s(gcloud: str, bucket: str, slug: str) -> list[str]:
    """Collect authoritative sha256 values recorded beside staging/<slug>/video.mp4.

    When stage_manifest.json exists with a valid sha256, it is authoritative (so
    stale metadata.json / bili_metadata.json left over from an earlier export do
    not falsely block a newly re-staged video). Otherwise falls back to checking
    bili_metadata.json and metadata.json for legacy staging compatibility.
    """
    manifest = fetch_remote_manifest(gcloud, bucket, slug)
    if isinstance(manifest, dict):
        m_sha = str(manifest.get("sha256") or "").strip().lower()
        if m_sha:
            return [m_sha]

    prefix = f"gs://{bucket}/staging/{slug}"
    found: list[str] = []
    for name in ("bili_metadata.json", "metadata.json"):
        res = subprocess.run(
            [gcloud, "storage", "cat", f"{prefix}/{name}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0 or not (res.stdout or "").strip():
            continue
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        sha = str(data.get("sha256") or "").strip().lower()
        if sha:
            found.append(sha)
    return found


def check_staged_video(
    gcloud: str,
    bucket: str,
    slug: str,
    *,
    expected_bytes: int,
    expected_sha256: str,
) -> tuple[bool, int | None, dict[str, Any] | None]:
    """Return (matches, remote_size, stage_manifest_dict_or_None).

    When stage_manifest.json exists with a sha256, it is authoritative for
    staging/<slug>/video.mp4 (ignoring stale sidecar metadata from prior exports).
    Otherwise falls back to legacy bili_metadata.json / metadata.json consensus.
    """
    video_uri = f"gs://{bucket}/staging/{slug}/video.mp4"
    existing_size = gcs_object_size(gcloud, video_uri)
    if existing_size is None:
        return False, None, None
    local_sha = str(expected_sha256 or "").strip().lower()
    if existing_size != int(expected_bytes) or not local_sha:
        return False, existing_size, None

    manifest = fetch_remote_manifest(gcloud, bucket, slug)
    if isinstance(manifest, dict):
        m_sha = str(manifest.get("sha256") or "").strip().lower()
        if m_sha:
            return (m_sha == local_sha), existing_size, manifest

    prefix = f"gs://{bucket}/staging/{slug}"
    recorded: list[str] = []
    for name in ("bili_metadata.json", "metadata.json"):
        res = subprocess.run(
            [gcloud, "storage", "cat", f"{prefix}/{name}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0 or not (res.stdout or "").strip():
            continue
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        sha = str(data.get("sha256") or "").strip().lower()
        if sha:
            recorded.append(sha)

    if bool(recorded) and all(item == local_sha for item in recorded):
        return True, existing_size, manifest
    return False, existing_size, manifest


def build_stage_manifest(assets: dict[str, Any]) -> dict[str, Any]:
    slug = assets["slug"]
    return {
        "slug": slug,
        "video_filename": assets["video_path"].name,
        "video_bytes": assets["video_bytes"],
        "sha256": assets["sha256"],
        "gcs_video_object": f"staging/{slug}/video.mp4",
        "gcs_cover_16x9_object": f"staging/{slug}/cover-16x9.jpg" if assets["cover16_path"] else None,
        "gcs_cover_4x3_object": f"staging/{slug}/cover-4x3.jpg" if assets["cover43_path"] else None,
        "gcs_srt_object": f"staging/{slug}/subtitles.srt" if assets["srt_path"] else None,
        "staged_at": datetime.now(timezone.utc).isoformat(),
    }


def stage_episode(
    media_dir: Path,
    *,
    bucket: str,
    gcloud: str,
    force: bool = False,
    dry_run: bool = False,
    skip_todo_check: bool = False,
) -> dict[str, Any]:
    """Upload shared episode artifacts to gs://<bucket>/staging/<slug>/ once."""
    media_dir = Path(media_dir).expanduser().resolve()
    if not dry_run and not skip_todo_check:
        status = todo_list.load(media_dir)
        if status.get("pack-upload") != "done":
            raise SystemExit(
                f"logs/todo.md requires pack-upload: done before staging to GCS "
                f"(current: {status.get('pack-upload', 'missing')}). Run pack_upload.py first."
            )

    assets = resolve_shared_assets(media_dir)
    slug = assets["slug"]
    prefix = f"gs://{bucket}/staging/{slug}"
    video_dst = f"{prefix}/video.mp4"
    manifest = build_stage_manifest(assets)

    reused_video = False
    if not dry_run and not force:
        matched, existing_size, _ = check_staged_video(
            gcloud,
            bucket,
            slug,
            expected_bytes=assets["video_bytes"],
            expected_sha256=assets["sha256"],
        )
        if matched:
            reused_video = True
            print(
                f"[gcs] Reusing existing {video_dst} ({existing_size} bytes, sha256 matches)",
                flush=True,
            )
        elif existing_size is not None:
            print(
                f"[gcs] Re-uploading {video_dst}: remote size/sha256 does not match local video",
                flush=True,
            )

    if not dry_run:
        log_timeline.start(media_dir, "drive-stage")

    try:
        with tempfile.TemporaryDirectory(prefix="gcs-stage-") as tmp:
            manifest_path = Path(tmp) / STAGE_MANIFEST
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            transfers: list[tuple[Path, str]] = []
            if not reused_video:
                transfers.append((assets["video_path"], video_dst))
            if assets["cover16_path"] is not None:
                transfers.append((assets["cover16_path"], f"{prefix}/cover-16x9.jpg"))
            if assets["cover43_path"] is not None:
                transfers.append((assets["cover43_path"], f"{prefix}/cover-4x3.jpg"))
            if assets["srt_path"] is not None:
                transfers.append((assets["srt_path"], f"{prefix}/subtitles.srt"))
            transfers.append((manifest_path, f"{prefix}/{STAGE_MANIFEST}"))

            env = gcs_transfer_env()
            for src, dst in transfers:
                cmd = [gcloud, "storage", "cp", str(src), dst]
                print(f"[gcs] $ {' '.join(cmd)}", flush=True)
                if not dry_run:
                    subprocess.run(cmd, check=True, env=env)
    except Exception as exc:
        if not dry_run:
            log_timeline.fail(media_dir, "drive-stage", note=f"gcs stage failed: {exc}")
        raise

    if not dry_run:
        note = f"gcs {prefix}/" + (" (reused video)" if reused_video else "")
        log_timeline.end(media_dir, "drive-stage", note=note)
        todo_list.mark(media_dir, "drive", "done")

    return {
        "slug": slug,
        "bucket": bucket,
        "prefix": prefix,
        "reused_video": reused_video,
        "manifest": manifest,
    }


def cleanup_staging(
    gcloud: str,
    bucket: str,
    slug: str,
    *,
    dry_run: bool = False,
) -> int:
    prefix = f"gs://{bucket}/staging/{slug}/"
    cmd = [gcloud, "storage", "rm", "-r", prefix]
    print(f"[gcs] $ {' '.join(cmd)}", flush=True)
    if dry_run:
        return 0
    proc = subprocess.run(cmd, check=False)
    return proc.returncode


def cmd_upload(args: argparse.Namespace) -> int:
    media_dir = Path(args.media_dir).expanduser().resolve()
    bucket = resolve_bucket(
        bucket=args.bucket,
        project=args.project,
        yt_config=Path(args.yt_config).expanduser(),
        bili_config=Path(args.bili_config).expanduser(),
    )
    if not bucket:
        raise SystemExit("Missing GCS bucket. Pass --bucket or configure .yt-cloud/.bili-cloud config.json.")
    gcloud = "gcloud" if args.dry_run else find_gcloud()
    res = stage_episode(
        media_dir,
        bucket=bucket,
        gcloud=gcloud,
        force=args.force,
        dry_run=args.dry_run,
    )
    if not args.dry_run:
        status = "reused video" if res["reused_video"] else "uploaded"
        print(f"\nGCS staging ready ({status}): {res['prefix']}/", flush=True)
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    media_dir = Path(args.media_dir).expanduser().resolve()
    bucket = resolve_bucket(
        bucket=args.bucket,
        project=args.project,
        yt_config=Path(args.yt_config).expanduser(),
        bili_config=Path(args.bili_config).expanduser(),
    )
    if not bucket:
        raise SystemExit("Missing GCS bucket. Pass --bucket or configure .yt-cloud/.bili-cloud config.json.")
    assets = resolve_shared_assets(media_dir)
    gcloud = find_gcloud()
    matched, existing_size, manifest = check_staged_video(
        gcloud,
        bucket,
        assets["slug"],
        expected_bytes=assets["video_bytes"],
        expected_sha256=assets["sha256"],
    )
    uri = f"gs://{bucket}/staging/{assets['slug']}/video.mp4"
    if matched:
        has_manifest_sha = isinstance(manifest, dict) and bool(str(manifest.get("sha256") or "").strip())
        src = STAGE_MANIFEST if has_manifest_sha else "platform metadata"
        print(f"OK: {uri} ({existing_size} bytes, sha256={assets['sha256'][:12]}... via {src})")
        return 0
    print(
        f"NOT READY: {uri} (remote_size={existing_size}, expected_bytes={assets['video_bytes']}).\n"
        f"Run: python tools/publish/stage_gcs.py upload --media-dir {media_dir}",
        file=sys.stderr,
    )
    return 1


def cmd_cleanup(args: argparse.Namespace) -> int:
    media_dir = Path(args.media_dir).expanduser().resolve()
    bucket = resolve_bucket(
        bucket=args.bucket,
        project=args.project,
        yt_config=Path(args.yt_config).expanduser(),
        bili_config=Path(args.bili_config).expanduser(),
    )
    if not bucket:
        raise SystemExit("Missing GCS bucket. Pass --bucket or configure .yt-cloud/.bili-cloud config.json.")
    gcloud = "gcloud" if args.dry_run else find_gcloud()
    return cleanup_staging(gcloud, bucket, media_dir.name, dry_run=args.dry_run)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Atomic Step 1: stage shared episode assets to GCS once for YouTube + Bilibili"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--media-dir", required=True, help="~/Movies/running-content/YYYY-MM-DD-slug")
        sp.add_argument("--bucket", default="", help="Override GCS bucket")
        sp.add_argument("--project", default="", help="Fallback GCP project for bucket name")
        sp.add_argument("--yt-config", default=str(YT_CONFIG_PATH))
        sp.add_argument("--bili-config", default=str(BILI_CONFIG_PATH))

    sp_up = sub.add_parser("upload", help="Upload (or reuse) shared episode assets to GCS")
    add_common(sp_up)
    sp_up.add_argument("--force", action="store_true", help="Re-upload video.mp4 even if remote hash matches")
    sp_up.add_argument("--dry-run", action="store_true")
    sp_up.set_defaults(func=cmd_upload)

    sp_ver = sub.add_parser("verify", help="Verify remote GCS staged video matches local upload/")
    add_common(sp_ver)
    sp_ver.set_defaults(func=cmd_verify)

    sp_cln = sub.add_parser("cleanup", help="Delete gs://<bucket>/staging/<slug>/ manually")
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
