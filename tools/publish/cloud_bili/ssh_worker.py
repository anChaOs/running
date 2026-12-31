#!/usr/bin/env python3
"""Remote SSH worker: download GCS-staged episode via HTTPS and upload to Bilibili.

Designed to run on a Tokyo lightweight server (e.g. aliyun_jp) with zero GCP SDK
installed. Supports two GCS authentication modes:

1. Auto-refreshing minimal-privilege Service Account JSON (--sa-key-file, default
   ~/bili-uploader/gcs-sa.json) using RS256 JWT via `cryptography` + OAuth2 token
   exchange. Automatically refreshes before the 60-minute TTL expires and on 401,
   so slow cross-region transfers never fail due to token expiry.
2. Fallback short-lived OAuth access token via --token-file (immediately unlinked)
   or GCS_ACCESS_TOKEN env var.

Downloads tiny assets (metadata + covers) first, then downloads video.mp4 via
concurrent HTTP Range chunks with per-chunk retry and periodic progress heartbeats.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import json
import os
import shutil
import sys
import threading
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
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
GCS_SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"

CHUNK_BYTES = 8 * 1024 * 1024
DEFAULT_DL_WORKERS = 4
DEFAULT_DL_CHUNK_MIB = 16
DEFAULT_DL_RETRIES = 5
PROGRESS_INTERVAL_S = 30.0
TOKEN_REFRESH_MARGIN_S = 300.0
HTTP_RETRY_STATUSES = {408, 429, 500, 502, 503, 504}


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign_sa_jwt(sa_info: dict[str, Any], *, scope: str = GCS_SCOPE, now: int | None = None) -> str:
    """Build an RS256-signed JWT assertion for Google OAuth2 Service Account token exchange."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    iat = int(time.time()) if now is None else int(now)
    header = {"alg": "RS256", "typ": "JWT"}
    if sa_info.get("private_key_id"):
        header["kid"] = str(sa_info["private_key_id"])
    token_uri = str(sa_info.get("token_uri") or DEFAULT_TOKEN_URI)
    claims = {
        "iss": str(sa_info["client_email"]),
        "scope": scope,
        "aud": token_uri,
        "iat": iat,
        "exp": iat + 3600,
    }
    signing_input = (
        f"{_b64url(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
        f"{_b64url(json.dumps(claims, separators=(',', ':')).encode('utf-8'))}"
    ).encode("ascii")
    private_key = serialization.load_pem_private_key(
        str(sa_info["private_key"]).encode("utf-8"),
        password=None,
    )
    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input.decode('ascii')}.{_b64url(signature)}"


class TokenProvider:
    """Thread-safe GCS OAuth2 bearer token provider with optional SA auto-refresh."""

    def __init__(
        self,
        *,
        sa_info: dict[str, Any] | None = None,
        static_token: str = "",
        session: requests.Session | None = None,
    ) -> None:
        if sa_info is None and not static_token:
            raise RuntimeError("Missing GCS credentials (provide --sa-key-file, --token-file, or GCS_ACCESS_TOKEN)")
        self._sa_info = sa_info
        self._static_token = static_token
        self._session = session or requests.Session()
        self._lock = threading.Lock()
        self._token = static_token
        self._expires_at = float("inf") if sa_info is None else 0.0

    @property
    def can_refresh(self) -> bool:
        return self._sa_info is not None

    def get_token(self) -> str:
        if self._sa_info is None:
            return self._static_token
        with self._lock:
            if self._token and time.monotonic() < (self._expires_at - TOKEN_REFRESH_MARGIN_S):
                return self._token
            return self._refresh_locked()

    def force_refresh(self, failed_token: str | None = None) -> str | None:
        if self._sa_info is None:
            return None
        with self._lock:
            # Another thread may already have refreshed past `failed_token`.
            if failed_token and self._token and self._token != failed_token:
                return self._token
            return self._refresh_locked()

    def _refresh_locked(self) -> str:
        assert self._sa_info is not None
        assertion = sign_sa_jwt(self._sa_info)
        token_uri = str(self._sa_info.get("token_uri") or DEFAULT_TOKEN_URI)
        resp = self._session.post(
            token_uri,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
            timeout=30,
        )
        resp.raise_for_status()
        payload = resp.json()
        access_token = str(payload.get("access_token") or "").strip()
        if not access_token:
            raise RuntimeError("OAuth2 token endpoint returned empty access_token")
        expires_in = float(payload.get("expires_in") or 3600)
        self._token = access_token
        self._expires_at = time.monotonic() + expires_in
        log(f"Refreshed GCS access token via SA (ttl={int(expires_in)}s)")
        return access_token


