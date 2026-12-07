#!/usr/bin/env python3
"""Remote SSH worker: download GCS-staged episode via HTTPS and upload to Bilibili.

Designed to run on a Tokyo lightweight server (e.g. aliyun_jp) with zero GCP SDK
or permanent GCP credentials installed. Receives a short-lived OAuth access token
via --token-file (immediately unlinked after reading) or GCS_ACCESS_TOKEN env var.

Uses GCS JSON API directly over HTTPS (streaming 8 MiB chunks) and reuses
sibling bilibili_upload.py for dual-cover Bilibili UPOS upload (default line: qn).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bilibili_upload as bu  # noqa: E402

GCS_DOWNLOAD_BASE = "https://storage.googleapis.com/storage/v1/b"
GCS_UPLOAD_BASE = "https://storage.googleapis.com/upload/storage/v1/b"
CHUNK_BYTES = 8 * 1024 * 1024


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK_BYTES), b""):
            digest.update(block)
    return digest.hexdigest()


def load_access_token(token_file: str | None) -> str:
    """Read GCS OAuth access token from --token-file (and unlink it) or env."""
    if token_file:
        path = Path(token_file)
        try:
            token = path.read_text(encoding="utf-8").strip()
        finally:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        if token:
            return token
    token = os.environ.get("GCS_ACCESS_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing GCS access token (pass --token-file or GCS_ACCESS_TOKEN)")
    return token


def _gcs_object_url(bucket: str, obj_name: str, *, alt_media: bool = False) -> str:
    encoded = urllib.parse.quote(obj_name, safe="")
    url = f"{GCS_DOWNLOAD_BASE}/{urllib.parse.quote(bucket, safe='')}/o/{encoded}"
    return f"{url}?alt=media" if alt_media else url


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def gcs_download_text(session: requests.Session, token: str, bucket: str, obj_name: str) -> str:
    url = _gcs_object_url(bucket, obj_name, alt_media=True)
    resp = session.get(url, headers=_auth_headers(token), timeout=60)
    if resp.status_code == 404:
        raise FileNotFoundError(f"gs://{bucket}/{obj_name} not found")
    resp.raise_for_status()
    return resp.text


def gcs_download_file(
    session: requests.Session, token: str, bucket: str, obj_name: str, dst: Path
) -> None:
    url = _gcs_object_url(bucket, obj_name, alt_media=True)
    with session.get(url, headers=_auth_headers(token), stream=True, timeout=(30, 300)) as resp:
        if resp.status_code == 404:
            raise FileNotFoundError(f"gs://{bucket}/{obj_name} not found")
        resp.raise_for_status()
        with dst.open("wb") as handle:
            for chunk in resp.iter_content(chunk_size=CHUNK_BYTES):
                if chunk:
                    handle.write(chunk)


def gcs_object_exists(session: requests.Session, token: str, bucket: str, obj_name: str) -> bool:
    url = _gcs_object_url(bucket, obj_name, alt_media=False)
    resp = session.get(url, headers=_auth_headers(token), timeout=30)
    if resp.status_code == 404:
        return False
    resp.raise_for_status()
    return True


def gcs_upload_json(
    session: requests.Session, token: str, bucket: str, obj_name: str, payload: dict[str, Any]
) -> None:
    params = urllib.parse.urlencode({"uploadType": "media", "name": obj_name})
    url = f"{GCS_UPLOAD_BASE}/{urllib.parse.quote(bucket, safe='')}/o?{params}"
    body = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    headers = {
        **_auth_headers(token),
        "Content-Type": "application/json; charset=utf-8",
    }
    resp = session.post(url, headers=headers, data=body, timeout=60)
    resp.raise_for_status()


def gcs_cleanup_staging(session: requests.Session, token: str, bucket: str, slug: str) -> None:
    """Delete staging/<slug>/ unless YouTube's metadata.json is still present."""
    prefix = f"staging/{slug}/"
    if gcs_object_exists(session, token, bucket, f"{prefix}metadata.json"):
        log(f"Keeping gs://{bucket}/{prefix} because metadata.json is present")
        return
    list_url = (
        f"{GCS_DOWNLOAD_BASE}/{urllib.parse.quote(bucket, safe='')}/o?"
        + urllib.parse.urlencode({"prefix": prefix})
    )
    resp = session.get(list_url, headers=_auth_headers(token), timeout=60)
    resp.raise_for_status()
    for item in resp.json().get("items") or []:
        name = item.get("name")
        if not name:
            continue
        log(f"Deleting staging object gs://{bucket}/{name}")
        del_resp = session.delete(
            _gcs_object_url(bucket, name, alt_media=False),
            headers=_auth_headers(token),
            timeout=60,
        )
        if del_resp.status_code != 404:
            del_resp.raise_for_status()


