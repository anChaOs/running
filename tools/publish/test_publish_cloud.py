#!/usr/bin/env python3
"""Unit tests for stage_gcs.py, decoupled YT/Bili uploaders, and publish_cloud.py orchestrator."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1]
PUB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))
sys.path.insert(0, str(PUB_DIR))

import bilibili_cloud as bc  # noqa: E402
import bilibili_upload as bu  # noqa: E402
import log_timeline  # noqa: E402
import publish_cloud as pc  # noqa: E402
import stage_gcs  # noqa: E402
import todo_list  # noqa: E402
import youtube_cloud as yt  # noqa: E402

PLAN_BOTH = """\
# 测试计划

## 标题

> 发这个：冬训间歇测试视频

## 简介

### B 站

个人视频制作来自：https://github.com/anChaOs/running

B 站简介内容。

### YouTube

个人视频制作来自：github.com/anChaOs/running

YouTube 简介内容。

## 标签

B 站：

```text
#跑步 #马拉松 #破三 #冬训 #间歇跑
```

YouTube 标签：

```text
跑步, 马拉松, 破三, 冬训, 间歇跑
```
"""

PREREQ_PACK = (
    "ingest",
    "edl",
    "hud-record",
    "layout",
    "preview",
    "final-export",
    "final-qc",
    "pack-upload",
)


def _write_todo(media: Path, **extra: str) -> None:
    base = {step: "done" for step in PREREQ_PACK}
    base.update(extra)
    (media / "logs").mkdir(parents=True, exist_ok=True)
    (media / "logs" / "todo.md").write_text(
        todo_list.render(todo_list.TodoStatus(base)),
        encoding="utf-8",
    )


def _make_episode(
    root: Path,
    *,
    slug: str = "2026-12-16-sub3-test",
    plan: str = PLAN_BOTH,
    video_bytes: bytes = b"fake-video-payload-12345",
    include_srt: bool = True,
    include_4x3: bool = True,
) -> tuple[Path, Path, str]:
    media = root / slug
    ep = root / "episodes" / slug
    upload = media / "upload"
    upload.mkdir(parents=True)
    ep.mkdir(parents=True)
    mp4 = upload / "冬训间歇测试视频.mp4"
    mp4.write_bytes(video_bytes)
    (upload / stage_gcs.COVER_16X9).write_bytes(b"jpg16")
    if include_4x3:
        (upload / stage_gcs.COVER_4X3).write_bytes(b"jpg43")
    if include_srt:
        (upload / stage_gcs.SUBTITLES_SRT).write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nhello\n",
            encoding="utf-8",
        )
    (ep / "plan.md").write_text(plan, encoding="utf-8")
    sha = hashlib.sha256(video_bytes).hexdigest()
    _write_todo(media)
    (media / "logs" / "pack-sha256.txt").write_text(f"{sha}  {mp4.name}\n", encoding="utf-8")
    return media, ep, sha


class FakeGcsStore:
    """In-memory mock for `gcloud storage ls/cat/cp/rm` calls."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.copied: list[str] = []
        self.removed: list[str] = []
        self._lock = threading.Lock()

    def run(self, cmd: list[str], **kwargs):
        if len(cmd) >= 3 and cmd[1] == "storage":
            sub = cmd[2]
            if sub == "cp":
                src, dst = Path(cmd[3]), cmd[4]
                data = src.read_bytes()
                with self._lock:
                    self.objects[dst] = data
                    self.copied.append(dst)
                return mock.Mock(returncode=0, stdout="", stderr="")
            if sub == "ls" and len(cmd) >= 5 and cmd[3] == "-l":
                uri = cmd[4]
                with self._lock:
                    data = self.objects.get(uri)
                if data is None:
                    return mock.Mock(returncode=1, stdout="", stderr="not found")
                return mock.Mock(returncode=0, stdout=f"{len(data)}  2026-12-16T00:00:00Z  {uri}\n", stderr="")
            if sub == "cat":
                uri = cmd[3]
                with self._lock:
                    data = self.objects.get(uri)
                if data is None:
                    return mock.Mock(returncode=1, stdout="", stderr="not found")
                return mock.Mock(returncode=0, stdout=data.decode("utf-8"), stderr="")
            if sub == "rm":
                prefix = cmd[-1]
                with self._lock:
                    for key in [k for k in self.objects if k.startswith(prefix)]:
                        del self.objects[key]
                    self.removed.append(prefix)
                return mock.Mock(returncode=0, stdout="", stderr="")
        return mock.Mock(returncode=0, stdout="", stderr="")