def _resolve_token_provider(token_or_provider: TokenProvider | str) -> TokenProvider:
    if isinstance(token_or_provider, TokenProvider):
        return token_or_provider
    return TokenProvider(static_token=str(token_or_provider))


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
        except FileNotFoundError:
            token = ""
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


def load_credentials(
    *,
    sa_key_file: str | None,
    token_file: str | None,
    session: requests.Session | None = None,
) -> TokenProvider:
    """Prefer auto-refreshing SA JSON key when present; always unlink --token-file."""
    static_token = ""
    if token_file:
        path = Path(token_file)
        try:
            static_token = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            static_token = ""
        finally:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
    if not static_token:
        static_token = os.environ.get("GCS_ACCESS_TOKEN", "").strip()

    if sa_key_file:
        sa_path = Path(sa_key_file).expanduser()
        if sa_path.is_file():
            sa_info = json.loads(sa_path.read_text(encoding="utf-8"))
            if not sa_info.get("client_email") or not sa_info.get("private_key"):
                raise RuntimeError(f"Invalid Service Account JSON: {sa_path}")
            log(f"Using auto-refreshing GCS Service Account: {sa_info['client_email']}")
            return TokenProvider(sa_info=sa_info, session=session)

    if static_token:
        return TokenProvider(static_token=static_token, session=session)
    raise RuntimeError("Missing GCS credentials (provide --sa-key-file, --token-file, or GCS_ACCESS_TOKEN)")


def _gcs_object_url(bucket: str, obj_name: str, *, alt_media: bool = False) -> str:
    encoded = urllib.parse.quote(obj_name, safe="")
    url = f"{GCS_DOWNLOAD_BASE}/{urllib.parse.quote(bucket, safe='')}/o/{encoded}"
    return f"{url}?alt=media" if alt_media else url


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _request_with_auth_retry(
    session: requests.Session,
    method: str,
    url: str,
    creds: TokenProvider,
    *,
    retries: int = 3,
    extra_headers: dict[str, str] | None = None,
    **kwargs: Any,
) -> requests.Response:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        token = creds.get_token()
        headers = _auth_headers(token)
        if extra_headers:
            headers.update(extra_headers)
        try:
            resp = session.request(method, url, headers=headers, **kwargs)
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(min(2.0 ** attempt, 15.0))
                continue
            raise
        if resp.status_code == 401 and creds.can_refresh and attempt < retries:
            resp.close()
            creds.force_refresh(failed_token=token)
            continue
        if resp.status_code in HTTP_RETRY_STATUSES and attempt < retries:
            resp.close()
            time.sleep(min(2.0 ** attempt, 15.0))
            continue
        return resp
    assert last_exc is not None
    raise last_exc


def gcs_download_text(
    session: requests.Session,
    token: TokenProvider | str,
    bucket: str,
    obj_name: str,
) -> str:
    creds = _resolve_token_provider(token)
    url = _gcs_object_url(bucket, obj_name, alt_media=True)
    resp = _request_with_auth_retry(session, "GET", url, creds, timeout=60)
    if resp.status_code == 404:
        raise FileNotFoundError(f"gs://{bucket}/{obj_name} not found")
    resp.raise_for_status()
    return resp.text


def gcs_download_file(
    session: requests.Session,
    token: TokenProvider | str,
    bucket: str,
    obj_name: str,
    dst: Path,
) -> None:
    creds = _resolve_token_provider(token)
    url = _gcs_object_url(bucket, obj_name, alt_media=True)
    with _request_with_auth_retry(session, "GET", url, creds, stream=True, timeout=(30, 300)) as resp:
        if resp.status_code == 404:
            raise FileNotFoundError(f"gs://{bucket}/{obj_name} not found")
        resp.raise_for_status()
        with dst.open("wb") as handle:
            for chunk in resp.iter_content(chunk_size=CHUNK_BYTES):
                if chunk:
                    handle.write(chunk)