def download_staging(
    session: requests.Session,
    token: str,
    bucket: str,
    slug: str,
    work_dir: Path,
) -> tuple[dict[str, Any], Path, Path, Path]:
    """Download staged episode to fixed local filenames and verify size + SHA-256."""
    prefix = f"staging/{slug}/"
    meta = json.loads(gcs_download_text(session, token, bucket, f"{prefix}bili_metadata.json"))

    video_path = work_dir / "video.mp4"
    cover16_path = work_dir / "cover-16x9.jpg"
    cover43_path = work_dir / "cover-4x3.jpg"
    downloads = [
        (f"{prefix}video.mp4", video_path),
        (f"{prefix}cover-16x9.jpg", cover16_path),
        (f"{prefix}cover-4x3.jpg", cover43_path),
    ]
    for obj_name, dst in downloads:
        t0 = time.monotonic()
        log(f"Downloading gs://{bucket}/{obj_name} -> {dst.name}")
        gcs_download_file(session, token, bucket, obj_name, dst)
        size_mib = dst.stat().st_size / (1024 * 1024)
        dt = max(time.monotonic() - t0, 0.001)
        log(f"Downloaded {dst.name} ({size_mib:.1f} MiB in {dt:.1f}s, {size_mib / dt:.1f} MiB/s)")

    expected_bytes = meta.get("video_bytes")
    if expected_bytes is not None and video_path.stat().st_size != int(expected_bytes):
        raise RuntimeError(
            f"Video size mismatch: got {video_path.stat().st_size}, expected {expected_bytes}"
        )
    expected_sha = str(meta.get("sha256") or "").strip().lower()
    if not expected_sha:
        raise RuntimeError("bili_metadata.json missing sha256")
    actual_sha = file_sha256(video_path)
    if actual_sha != expected_sha:
        raise RuntimeError(f"SHA-256 mismatch: expected {expected_sha}, got {actual_sha}")
    log(f"SHA-256 verified: {actual_sha[:16]}...")
    return meta, video_path, cover16_path, cover43_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Remote SSH worker for Bilibili dual-cover upload")
    ap.add_argument("--slug", required=True)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--cookie-file", default=str(Path("~/bili-uploader/cookies.json").expanduser()))
    ap.add_argument("--token-file", default=None)
    ap.add_argument("--line", default="qn")
    ap.add_argument("--limit", type=int, default=6)
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--keep-staging", action=argparse.BooleanOptionalAction, default=True)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.limit < 1:
        raise SystemExit(f"--limit must be >= 1, got {args.limit}")
    if args.retries < 0:
        raise SystemExit(f"--retries must be >= 0, got {args.retries}")

    t0 = time.monotonic()
    token = load_access_token(args.token_file)
    work_dir = Path("/tmp/bili_work") / args.slug
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    run_id = args.run_id
    gcs_session = requests.Session()

    try:
        cookies = bu.load_cookies(Path(args.cookie_file))
        meta, video_path, cover16_path, cover43_path = download_staging(
            gcs_session, token, args.bucket, args.slug, work_dir
        )
        if meta.get("run_id"):
            run_id = str(meta["run_id"])

        ready = bu.EpisodeUpload(
            media_dir=work_dir,
            episode_dir=work_dir,
            title=str(meta["title"]),
            description=str(meta["description"]),
            tags=[str(tag) for tag in meta.get("tags") or []],
            video=video_path,
            cover_16x9=cover16_path,
            cover_4x3=cover43_path,
            cookies=cookies,
            pack_state="done",
        )
        bili_session = requests.Session()
        try:
            res = bu.upload_episode(
                ready,
                line=args.line,
                limit=args.limit,
                retries=args.retries,
                session=bili_session,
                tid=int(meta.get("tid", bu.TID)),
                copyright=int(meta.get("copyright", bu.COPYRIGHT)),
            )
        finally:
            bili_session.close()

        elapsed_s = round(time.monotonic() - t0, 1)
        result_payload = {
            "slug": args.slug,
            "status": "ok",
            "bvid": res["bvid"],
            "aid": res.get("aid"),
            "url": res["url"],
            "title": meta["title"],
            "line": args.line,
            "runner": "ssh",
            "run_id": run_id,
            "elapsed_s": elapsed_s,
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }
        gcs_upload_json(gcs_session, token, args.bucket, f"results/{args.slug}-bili.json", result_payload)
        log(f"Done: {res['url']} in {elapsed_s}s (line={args.line}, runner=ssh)")
    except Exception as exc:
        error_payload = {
            "slug": args.slug,
            "status": "error",
            "error": str(exc),
            "line": args.line,
            "runner": "ssh",
            "run_id": run_id,
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            gcs_upload_json(gcs_session, token, args.bucket, f"results/{args.slug}-bili.json", error_payload)
        except Exception as write_exc:
            log(f"Failed to write error result: {write_exc}")
        raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        gcs_session.close()

    if not args.keep_staging:
        cleanup_session = requests.Session()
        try:
            gcs_cleanup_staging(cleanup_session, token, args.bucket, args.slug)
        finally:
            cleanup_session.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
