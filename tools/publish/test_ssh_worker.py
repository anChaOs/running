#!/usr/bin/env python3
"""Unit tests for resilient aliyun_jp SSH worker, liveness probe, and safe-to-close-lid notice."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

PUBLISH_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PUBLISH_DIR))
sys.path.insert(0, str(PUBLISH_DIR / "cloud_bili"))

import bilibili_cloud as bc  # noqa: E402
import publish_cloud as pc  # noqa: E402
import ssh_worker as sw  # noqa: E402


def _make_fake_sa_info() -> dict[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    return {
        "type": "service_account",
        "client_email": "bili-ssh-uploader@test-proj.iam.gserviceaccount.com",
        "private_key_id": "kid-123",
        "private_key": pem,
        "token_uri": "https://oauth2.googleapis.com/token",
    }


class FakeResponse:
    def __init__(self, status_code: int, body: bytes = b"", *, json_data: dict | None = None) -> None:
        self.status_code = status_code
        self._body = json.dumps(json_data).encode("utf-8") if json_data is not None else body
        self._json = json_data
        self.text = self._body.decode("utf-8", errors="replace")

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def close(self) -> None:
        return None

    def json(self) -> dict:
        if self._json is not None:
            return self._json
        return json.loads(self._body.decode("utf-8"))

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise sw.requests.HTTPError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size: int = 1024) -> list[bytes]:
        return [self._body[i : i + chunk_size] for i in range(0, len(self._body), chunk_size)]


class SshWorkerAuthTests(unittest.TestCase):
    def test_token_provider_signs_jwt_and_refreshes_on_401(self) -> None:
        sa = _make_fake_sa_info()
        tokens = iter(["tok-1", "tok-2"])
        posts: list[dict] = []

        class FakeSess:
            def post(self, url: str, data: dict, timeout: int = 30) -> FakeResponse:
                posts.append({"url": url, "data": data})
                return FakeResponse(200, json_data={"access_token": next(tokens), "expires_in": 3600})

        tp = sw.TokenProvider(sa_info=sa, session=FakeSess())  # type: ignore[arg-type]
        self.assertTrue(tp.can_refresh)
        self.assertEqual(tp.get_token(), "tok-1")
        self.assertEqual(tp.get_token(), "tok-1")
        self.assertEqual(len(posts), 1)
        # Another thread reporting an already-superseded token should not double-refresh.
        self.assertEqual(tp.force_refresh(failed_token="tok-1"), "tok-2")
        self.assertEqual(tp.force_refresh(failed_token="tok-1"), "tok-2")
        self.assertEqual(len(posts), 2)

    def test_load_credentials_prefers_sa_and_always_unlinks_token_file(self) -> None:
        sa = _make_fake_sa_info()
        with tempfile.TemporaryDirectory() as tmp:
            sa_path = Path(tmp) / "gcs-sa.json"
            sa_path.write_text(json.dumps(sa), encoding="utf-8")
            tok_path = Path(tmp) / "tok"
            tok_path.write_text("fallback-tok\n", encoding="utf-8")
            creds = sw.load_credentials(sa_key_file=str(sa_path), token_file=str(tok_path))
            self.assertTrue(creds.can_refresh)
            self.assertFalse(tok_path.exists())

    def test_load_credentials_falls_back_to_token_file_when_sa_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tok_path = Path(tmp) / "tok"
            tok_path.write_text("fallback-tok\n", encoding="utf-8")
            creds = sw.load_credentials(sa_key_file=str(Path(tmp) / "missing.json"), token_file=str(tok_path))
            self.assertFalse(creds.can_refresh)
            self.assertEqual(creds.get_token(), "fallback-tok")
            self.assertFalse(tok_path.exists())


class SshWorkerDownloadTests(unittest.TestCase):
    def test_download_staging_fetches_covers_before_video_and_retries_401_and_ranges(self) -> None:
        video = bytes((i * 31) % 256 for i in range(400_000))
        cover16 = b"cover-16x9-bytes"
        cover43 = b"cover-4x3-bytes"
        slug = "2026-12-24-test"
        meta = {
            "slug": slug,
            "title": "测试",
            "description": "简介",
            "tags": ["跑步"],
            "video_bytes": len(video),
            "sha256": hashlib.sha256(video).hexdigest(),
        }
        objects = {
            f"staging/{slug}/bili_metadata.json": json.dumps(meta).encode("utf-8"),
            f"staging/{slug}/cover-16x9.jpg": cover16,
            f"staging/{slug}/cover-4x3.jpg": cover43,
            f"staging/{slug}/video.mp4": video,
        }

        order: list[str] = []
        fail_once = {"cover16": True, "range0": True}
        valid_token = {"cur": "tok-1"}

        class FakeCreds(sw.TokenProvider):
            def __init__(self) -> None:
                super().__init__(static_token="tok-1")

            @property
            def can_refresh(self) -> bool:
                return True

            def get_token(self) -> str:
                return valid_token["cur"]

            def force_refresh(self, failed_token: str | None = None) -> str | None:
                valid_token["cur"] = "tok-2"
                return "tok-2"

        class FakeGcsSession:
            def request(self, method: str, url: str, headers: dict, **_kw: object) -> FakeResponse:
                return self.get(url, headers=headers)

            def get(self, url: str, headers: dict, **_kw: object) -> FakeResponse:
                # Decode object name from GCS URL
                obj = sw.urllib.parse.unquote(url.split("/o/", 1)[1].split("?", 1)[0])
                order.append(obj.rsplit("/", 1)[-1])
                if obj.endswith("cover-16x9.jpg") and fail_once["cover16"]:
                    fail_once["cover16"] = False
                    return FakeResponse(401)
                data = objects[obj]
                rng = headers.get("Range")
                if rng:
                    lo_s, hi_s = rng.replace("bytes=", "").split("-", 1)
                    lo, hi = int(lo_s), int(hi_s)
                    if lo == 0 and fail_once["range0"]:
                        fail_once["range0"] = False
                        return FakeResponse(503)
                    return FakeResponse(206, data[lo : hi + 1])
                return FakeResponse(200, data)

            def close(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            real_par = sw.gcs_download_file_parallel

            def wrapped_par(creds, bucket, obj_name, dst, *, total_bytes, workers, chunk_bytes, retries):
                return real_par(
                    creds,
                    bucket,
                    obj_name,
                    dst,
                    total_bytes=total_bytes,
                    workers=workers,
                    chunk_bytes=100_000,
                    retries=retries,
                    progress_interval_s=999.0,
                    session_factory=FakeGcsSession,
                )

            with (
                mock.patch.object(sw, "gcs_download_file_parallel", side_effect=wrapped_par),
                mock.patch.object(sw.time, "sleep"),
            ):
                got_meta, vpath, c16, c43 = sw.download_staging(
                    FakeGcsSession(),  # type: ignore[arg-type]
                    FakeCreds(),
                    "bkt",
                    slug,
                    work,
                    dl_workers=4,
                    dl_chunk_mib=1,
                    dl_retries=2,
                )
            self.assertEqual(got_meta["slug"], slug)
            self.assertEqual(vpath.read_bytes(), video)
            self.assertEqual(c16.read_bytes(), cover16)
            self.assertEqual(c43.read_bytes(), cover43)
            # Covers must be requested BEFORE video.mp4.
            self.assertLess(order.index("cover-16x9.jpg"), order.index("video.mp4"))
            self.assertLess(order.index("cover-4x3.jpg"), order.index("video.mp4"))
            # Token was refreshed on 401.
            self.assertEqual(valid_token["cur"], "tok-2")


class BilibiliSshLivenessAndNotifyTests(unittest.TestCase):
    def test_build_ssh_execute_cmd_includes_sa_key_file(self) -> None:
        cmd = bc.build_ssh_execute_cmd(
            ssh_host="aliyun_jp",
            remote_dir="~/bili-uploader",
            slug="2026-12-24-test",
            bucket="bkt",
            line="qn",
            limit=6,
            wait=False,
            keep_staging=True,
            run_id="run-1",
        )
        self.assertEqual(cmd[:2], ["ssh", "aliyun_jp"])
        self.assertIn("--sa-key-file \"$HOME\"/bili-uploader/gcs-sa.json", cmd[2])
        self.assertIn("--token-file /tmp/bili-token-2026-12-24-test-run-1", cmd[2])

    def test_check_ssh_worker_status_parses_running_dead_and_error(self) -> None:
        ok_proc = subprocess.CompletedProcess([], 0, stdout='{"alive": true, "tail": "[progress] 50%"}\n', stderr="")
        with mock.patch.object(bc.subprocess, "run", return_value=ok_proc):
            self.assertEqual(bc.check_ssh_worker_status("aliyun_jp", slug="s1"), ("running", "[progress] 50%"))

        dead_proc = subprocess.CompletedProcess([], 0, stdout='{"alive": false, "tail": "HTTPError: 401"}\n', stderr="")
        with mock.patch.object(bc.subprocess, "run", return_value=dead_proc):
            self.assertEqual(bc.check_ssh_worker_status("aliyun_jp", slug="s1"), ("dead", "HTTPError: 401"))

        err_proc = subprocess.CompletedProcess([], 255, stdout="", stderr="Connection timed out")
        with mock.patch.object(bc.subprocess, "run", return_value=err_proc):
            state, detail = bc.check_ssh_worker_status("aliyun_jp", slug="s1")
            self.assertEqual(state, "unknown")
            self.assertIn("Connection timed out", detail)

    def test_collect_results_fails_fast_when_ssh_worker_dies_without_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            media_dir = Path(tmp) / "2026-12-24-test"
            (media_dir / "logs").mkdir(parents=True)
            bc.write_run_id(media_dir, media_dir.name, "run-1")
            with (
                mock.patch.object(pc.todo_list, "load", return_value={"bilibili": "pending"}),
                mock.patch.object(pc.bc, "fetch_result_once", return_value=("pending", None, "not ready")),
                mock.patch.object(pc.bc, "check_ssh_worker_status", return_value=("dead", "HTTPError: 401")),
                mock.patch.object(pc.log_timeline, "fail") as fail_log,
            ):
                res = pc.collect_results(
                    media_dir,
                    ["bilibili"],
                    gcloud="gcloud",
                    bucket="bkt",
                    yt_cfg={"drive_root": "", "token_file": "/tmp/t", "project": "", "region": "us-west1"},
                    bili_cfg={"runner": "ssh", "ssh_host": "aliyun_jp"},
                    wait=True,
                    poll_interval=1,
                    wait_timeout=1800,
                    ssh_check_interval=0,
                )
            self.assertEqual(res["bilibili"][0], "error")
            self.assertIn("exited without result", res["bilibili"][1])
            self.assertIn("HTTPError: 401", res["bilibili"][1])
            fail_log.assert_called_once()

    def test_collect_results_handles_race_when_worker_writes_result_just_before_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            media_dir = Path(tmp) / "2026-12-24-test"
            (media_dir / "logs").mkdir(parents=True)
            bc.write_run_id(media_dir, media_dir.name, "run-1")
            ok_payload = {
                "slug": media_dir.name,
                "status": "ok",
                "bvid": "BV1race",
                "url": "https://www.bilibili.com/video/BV1race",
                "run_id": "run-1",
                "runner": "ssh",
                "line": "qn",
            }
            with (
                mock.patch.object(pc.todo_list, "load", return_value={"bilibili": "pending"}),
                mock.patch.object(
                    pc.bc,
                    "fetch_result_once",
                    side_effect=[("pending", None, "not ready"), ("ok", ok_payload, ok_payload["url"])],
                ),
                mock.patch.object(pc.bc, "check_ssh_worker_status", return_value=("dead", "Done")),
                mock.patch.object(pc.bc, "record_bilibili_result") as rec,
            ):
                res = pc.collect_results(
                    media_dir,
                    ["bilibili"],
                    gcloud="gcloud",
                    bucket="bkt",
                    yt_cfg={"drive_root": "", "token_file": "/tmp/t", "project": "", "region": "us-west1"},
                    bili_cfg={"runner": "ssh", "ssh_host": "aliyun_jp"},
                    wait=True,
                    poll_interval=1,
                    wait_timeout=1800,
                    ssh_check_interval=0,
                )
            self.assertEqual(res["bilibili"], ("ok", "https://www.bilibili.com/video/BV1race"))
            rec.assert_called_once()

    def test_notify_safe_to_close_lid_calls_osascript_on_darwin(self) -> None:
        with (
            mock.patch.object(pc.sys, "platform", "darwin"),
            mock.patch.object(pc.subprocess, "run") as run_mock,
        ):
            self.assertTrue(pc.notify_safe_to_close_lid("2026-12-24-test", ["youtube", "bilibili"], enabled=True))
            run_mock.assert_called_once()
            self.assertEqual(run_mock.call_args.args[0][0], "osascript")
            self.assertIn("Glass", run_mock.call_args.args[0][2])

        with (
            mock.patch.object(pc.sys, "platform", "darwin"),
            mock.patch.object(pc.subprocess, "run") as run_mock,
        ):
            self.assertFalse(pc.notify_safe_to_close_lid("2026-12-24-test", ["youtube"], enabled=False))
            run_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