def gcs_download_file_parallel(
    creds: TokenProvider,
    bucket: str,
    obj_name: str,
    dst: Path,
    *,
    total_bytes: int,
    workers: int = DEFAULT_DL_WORKERS,
    chunk_bytes: int = DEFAULT_DL_CHUNK_MIB * 1024 * 1024,
    retries: int = DEFAULT_DL_RETRIES,
    progress_interval_s: float = PROGRESS_INTERVAL_S,
    session_factory: Any = requests.Session,
) -> None:
    """Download a large GCS object via concurrent HTTP Range chunks with per-chunk retry."""
    if total_bytes <= 0 or workers <= 1 or total_bytes <= chunk_bytes:
        sess = session_factory()
        try:
            gcs_download_file(sess, creds, bucket, obj_name, dst)
        finally:
            sess.close()
        return

    ranges: list[tuple[int, int]] = []
    offset = 0
    while offset < total_bytes:
        end = min(offset + chunk_bytes - 1, total_bytes - 1)
        ranges.append((offset, end))
        offset = end + 1

    # Pre-create output file at exact target size so parallel os.pwrite calls are safe.
    fd = os.open(str(dst), os.O_CREAT | os.O_RDWR | os.O_TRUNC, 0o600)
    os.ftruncate(fd, total_bytes)

    url = _gcs_object_url(bucket, obj_name, alt_media=True)
    lock = threading.Lock()
    done_bytes = 0
    last_log_t = time.monotonic()
    last_log_bytes = 0
    t_start = last_log_t
    local_state = threading.local()
    created_sessions: list[requests.Session] = []

    def _thread_session() -> requests.Session:
        sess = getattr(local_state, "session", None)
        if sess is None:
            sess = session_factory()
            local_state.session = sess
            with lock:
                created_sessions.append(sess)
        return sess

    def _download_range(start: int, end: int) -> int:
        nonlocal done_bytes, last_log_t, last_log_bytes
        expected_len = end - start + 1
        sess = _thread_session()
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            token = creds.get_token()
            headers = _auth_headers(token)
            headers["Range"] = f"bytes={start}-{end}"
            try:
                with sess.get(url, headers=headers, stream=True, timeout=(30, 120)) as resp:
                    if resp.status_code == 401 and creds.can_refresh and attempt < retries:
                        creds.force_refresh(failed_token=token)
                        continue
                    if resp.status_code in HTTP_RETRY_STATUSES and attempt < retries:
                        time.sleep(min(2.0 ** attempt, 20.0))
                        continue
                    if resp.status_code == 404:
                        raise FileNotFoundError(f"gs://{bucket}/{obj_name} not found")
                    if resp.status_code not in (200, 206):
                        resp.raise_for_status()
                    pos = start
                    written = 0
                    for piece in resp.iter_content(chunk_size=1024 * 1024):
                        if not piece:
                            continue
                        # Guard against servers returning full 200 instead of 206.
                        if resp.status_code == 200 and start > 0:
                            raise RuntimeError("GCS ignored Range header (returned HTTP 200)")
                        os.pwrite(fd, piece, pos)
                        pos += len(piece)
                        written += len(piece)
                    if written != expected_len:
                        raise IOError(
                            f"Short range read for bytes={start}-{end}: got {written}, expected {expected_len}"
                        )
                    with lock:
                        done_bytes += written
                        now = time.monotonic()
                        if now - last_log_t >= progress_interval_s and done_bytes < total_bytes:
                            pct = done_bytes * 100.0 / total_bytes
                            avg_mib = (done_bytes / (1024 * 1024)) / max(now - t_start, 0.001)
                            cur_mib = ((done_bytes - last_log_bytes) / (1024 * 1024)) / max(now - last_log_t, 0.001)
                            log(
                                f"[progress] {dst.name} {pct:.1f}% "
                                f"({done_bytes / (1024 * 1024):.1f}/{total_bytes / (1024 * 1024):.1f} MiB) "
                                f"avg={avg_mib:.1f} MiB/s cur={cur_mib:.1f} MiB/s"
                            )
                            last_log_t = now
                            last_log_bytes = done_bytes
                    return written
            except (requests.RequestException, IOError) as exc:
                last_exc = exc
                if attempt < retries:
                    wait_s = min(2.0 ** attempt, 20.0)
                    log(
                        f"[retry] {dst.name} range {start}-{end} attempt {attempt + 1}/{retries} "
                        f"failed ({exc}); retrying in {wait_s:.0f}s"
                    )
                    time.sleep(wait_s)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(ranges))) as pool:
            futs = [pool.submit(_download_range, s, e) for s, e in ranges]
            for fut in concurrent.futures.as_completed(futs):
                fut.result()
    finally:
        os.close(fd)
        for sess in created_sessions:
            try:
                sess.close()
            except Exception:
                pass