class StageGcsTests(unittest.TestCase):
    def test_stage_episode_uploads_once_then_reuses_video(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, _ep, sha = _make_episode(Path(td))
            store = FakeGcsStore()
            with mock.patch.object(stage_gcs.subprocess, "run", side_effect=store.run):
                res1 = stage_gcs.stage_episode(media, bucket="bkt", gcloud="gcloud")
                self.assertFalse(res1["reused_video"])
                self.assertEqual(todo_list.load(media)["drive"], "done")
                self.assertIn(f"gs://bkt/staging/{media.name}/video.mp4", store.copied)
                self.assertIn(f"gs://bkt/staging/{media.name}/cover-16x9.jpg", store.copied)
                self.assertIn(f"gs://bkt/staging/{media.name}/cover-4x3.jpg", store.copied)
                self.assertIn(f"gs://bkt/staging/{media.name}/subtitles.srt", store.copied)
                self.assertIn(f"gs://bkt/staging/{media.name}/stage_manifest.json", store.copied)

                # Second run should reuse video.mp4 without re-uploading it
                store.copied.clear()
                res2 = stage_gcs.stage_episode(media, bucket="bkt", gcloud="gcloud")
                self.assertTrue(res2["reused_video"])
                self.assertNotIn(f"gs://bkt/staging/{media.name}/video.mp4", store.copied)

                # --force should re-upload video.mp4
                store.copied.clear()
                res3 = stage_gcs.stage_episode(media, bucket="bkt", gcloud="gcloud", force=True)
                self.assertFalse(res3["reused_video"])
                self.assertIn(f"gs://bkt/staging/{media.name}/video.mp4", store.copied)

                # verify succeeds
                matched, size, manifest = stage_gcs.check_staged_video(
                    "gcloud", "bkt", media.name,
                    expected_bytes=len(b"fake-video-payload-12345"),
                    expected_sha256=sha,
                )
                self.assertTrue(matched)
                self.assertEqual(size, len(b"fake-video-payload-12345"))
                self.assertIsNotNone(manifest)

    def test_verify_and_cleanup_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, _ep, _sha = _make_episode(Path(td))
            store = FakeGcsStore()
            with (
                mock.patch.object(stage_gcs, "find_gcloud", return_value="gcloud"),
                mock.patch.object(stage_gcs.subprocess, "run", side_effect=store.run),
            ):
                rc_missing = stage_gcs.main(["verify", "--media-dir", str(media), "--bucket", "bkt"])
                self.assertEqual(rc_missing, 1)

                rc_up = stage_gcs.main(["upload", "--media-dir", str(media), "--bucket", "bkt"])
                self.assertEqual(rc_up, 0)

                rc_ok = stage_gcs.main(["verify", "--media-dir", str(media), "--bucket", "bkt"])
                self.assertEqual(rc_ok, 0)

                rc_cln = stage_gcs.main(["cleanup", "--media-dir", str(media), "--bucket", "bkt"])
                self.assertEqual(rc_cln, 0)
                self.assertEqual(store.removed, [f"gs://bkt/staging/{media.name}/"])


class DecoupledPlatformUploadTests(unittest.TestCase):
    def test_youtube_and_bilibili_only_write_own_metadata_when_stage_manifest_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, ep, _sha = _make_episode(Path(td))
            store = FakeGcsStore()
            with (
                mock.patch.object(stage_gcs.subprocess, "run", side_effect=store.run),
                mock.patch.object(yt.subprocess, "run", side_effect=store.run),
                mock.patch.object(bc.subprocess, "run", side_effect=store.run),
                mock.patch.object(bc, "gcs_object_size", side_effect=lambda g, u: stage_gcs.gcs_object_size(g, u)),
            ):
                stage_gcs.stage_episode(media, bucket="bkt", gcloud="gcloud")
                store.copied.clear()

                yt_meta, vpath, c16, srt = yt.build_metadata(media, ep)
                reused_yt = yt.stage_to_gcs(
                    "gcloud", "bkt", media.name, yt_meta, vpath, c16, srt,
                    dry_run=False, require_staged=True,
                )
                self.assertTrue(reused_yt)
                self.assertEqual(store.copied, [f"gs://bkt/staging/{media.name}/metadata.json"])

                store.copied.clear()
                bili_meta, bvpath, bc16, bc43 = bc.prepare_metadata(media, ep)
                reused_bili = bc.stage_to_gcs(
                    "gcloud", "bkt", media.name, bili_meta, bvpath, bc16, bc43,
                    dry_run=False, require_staged=True,
                )
                self.assertTrue(reused_bili)
                self.assertEqual(store.copied, [f"gs://bkt/staging/{media.name}/bili_metadata.json"])

    def test_youtube_and_bilibili_fail_fast_when_not_staged_and_stage_flag_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, ep, _sha = _make_episode(Path(td))
            store = FakeGcsStore()
            with (
                mock.patch.object(stage_gcs.subprocess, "run", side_effect=store.run),
                mock.patch.object(yt.subprocess, "run", side_effect=store.run),
                mock.patch.object(yt, "find_gcloud", return_value="gcloud"),
                mock.patch.object(yt, "load_cloud_config", return_value={}),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    yt.main([
                        "upload",
                        "--media-dir", str(media),
                        "--episode-dir", str(ep),
                        "--project", "proj",
                        "--bucket", "bkt",
                    ])
                self.assertIn("stage_gcs.py upload", str(ctx.exception))

            with (
                mock.patch.object(bc.subprocess, "run", side_effect=store.run),
                mock.patch.object(bc, "find_gcloud", return_value="gcloud"),
                mock.patch.object(bc, "load_config", return_value={}),
            ):
                with self.assertRaises(RuntimeError) as ctx2:
                    bc.main([
                        "upload",
                        "--media-dir", str(media),
                        "--episode-dir", str(ep),
                        "--project", "proj",
                        "--bucket", "bkt",
                    ])
                self.assertIn("stage_gcs.py upload", str(ctx2.exception))

    def test_youtube_gcs_defaults_to_keep_staging_and_captures_execution_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, ep, _sha = _make_episode(Path(td))
            store = FakeGcsStore()
            exec_cmds: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                if len(cmd) >= 3 and cmd[1] == "storage":
                    return store.run(cmd, **kwargs)
                if len(cmd) >= 4 and cmd[1:4] == ["run", "jobs", "execute"]:
                    exec_cmds.append(cmd)
                    return mock.Mock(
                        returncode=0,
                        stdout="",
                        stderr="Execution [running-yt-upload-xyz99] has successfully started running.\n",
                    )
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(stage_gcs.subprocess, "run", side_effect=fake_run),
                mock.patch.object(yt.subprocess, "run", side_effect=fake_run),
                mock.patch.object(yt, "find_gcloud", return_value="gcloud"),
                mock.patch.object(yt, "load_cloud_config", return_value={}),
            ):
                rc = yt.main([
                    "upload",
                    "--media-dir", str(media),
                    "--episode-dir", str(ep),
                    "--project", "proj",
                    "--bucket", "bkt",
                    "--stage",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(exec_cmds), 1)
            self.assertIn("YT_KEEP_STAGING=1", " ".join(exec_cmds[0]))
            rec = yt.read_run_record(media)
            self.assertEqual(rec["execution_name"], "running-yt-upload-xyz99")


class PublishCloudOrchestratorTests(unittest.TestCase):
    def test_resolve_execution_plan_variants(self) -> None:
        parser = pc.build_parser()

        # Default: full auto (stage + youtube + bilibili + result)
        args = parser.parse_args(["upload", "--media-dir", "/tmp/ep"])
        self.assertEqual(
            pc.resolve_execution_plan(args),
            {
                "do_stage": True,
                "trigger_platforms": ["youtube", "bilibili"],
                "do_result": True,
                "result_platforms": ["youtube", "bilibili"],
            },
        )

        # --no-wait skips result
        args = parser.parse_args(["upload", "--media-dir", "/tmp/ep", "--no-wait"])
        self.assertEqual(pc.resolve_execution_plan(args)["do_result"], False)

        # --platforms bilibili only
        args = parser.parse_args(["upload", "--media-dir", "/tmp/ep", "--platforms", "bilibili"])
        self.assertEqual(
            pc.resolve_execution_plan(args),
            {
                "do_stage": True,
                "trigger_platforms": ["bilibili"],
                "do_result": True,
                "result_platforms": ["bilibili"],
            },
        )

        # --steps stage only
        args = parser.parse_args(["upload", "--media-dir", "/tmp/ep", "--steps", "stage"])
        self.assertEqual(
            pc.resolve_execution_plan(args),
            {
                "do_stage": True,
                "trigger_platforms": [],
                "do_result": False,
                "result_platforms": ["youtube", "bilibili"],
            },
        )

        # --steps bilibili,youtube (skip stage & result, preserve order)
        args = parser.parse_args(["upload", "--media-dir", "/tmp/ep", "--steps", "bilibili,youtube"])
        self.assertEqual(
            pc.resolve_execution_plan(args),
            {
                "do_stage": False,
                "trigger_platforms": ["bilibili", "youtube"],
                "do_result": False,
                "result_platforms": ["bilibili", "youtube"],
            },
        )

        # --steps result --platforms youtube
        args = parser.parse_args([
            "upload", "--media-dir", "/tmp/ep", "--steps", "result", "--platforms", "youtube",
        ])
        self.assertEqual(
            pc.resolve_execution_plan(args),
            {
                "do_stage": False,
                "trigger_platforms": [],
                "do_result": True,
                "result_platforms": ["youtube"],
            },
        )

    def test_preflight_fails_fast_before_gcs_stage_on_bad_platform_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Missing 4:3 cover should fail Bilibili preflight BEFORE touching GCS
            media, ep, _sha = _make_episode(Path(td), include_4x3=False)
            yt_cfg = Path(td) / "yt.json"
            bili_cfg = Path(td) / "bili.json"
            yt_cfg.write_text(json.dumps({"project": "proj", "bucket": "bkt"}), encoding="utf-8")
            bili_cfg.write_text(
                json.dumps({"project": "proj", "bucket": "bkt", "runner": "ssh", "ssh_host": "aliyun_jp"}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(pc, "find_gcloud", return_value="gcloud"),
                mock.patch.object(stage_gcs, "stage_episode") as mock_stage,
            ):
                with self.assertRaises(FileNotFoundError):
                    pc.main([
                        "upload",
                        "--media-dir", str(media),
                        "--episode-dir", str(ep),
                        "--yt-config", str(yt_cfg),
                        "--bili-config", str(bili_cfg),
                    ])
                mock_stage.assert_not_called()

    def test_preflight_rejects_conflicting_buckets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, ep, _sha = _make_episode(Path(td))
            yt_cfg = Path(td) / "yt.json"
            bili_cfg = Path(td) / "bili.json"
            yt_cfg.write_text(json.dumps({"project": "p1", "bucket": "bucket-a"}), encoding="utf-8")
            bili_cfg.write_text(
                json.dumps({"project": "p2", "bucket": "bucket-b", "runner": "ssh", "ssh_host": "aliyun_jp"}),
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as ctx:
                pc.main([
                    "upload",
                    "--media-dir", str(media),
                    "--episode-dir", str(ep),
                    "--yt-config", str(yt_cfg),
                    "--bili-config", str(bili_cfg),
                    "--dry-run",
                ])
            self.assertIn("Conflicting GCS buckets", str(ctx.exception))

    def test_full_auto_upload_runs_stage_then_concurrent_triggers_then_auto_results(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, ep, _sha = _make_episode(Path(td))
            store = FakeGcsStore()
            yt_cfg_path = Path(td) / "yt.json"
            bili_cfg_path = Path(td) / "bili.json"
            yt_cfg_path.write_text(json.dumps({"project": "proj", "bucket": "bkt"}), encoding="utf-8")
            bili_cfg_path.write_text(
                json.dumps({"project": "proj", "bucket": "bkt", "runner": "ssh", "ssh_host": "aliyun_jp"}),
                encoding="utf-8",
            )

            barrier = threading.Barrier(2, timeout=3.0)
            concurrent_confirmed = False
            bili_run_id_box: list[str] = []

            def fake_run(cmd, **kwargs):
                nonlocal concurrent_confirmed
                if len(cmd) >= 3 and cmd[1] == "storage":
                    return store.run(cmd, **kwargs)
                if len(cmd) >= 4 and cmd[1:4] == ["run", "jobs", "execute"]:
                    barrier.wait()
                    concurrent_confirmed = True
                    # Simulate remote Cloud Run finishing and writing result JSON
                    res_uri = f"gs://bkt/results/{media.name}.json"
                    store.objects[res_uri] = json.dumps({
                        "slug": media.name,
                        "source": "gcs",
                        "url": "https://youtu.be/TEST123",
                        "finished_at": (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(),
                    }).encode("utf-8")
                    return mock.Mock(
                        returncode=0,
                        stdout="",
                        stderr="Execution [running-yt-upload-ok1] has successfully started running.\n",
                    )
                if cmd[0] == "ssh":
                    barrier.wait()
                    concurrent_confirmed = True
                    # Extract run_id from written bili_metadata.json
                    meta = json.loads(store.objects[f"gs://bkt/staging/{media.name}/bili_metadata.json"])
                    bili_run_id_box.append(meta["run_id"])
                    res_uri = f"gs://bkt/results/{media.name}-bili.json"
                    store.objects[res_uri] = json.dumps({
                        "slug": media.name,
                        "status": "ok",
                        "bvid": "BV1AUTO123",
                        "url": "https://www.bilibili.com/video/BV1AUTO123",
                        "runner": "ssh",
                        "line": "qn",
                        "run_id": meta["run_id"],
                    }).encode("utf-8")
                    return mock.Mock(returncode=0, stdout="PID=123\n", stderr="")
                if len(cmd) >= 3 and cmd[1:3] == ["auth", "print-access-token"]:
                    return mock.Mock(returncode=0, stdout="fake-token\n", stderr="")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(pc, "find_gcloud", return_value="gcloud"),
                mock.patch.object(yt, "find_gcloud", return_value="gcloud"),
                mock.patch.object(bc, "find_gcloud", return_value="gcloud"),
                mock.patch.object(bc, "load_config", return_value={
                    "project": "proj", "bucket": "bkt", "runner": "ssh", "ssh_host": "aliyun_jp"
                }),
                mock.patch.object(stage_gcs.subprocess, "run", side_effect=fake_run),
                mock.patch.object(yt.subprocess, "run", side_effect=fake_run),
                mock.patch.object(bc.subprocess, "run", side_effect=fake_run),
            ):
                rc = pc.main([
                    "upload",
                    "--media-dir", str(media),
                    "--episode-dir", str(ep),
                    "--yt-config", str(yt_cfg_path),
                    "--bili-config", str(bili_cfg_path),
                    "--poll-interval", "1",
                    "--wait-timeout", "10",
                ])

            self.assertEqual(rc, 0)
            self.assertTrue(concurrent_confirmed, "YouTube and Bilibili triggers should execute concurrently")
            # Shared video uploaded exactly once!
            video_uploads = [u for u in store.copied if u.endswith("/video.mp4")]
            self.assertEqual(len(video_uploads), 1)
            # Shared covers uploaded exactly once (by stage_gcs, not re-uploaded by YT/Bili)!
            cover16_uploads = [u for u in store.copied if u.endswith("/cover-16x9.jpg")]
            self.assertEqual(len(cover16_uploads), 1)

            todo = todo_list.load(media)
            self.assertEqual(todo["drive"], "done")
            self.assertEqual(todo["youtube"], "done")
            self.assertEqual(todo["bilibili"], "done")

            yt_saved = json.loads((media / "logs" / "youtube-upload-result.json").read_text(encoding="utf-8"))
            bili_saved = json.loads((media / "logs" / "bilibili-upload-result.json").read_text(encoding="utf-8"))
            self.assertEqual(yt_saved["url"], "https://youtu.be/TEST123")
            self.assertEqual(bili_saved["bvid"], "BV1AUTO123")

    def test_no_parallel_runs_sequentially_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, ep, _sha = _make_episode(Path(td))
            order: list[str] = []

            def fake_yt(*args, **kwargs):
                order.append("youtube")
                return True, "triggered"

            def fake_bili(*args, **kwargs):
                order.append("bilibili")
                return True, "triggered"

            with (
                mock.patch.object(pc, "_trigger_youtube", side_effect=fake_yt),
                mock.patch.object(pc, "_trigger_bilibili", side_effect=fake_bili),
            ):
                ns = pc.build_parser().parse_args([
                    "upload", "--media-dir", str(media), "--no-parallel",
                ])
                pc.trigger_platforms(
                    ["bilibili", "youtube"],
                    parallel=False,
                    media_dir=media,
                    episode_dir=ep,
                    args=ns,
                    yt_cfg={},
                    bili_cfg={},
                    bucket="bkt",
                )
            self.assertEqual(order, ["bilibili", "youtube"])

    def test_polling_fails_fast_on_cloud_run_failure_while_healthy_platform_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, _ep, _sha = _make_episode(Path(td))
            todo_list.mark(media, "drive", "done")
            log_timeline.start(media, "youtube-upload")
            log_timeline.start(media, bu.STEP)
            yt.write_run_record(
                media,
                slug=media.name,
                started_at=datetime.now(timezone.utc).isoformat(),
                execution_name="running-yt-upload-bad1",
            )
            bc.write_run_id(media, media.name, "run-ok")

            bili_res = {
                "slug": media.name,
                "status": "ok",
                "bvid": "BV1GOOD",
                "url": "https://www.bilibili.com/video/BV1GOOD",
                "runner": "ssh",
                "line": "qn",
                "run_id": "run-ok",
            }
            with (
                mock.patch.object(yt, "fetch_result_once", return_value=("pending", None, "not ready")),
                mock.patch.object(yt, "check_execution_status", return_value=("failed", "quotaExceeded")),
                mock.patch.object(bc, "fetch_result_once", return_value=("ok", bili_res, bili_res["url"])),
            ):
                res = pc.collect_results(
                    media,
                    ["youtube", "bilibili"],
                    gcloud="gcloud",
                    bucket="bkt",
                    yt_cfg={"project": "proj", "region": "us-west1", "drive_root": "跑步成片", "token_file": "/nonexistent"},
                    wait=True,
                    poll_interval=1,
                    wait_timeout=10,
                )

            self.assertEqual(res["youtube"][0], "error")
            self.assertIn("quotaExceeded", res["youtube"][1])
            self.assertEqual(res["bilibili"], ("ok", "https://www.bilibili.com/video/BV1GOOD"))
            self.assertEqual(todo_list.load(media)["bilibili"], "done")
            self.assertNotEqual(todo_list.load(media)["youtube"], "done")
            tl = (media / "logs" / "timeline.txt").read_text(encoding="utf-8")
            self.assertIn("FAIL   youtube-upload", tl)
            self.assertIn("END    bilibili-upload", tl)

    def test_result_subcommand_recovers_pending_and_keeps_already_done(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, _ep, _sha = _make_episode(Path(td))
            todo_list.mark(media, "drive", "done")
            todo_list.mark(media, "youtube", "done")
            (media / "logs" / "youtube-upload-result.json").write_text(
                json.dumps({"url": "https://youtu.be/ALREADY"}),
                encoding="utf-8",
            )
            bc.write_run_id(media, media.name, "run-2")
            yt_cfg = Path(td) / "yt.json"
            bili_cfg = Path(td) / "bili.json"
            yt_cfg.write_text(json.dumps({"project": "proj", "bucket": "bkt"}), encoding="utf-8")
            bili_cfg.write_text(json.dumps({"project": "proj", "bucket": "bkt"}), encoding="utf-8")

            bili_payload = {
                "slug": media.name,
                "status": "ok",
                "bvid": "BV1RECOVER",
                "url": "https://www.bilibili.com/video/BV1RECOVER",
                "run_id": "run-2",
                "runner": "ssh",
                "line": "qn",
            }
            with (
                mock.patch.object(pc, "find_gcloud", return_value="gcloud"),
                mock.patch.object(bc, "fetch_result_once", return_value=("ok", bili_payload, bili_payload["url"])),
            ):
                rc = pc.main([
                    "result",
                    "--media-dir", str(media),
                    "--yt-config", str(yt_cfg),
                    "--bili-config", str(bili_cfg),
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(todo_list.load(media)["bilibili"], "done")

    def test_reexport_with_stale_sidecar_metadata_still_stages_and_triggers(self) -> None:
        """P0-1 regression: new stage_manifest.json is authoritative over stale metadata.json/bili_metadata.json."""
        with tempfile.TemporaryDirectory() as td:
            media, ep, new_sha = _make_episode(Path(td), video_bytes=b"v2-reexported-video-bytes")
            old_sha = hashlib.sha256(b"v1-old-video").hexdigest()
            store = FakeGcsStore()
            prefix = f"gs://bkt/staging/{media.name}"
            store.objects[f"{prefix}/video.mp4"] = b"v1-old-video"
            store.objects[f"{prefix}/metadata.json"] = json.dumps({"sha256": old_sha}).encode("utf-8")
            store.objects[f"{prefix}/bili_metadata.json"] = json.dumps({"sha256": old_sha}).encode("utf-8")

            with (
                mock.patch.object(stage_gcs.subprocess, "run", side_effect=store.run),
                mock.patch.object(yt.subprocess, "run", side_effect=store.run),
                mock.patch.object(bc.subprocess, "run", side_effect=store.run),
                mock.patch.object(bc, "gcs_object_size", side_effect=lambda g, u: stage_gcs.gcs_object_size(g, u)),
            ):
                res = stage_gcs.stage_episode(media, bucket="bkt", gcloud="gcloud")
                self.assertFalse(res["reused_video"])
                self.assertEqual(res["manifest"]["sha256"], new_sha)

                yt_meta, vpath, c16, srt = yt.build_metadata(media, ep)
                self.assertTrue(
                    yt.stage_to_gcs(
                        "gcloud", "bkt", media.name, yt_meta, vpath, c16, srt,
                        dry_run=False, require_staged=True,
                    )
                )
                bili_meta, bvpath, bc16, bc43 = bc.prepare_metadata(media, ep)
                self.assertTrue(
                    bc.stage_to_gcs(
                        "gcloud", "bkt", media.name, bili_meta, bvpath, bc16, bc43,
                        dry_run=False, require_staged=True,
                    )
                )

    def test_youtube_stale_missing_finished_at_naive_tz_and_invalid_payloads(self) -> None:
        """P0-2 & P1-3 regression: missing finished_at is stale; naive tz doesn't crash; invalid/error handled."""
        with tempfile.TemporaryDirectory() as td:
            media, _ep, _sha = _make_episode(Path(td))
            now = datetime.now(timezone.utc)
            yt.write_run_record(media, slug=media.name, started_at=now.isoformat(), execution_name="exec-1")

            # Missing finished_at -> treated as stale (pending)
            self.assertTrue(yt._result_is_stale(media, {"slug": media.name, "url": "https://youtu.be/old"}))
            # Naive finished_at older than aware started_at -> stale without TypeError
            naive_old = (now - timedelta(minutes=5)).replace(tzinfo=None).isoformat()
            self.assertTrue(yt._result_is_stale(media, {"slug": media.name, "url": "https://youtu.be/old", "finished_at": naive_old}))
            # Naive finished_at newer than aware started_at -> fresh without TypeError
            naive_new = (now + timedelta(minutes=5)).replace(tzinfo=None).isoformat()
            self.assertFalse(yt._result_is_stale(media, {"slug": media.name, "url": "https://youtu.be/new", "finished_at": naive_new}))

            # Corrupt JSON in GCS -> invalid (does not crash)
            store = FakeGcsStore()
            store.objects[f"gs://bkt/results/{media.name}.json"] = b"{not-valid-json"
            with mock.patch.object(yt.subprocess, "run", side_effect=store.run):
                st, payload, detail = yt.fetch_result_once(
                    media, gcloud="gcloud", bucket="bkt", drive_root="跑步成片",
                    token_file=Path("/nonexistent"), source="gcs", check_stale=True,
                )
            self.assertEqual(st, "invalid")
            self.assertIsNone(payload)
            self.assertIn("Corrupt JSON", detail)

            # Missing url -> invalid
            store.objects[f"gs://bkt/results/{media.name}.json"] = json.dumps({
                "slug": media.name, "finished_at": naive_new, "url": "",
            }).encode("utf-8")
            with mock.patch.object(yt.subprocess, "run", side_effect=store.run):
                st2, _p2, detail2 = yt.fetch_result_once(
                    media, gcloud="gcloud", bucket="bkt", drive_root="跑步成片",
                    token_file=Path("/nonexistent"), source="gcs", check_stale=True,
                )
            self.assertEqual(st2, "invalid")
            self.assertIn("missing url", detail2)

    def test_youtube_drive_source_reads_drive_result_before_stale_gcs(self) -> None:
        """P1-1 regression: --yt-source drive prefers Drive result over stale GCS."""
        with tempfile.TemporaryDirectory() as td:
            media, _ep, _sha = _make_episode(Path(td))
            now = datetime.now(timezone.utc)
            yt.write_run_record(media, slug=media.name, started_at=now.isoformat(), execution_name="exec-d")
            store = FakeGcsStore()
            store.objects[f"gs://bkt/results/{media.name}.json"] = json.dumps({
                "slug": media.name,
                "url": "https://youtu.be/OLD_GCS",
                "finished_at": (now - timedelta(hours=1)).isoformat(),
            }).encode("utf-8")
            drive_res = {
                "slug": media.name,
                "source": "drive",
                "url": "https://youtu.be/NEW_DRIVE",
                "finished_at": (now + timedelta(seconds=5)).isoformat(),
            }
            with (
                mock.patch.object(yt.subprocess, "run", side_effect=store.run),
                mock.patch.object(yt, "fetch_drive_result", return_value=drive_res),
            ):
                st, payload, url = yt.fetch_result_once(
                    media, gcloud="gcloud", bucket="bkt", drive_root="跑步成片",
                    token_file=Path("/nonexistent"), source="drive", check_stale=True,
                )
            self.assertEqual(st, "ok")
            self.assertEqual(url, "https://youtu.be/NEW_DRIVE")
            self.assertEqual(payload["source"], "drive")

    def test_stage_gcs_resolve_bucket_rejects_conflicting_configs(self) -> None:
        """P1-4 regression: stage_gcs.resolve_bucket refuses silently picking between mismatched buckets."""
        with tempfile.TemporaryDirectory() as td:
            yt_cfg = Path(td) / "yt.json"
            bili_cfg = Path(td) / "bili.json"
            yt_cfg.write_text(json.dumps({"bucket": "bucket-a"}), encoding="utf-8")
            bili_cfg.write_text(json.dumps({"bucket": "bucket-b"}), encoding="utf-8")
            with self.assertRaises(SystemExit) as ctx:
                stage_gcs.resolve_bucket(yt_config=yt_cfg, bili_config=bili_cfg)
            self.assertIn("Conflicting GCS buckets", str(ctx.exception))

    def test_result_subcommand_returns_2_when_pending_and_1_when_error(self) -> None:
        """P1-6 regression: pending returns rc=2, error returns rc=1."""
        with tempfile.TemporaryDirectory() as td:
            media, _ep, _sha = _make_episode(Path(td))
            yt_cfg = Path(td) / "yt.json"
            bili_cfg = Path(td) / "bili.json"
            yt_cfg.write_text(json.dumps({"project": "proj", "bucket": "bkt"}), encoding="utf-8")
            bili_cfg.write_text(json.dumps({"project": "proj", "bucket": "bkt"}), encoding="utf-8")

            with (
                mock.patch.object(pc, "find_gcloud", return_value="gcloud"),
                mock.patch.object(yt, "fetch_result_once", return_value=("pending", None, "not ready")),
                mock.patch.object(bc, "fetch_result_once", return_value=("pending", None, "not ready")),
            ):
                rc_pending = pc.main([
                    "result", "--media-dir", str(media),
                    "--yt-config", str(yt_cfg), "--bili-config", str(bili_cfg),
                ])
            self.assertEqual(rc_pending, 2)

            with (
                mock.patch.object(pc, "find_gcloud", return_value="gcloud"),
                mock.patch.object(yt, "fetch_result_once", return_value=("pending", None, "not ready")),
                mock.patch.object(bc, "fetch_result_once", return_value=("invalid", None, "corrupt JSON")),
            ):
                rc_err = pc.main([
                    "result", "--media-dir", str(media),
                    "--yt-config", str(yt_cfg), "--bili-config", str(bili_cfg),
                ])
            self.assertEqual(rc_err, 1)

    def test_no_keep_staging_rejected_for_dual_gcs_publish(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, ep, _sha = _make_episode(Path(td))
            yt_cfg = Path(td) / "yt.json"
            bili_cfg = Path(td) / "bili.json"
            yt_cfg.write_text(json.dumps({"project": "proj", "bucket": "bkt"}), encoding="utf-8")
            bili_cfg.write_text(
                json.dumps({"project": "proj", "bucket": "bkt", "runner": "ssh", "ssh_host": "aliyun_jp"}),
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as ctx:
                pc.main([
                    "upload",
                    "--media-dir", str(media),
                    "--episode-dir", str(ep),
                    "--yt-config", str(yt_cfg),
                    "--bili-config", str(bili_cfg),
                    "--no-keep-staging",
                    "--dry-run",
                ])
            self.assertIn("--no-keep-staging", str(ctx.exception))

    def test_transient_poll_exception_retries_when_waiting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, _ep, _sha = _make_episode(Path(td))
            todo_list.mark(media, "drive", "done")
            log_timeline.start(media, "youtube-upload")
            yt_payload = {
                "slug": media.name,
                "source": "gcs",
                "url": "https://youtu.be/RETRYOK",
                "finished_at": (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat(),
            }
            calls = {"n": 0}

            def flaky_fetch(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("transient network hiccup")
                return ("ok", yt_payload, yt_payload["url"])

            with (
                mock.patch.object(yt, "fetch_result_once", side_effect=flaky_fetch),
                mock.patch.object(pc.time, "sleep", return_value=None),
            ):
                res = pc.collect_results(
                    media,
                    ["youtube"],
                    gcloud="gcloud",
                    bucket="bkt",
                    yt_cfg={"project": "proj", "region": "us-west1", "drive_root": "跑步成片", "token_file": "/nonexistent", "source": "gcs"},
                    wait=True,
                    poll_interval=1,
                    wait_timeout=10,
                )
            self.assertEqual(calls["n"], 2)
            self.assertEqual(res["youtube"], ("ok", "https://youtu.be/RETRYOK"))
            self.assertEqual(todo_list.load(media)["youtube"], "done")

    def test_result_subcommand_closes_inflight_force_reupload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media, _ep, _sha = _make_episode(Path(td))
            todo_list.mark(media, "drive", "done")
            todo_list.mark(media, "youtube", "done")
            log_timeline.start(media, "youtube-upload")
            yt_cfg = Path(td) / "yt.json"
            bili_cfg = Path(td) / "bili.json"
            yt_cfg.write_text(json.dumps({"project": "proj", "bucket": "bkt"}), encoding="utf-8")
            bili_cfg.write_text(json.dumps({"project": "proj", "bucket": "bkt"}), encoding="utf-8")
            yt_payload = {"slug": media.name, "source": "gcs", "url": "https://youtu.be/FORCED"}

            with (
                mock.patch.object(pc, "find_gcloud", return_value="gcloud"),
                mock.patch.object(yt, "fetch_result_once", return_value=("ok", yt_payload, yt_payload["url"])),
            ):
                rc = pc.main([
                    "result",
                    "--media-dir", str(media),
                    "--platforms", "youtube",
                    "--yt-config", str(yt_cfg),
                    "--bili-config", str(bili_cfg),
                ])
            self.assertEqual(rc, 0)
            self.assertFalse(yt.youtube_inflight(media))

    def test_load_json_config_corrupt_raises_system_exit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.json"
            bad.write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(SystemExit) as ctx:
                stage_gcs.load_json_config(bad)
            self.assertIn("Invalid JSON", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