def gcs_object_exists(
    session: requests.Session,
    token: TokenProvider | str,
    bucket: str,
    obj_name: str,
) -> bool:
    creds = _resolve_token_provider(token)
    url = _gcs_object_url(bucket, obj_name, alt_media=False)
    resp = _request_with_auth_retry(session, "GET", url, creds, timeout=30)
    if resp.status_code == 404:
        return False
    resp.raise_for_status()
    return True


def gcs_upload_json(
    session: requests.Session,
    token: TokenProvider | str,
    bucket: str,
    obj_name: str,
    payload: dict[str, Any],
) -> None:
    creds = _resolve_token_provider(token)
    params = urllib.parse.urlencode({"uploadType": "media", "name": obj_name})
    url = f"{GCS_UPLOAD_BASE}/{urllib.parse.quote(bucket, safe='')}/o?{params}"
    body = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    resp = _request_with_auth_retry(
        session,
        "POST",
        url,
        creds,
        extra_headers={"Content-Type": "application/json; charset=utf-8"},
        data=body,
        timeout=60,
    )
    resp.raise_for_status()


def gcs_cleanup_staging(
    session: requests.Session,
    token: TokenProvider | str,
    bucket: str,
    slug: str,
) -> None:
    """Delete staging/<slug>/ unless YouTube's metadata.json is still present."""
    creds = _resolve_token_provider(token)
    prefix = f"staging/{slug}/"
    if gcs_object_exists(session, creds, bucket, f"{prefix}metadata.json"):
        log(f"Keeping gs://{bucket}/{prefix} because metadata.json is present")
        return
    list_url = (
        f"{GCS_DOWNLOAD_BASE}/{urllib.parse.quote(bucket, safe='')}/o?"
        + urllib.parse.urlencode({"prefix": prefix})
    )
    resp = _request_with_auth_retry(session, "GET", list_url, creds, timeout=60)
    resp.raise_for_status()
    for item in resp.json().get("items") or []:
        name = item.get("name")
        if not name:
            continue
        log(f"Deleting staging object gs://{bucket}/{name}")
        del_resp = _request_with_auth_retry(
            session,
            "DELETE",
            _gcs_object_url(bucket, name, alt_media=False),
            creds,
            timeout=60,
        )
        if del_resp.status_code != 404:
            del_resp.raise_for_status()


def download_staging(
    session: requests.Session,
    token: TokenProvider | str,
    bucket: str,
    slug: str,
    work_dir: Path,
    *,
    dl_workers: int = DEFAULT_DL_WORKERS,
    dl_chunk_mib: int = DEFAULT_DL_CHUNK_MIB,
    dl_retries: int = DEFAULT_DL_RETRIES,
) -> tuple[dict[str, Any], Path, Path, Path]:
    """Download staged episode (small covers first, then parallel video) and verify SHA-256."""
    creds = _resolve_token_provider(token)
    prefix = f"staging/{slug}/"
    meta = json.loads(gcs_download_text(session, creds, bucket, f"{prefix}bili_metadata.json"))

    video_path = work_dir / "video.mp4"
    cover16_path = work_dir / "cover-16x9.jpg"
    cover43_path = work_dir / "cover-4x3.jpg"

    # Fetch tiny covers BEFORE the multi-GB video so auth/network issues fail fast.
    for obj_name, dst in (
        (f"{prefix}cover-16x9.jpg", cover16_path),
        (f"{prefix}cover-4x3.jpg", cover43_path),
    ):
        t0 = time.monotonic()
        log(f"Downloading gs://{bucket}/{obj_name} -> {dst.name}")
        gcs_download_file(session, creds, bucket, obj_name, dst)
        size_mib = dst.stat().st_size / (1024 * 1024)
        dt = max(time.monotonic() - t0, 0.001)
        log(f"Downloaded {dst.name} ({size_mib:.1f} MiB in {dt:.1f}s, {size_mib / dt:.1f} MiB/s)")

    expected_bytes = meta.get("video_bytes")
    video_obj = f"{prefix}video.mp4"
    t0 = time.monotonic()
    if expected_bytes is not None and int(expected_bytes) > 0 and dl_workers > 1:
        log(
            f"Downloading gs://{bucket}/{video_obj} -> {video_path.name} "
            f"({int(expected_bytes) / (1024 * 1024):.1f} MiB, workers={dl_workers}, chunk={dl_chunk_mib} MiB)"
        )
        gcs_download_file_parallel(
            creds,
            bucket,
            video_obj,
            video_path,
            total_bytes=int(expected_bytes),
            workers=dl_workers,
            chunk_bytes=max(1, dl_chunk_mib) * 1024 * 1024,
            retries=dl_retries,
        )
    else:
        log(f"Downloading gs://{bucket}/{video_obj} -> {video_path.name}")
        gcs_download_file(session, creds, bucket, video_obj, video_path)
    size_mib = video_path.stat().st_size / (1024 * 1024)
    dt = max(time.monotonic() - t0, 0.001)
    log(f"Downloaded {video_path.name} ({size_mib:.1f} MiB in {dt:.1f}s, {size_mib / dt:.1f} MiB/s)")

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


def _pid_file_path(slug: str) -> Path:
    return Path(f"/tmp/bili-upload-{slug}.pid")


def _write_pid_file(slug: str, run_id: str) -> Path:
    path = _pid_file_path(slug)
    payload = {
        "pid": os.getpid(),
        "slug": slug,
        "run_id": run_id,
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Remote SSH worker for Bilibili dual-cover upload")
    ap.add_argument("--slug", required=True)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--cookie-file", default=str(Path("~/bili-uploader/cookies.json").expanduser()))
    ap.add_argument("--sa-key-file", default=str(Path("~/bili-uploader/gcs-sa.json").expanduser()))
    ap.add_argument("--token-file", default=None)
    ap.add_argument("--line", default="qn")
    ap.add_argument("--limit", type=int, default=6)
    ap.add_argument("--dl-workers", type=int, default=DEFAULT_DL_WORKERS)
    ap.add_argument("--dl-chunk-mib", type=int, default=DEFAULT_DL_CHUNK_MIB)
    ap.add_argument("--retries", type=int, default=bu.DEFAULT_RETRIES)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--keep-staging", action=argparse.BooleanOptionalAction, default=True)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.limit < 1:
        raise SystemExit(f"--limit must be >= 1, got {args.limit}")
    if args.retries < 0:
        raise SystemExit(f"--retries must be >= 0, got {args.retries}")
    if args.dl_workers < 1:
        raise SystemExit(f"--dl-workers must be >= 1, got {args.dl_workers}")

    t0 = time.monotonic()
    gcs_session = requests.Session()
    creds = load_credentials(
        sa_key_file=args.sa_key_file,
        token_file=args.token_file,
        session=gcs_session,
    )
    work_dir = Path("/tmp/bili_work") / args.slug
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    run_id = args.run_id
    pid_path = _write_pid_file(args.slug, run_id)

    try:
        cookies = bu.load_cookies(Path(args.cookie_file))
        meta, video_path, cover16_path, cover43_path = download_staging(
            gcs_session,
            creds,
            args.bucket,
            args.slug,
            work_dir,
            dl_workers=args.dl_workers,
            dl_chunk_mib=args.dl_chunk_mib,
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
        gcs_upload_json(gcs_session, creds, args.bucket, f"results/{args.slug}-bili.json", result_payload)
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
            gcs_upload_json(gcs_session, creds, args.bucket, f"results/{args.slug}-bili.json", error_payload)
        except Exception as write_exc:
            log(f"Failed to write error result: {write_exc}")
        raise
    finally:
        try:
            pid_path.unlink()
        except FileNotFoundError:
            pass
        shutil.rmtree(work_dir, ignore_errors=True)
        gcs_session.close()

    if not args.keep_staging:
        cleanup_session = requests.Session()
        try:
            gcs_cleanup_staging(cleanup_session, creds, args.bucket, args.slug)
        finally:
            cleanup_session.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
