#!/usr/bin/env python3
"""Unit tests for tools/workers/run_worker.py."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_worker as rw  # noqa: E402


def _make_fake_cli(dirpath: Path, name: str, body: str) -> Path:
    script = dirpath / name
    script.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


class CommandBuildTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.prompt_file = self.root / "prompt.txt"
        self.last_msg = self.root / "output.txt"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_codex_defaults_to_fasthub_astra_full_permissions_and_double_dash(self) -> None:
        spec = rw.RunSpec(
            worker="codex",
            prompt="- bullet prompt",
            cwd=self.root,
            add_dirs=[self.root / "media"],
            images=[self.root / "frame.jpg"],
        )
        cmd = rw.build_worker_command(
            spec, prompt_file=self.prompt_file, codex_last_msg_path=self.last_msg
        )
        self.assertEqual(cmd[:2], ["codex", "exec"])
        self.assertIn("--profile", cmd)
        self.assertEqual(cmd[cmd.index("--profile") + 1], "fasthub")
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "gpt-6.3-astra")
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", cmd)
        self.assertIn("--skip-git-repo-check", cmd)
        self.assertIn("-o", cmd)
        self.assertEqual(cmd[cmd.index("-o") + 1], str(self.last_msg))
        self.assertIn("--image", cmd)
        self.assertEqual(cmd[-2:], ["--", "- bullet prompt"])

    def test_codex_resume_command_places_profile_before_exec_and_omits_unsupported_flags(self) -> None:
        spec = rw.RunSpec(
            worker="codex",
            prompt="follow up",
            cwd=self.root,
            add_dirs=[self.root / "media"],
            resume_session_id="01a2cb19-4453-7bc0-8aa1-51f9a817de2e",
        )
        cmd = rw.build_worker_command(
            spec, prompt_file=self.prompt_file, codex_last_msg_path=self.last_msg
        )
        self.assertEqual(cmd[:5], ["codex", "--profile", "fasthub", "exec", "resume"])
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", cmd)
        self.assertIn("--skip-git-repo-check", cmd)
        self.assertNotIn("-C", cmd)
        self.assertNotIn("--add-dir", cmd)
        self.assertNotIn("--color", cmd)
        self.assertEqual(cmd[-3:], ["--", "01a2cb19-4453-7bc0-8aa1-51f9a817de2e", "follow up"])

    def test_disallowed_tools_rejected_on_unsupported_workers(self) -> None:
        for worker in ("codex", "agy"):
            spec = rw.RunSpec(worker=worker, prompt="hi", disallowed_tools=["Bash"])
            with self.assertRaises(ValueError):
                rw.build_worker_command(
                    spec, prompt_file=self.prompt_file, codex_last_msg_path=self.last_msg
                )

    def test_review_claude_preset_blocks_write_tools(self) -> None:
        preset = rw.PRESETS["review-claude"]
        self.assertEqual(preset.effort, "high")
        for tool in ("Edit", "Write", "NotebookEdit", "Bash", "Skill", "Agent"):
            self.assertIn(tool, preset.disallowed_tools)
        self.assertNotIn("copy-claude", rw.PRESETS)

    def test_claude_session_id_and_resume_and_proxy_clear(self) -> None:
        spec = rw.RunSpec(
            worker="claude",
            prompt="review diff",
            session_id="11111111-1111-4111-8111-111111111111",
            disallowed_tools=["Skill", "Agent", "Bash", "Edit", "Write"],
        )
        cmd = rw.build_worker_command(
            spec, prompt_file=self.prompt_file, codex_last_msg_path=self.last_msg
        )
        self.assertEqual(cmd[:3], ["claude", "-p", "--dangerously-skip-permissions"])
        self.assertIn("--session-id", cmd)
        self.assertEqual(cmd[cmd.index("--session-id") + 1], "11111111-1111-4111-8111-111111111111")
        self.assertEqual(cmd[-2:], ["--", "review diff"])

        res_spec = rw.RunSpec(
            worker="claude",
            prompt="explain item 2",
            resume_session_id="11111111-1111-4111-8111-111111111111",
        )
        res_cmd = rw.build_worker_command(
            res_spec, prompt_file=self.prompt_file, codex_last_msg_path=self.last_msg
        )
        self.assertIn("--resume", res_cmd)
        self.assertNotIn("--session-id", res_cmd)
        self.assertEqual(res_cmd[-2:], ["--", "explain item 2"])

        base_env = {
            "PATH": "/usr/bin",
            "http_proxy": "http://127.0.0.1:7890",
            "HTTPS_PROXY": "http://127.0.0.1:7890",
            "ALL_PROXY": "socks5://127.0.0.1:7890",
        }
        env, applied, cleared = rw.build_subprocess_env("claude", "auto", base_env=base_env)
        self.assertEqual(applied, "clear")
        self.assertNotIn("http_proxy", env)
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertNotIn("ALL_PROXY", env)
        self.assertEqual(env["NO_PROXY"], "*")
        self.assertEqual(env["no_proxy"], "*")
        self.assertEqual(set(cleared), {"http_proxy", "HTTPS_PROXY", "ALL_PROXY"})

    def test_grok_full_permissions_resume_and_inherits_proxy(self) -> None:
        spec = rw.RunSpec(
            worker="grok",
            prompt="search news",
            cwd=self.root,
            add_dirs=[self.root / "extra"],
            effort="high",
            session_id="22222222-2222-4222-8222-222222222222",
        )
        cmd = rw.build_worker_command(
            spec, prompt_file=self.prompt_file, codex_last_msg_path=self.last_msg
        )
        self.assertEqual(cmd[0], "grok")
        self.assertIn("--always-approve", cmd)
        self.assertIn("--permission-mode", cmd)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "bypassPermissions")
        self.assertIn("--sandbox", cmd)
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "disabled")
        self.assertNotIn("--add-dir", cmd)
        self.assertIn("--session-id", cmd)
        self.assertEqual(cmd[-2:], ["--prompt-file", str(self.prompt_file)])

        res_spec = rw.RunSpec(
            worker="grok",
            prompt="dig deeper",
            cwd=self.root,
            resume_session_id="22222222-2222-4222-8222-222222222222",
        )
        res_cmd = rw.build_worker_command(
            res_spec, prompt_file=self.prompt_file, codex_last_msg_path=self.last_msg
        )
        self.assertIn("--resume", res_cmd)
        self.assertNotIn("--session-id", res_cmd)

        base_env = {"http_proxy": "http://127.0.0.1:7890"}
        env, applied, cleared = rw.build_subprocess_env("grok", "auto", base_env=base_env)
        self.assertEqual(applied, "inherit")
        self.assertEqual(env["http_proxy"], "http://127.0.0.1:7890")
        self.assertEqual(cleared, [])

    def test_agy_uses_json_envelope_and_supports_resume(self) -> None:
        spec = rw.RunSpec(
            worker="agy",
            prompt="check audio",
            model="gemini-4-hydrogen-medium",
            effort="medium",
        )
        cmd = rw.build_worker_command(
            spec, prompt_file=self.prompt_file, codex_last_msg_path=self.last_msg
        )
        self.assertEqual(
            cmd[:3],
            ["agy", "--dangerously-skip-permissions", "--disable-slash-commands"],
        )
        self.assertIn("--output-format", cmd)
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "json")
        self.assertEqual(cmd[-2:], ["-p", "check audio"])

        res_spec = rw.RunSpec(
            worker="agy",
            prompt="recheck line 5",
            resume_session_id="58498690-362a-424b-b0d5-47de2006bfa3",
        )
        res_cmd = rw.build_worker_command(
            res_spec, prompt_file=self.prompt_file, codex_last_msg_path=self.last_msg
        )
        self.assertIn("--resume", res_cmd)
        self.assertEqual(res_cmd[res_cmd.index("--resume") + 1], "58498690-362a-424b-b0d5-47de2006bfa3")

    def test_extract_agy_json_handles_braces_in_response_and_leading_logs(self) -> None:
        payload = json.dumps(
            {
                "conversation_id": "58498690-362a-424b-b0d5-47de2006bfa3",
                "response": "Here is JSON: {\"a\": 1}\n",
                "usage": {"total_tokens": 12},
            }
        )
        raw = "some leading debug line\n" + payload + "\n"
        resp, cid, usage = rw._extract_agy_json(raw)
        self.assertEqual(cid, "58498690-362a-424b-b0d5-47de2006bfa3")
        self.assertEqual(resp, "Here is JSON: {\"a\": 1}\n")
        self.assertEqual(usage, {"total_tokens": 12})

    def test_extract_codex_session_id_prefers_stderr_over_model_body(self) -> None:
        stdout = "model says session id: ffffffff-ffff-4fff-8fff-ffffffffffff in prose\n"
        stderr = "session id: 01a2cb19-4453-7bc0-8aa1-51f9a817de2e\n"
        self.assertEqual(
            rw._extract_codex_session_id(stdout, stderr),
            "01a2cb19-4453-7bc0-8aa1-51f9a817de2e",
        )


class ExecutionAndResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.media_dir = self.root / "2026-12-31-demo"
        self.media_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_codex_captures_session_id_inherits_timeout_and_resumes_chain(self) -> None:
        fake_codex = _make_fake_cli(
            self.root,
            "fake_codex",
            """
import sys
from pathlib import Path
args = sys.argv[1:]
out_idx = args.index("-o") + 1
if "resume" in args:
    sid = args[-2]
    Path(args[out_idx]).write_text(f"RESUMED:{sid}\\n", encoding="utf-8")
    print(f"session id: {sid}", file=sys.stderr)
else:
    Path(args[out_idx]).write_text("CLEAN_FINAL_ANSWER\\n", encoding="utf-8")
    print("session id: 01a2cb19-4453-7bc0-8aa1-51f9a817de2e", file=sys.stderr)
""",
        )
        out_copy = self.root / "copied-out.txt"
        spec1 = rw.RunSpec(
            worker="codex",
            preset="video-astra",
            role="final-qc",
            prompt="inspect full video",
            cwd=self.root,
            timeout_sec=2400,
            media_dir=self.media_dir,
            out_path=out_copy,
            binary=str(fake_codex),
            caller="test-harness",
        )
        res1 = rw.execute_worker(spec1)
        self.assertEqual(res1["status"], "ok")
        self.assertEqual(res1["session_id"], "01a2cb19-4453-7bc0-8aa1-51f9a817de2e")
        self.assertEqual(res1["output"].strip(), "CLEAN_FINAL_ANSWER")
        self.assertEqual(out_copy.read_text(encoding="utf-8").strip(), "CLEAN_FINAL_ANSWER")

        spec2 = rw.build_resume_spec(
            res1["run_id"],
            "zoom into 01:23",
            media_dir=self.media_dir,
            overrides={"binary": str(fake_codex), "timeout_sec": None},
        )
        self.assertEqual(spec2.timeout_sec, 2400)
        res2 = rw.execute_worker(spec2)
        self.assertEqual(res2["status"], "ok")
        self.assertTrue(res2["is_resume"])
        self.assertEqual(res2["parent_run_id"], res1["run_id"])
        self.assertEqual(res2["session_id"], "01a2cb19-4453-7bc0-8aa1-51f9a817de2e")
        self.assertEqual(res2["output"].strip(), "RESUMED:01a2cb19-4453-7bc0-8aa1-51f9a817de2e")

        idx_json = json.loads((self.media_dir / "logs" / "workers-trace.json").read_text(encoding="utf-8"))
        self.assertEqual(len(idx_json), 2)
        self.assertEqual(idx_json[1]["parent_run_id"], res1["run_id"])
        self.assertEqual(idx_json[1]["session_id"], "01a2cb19-4453-7bc0-8aa1-51f9a817de2e")

        timeline = (self.media_dir / "logs" / "timeline.txt").read_text(encoding="utf-8")
        self.assertIn("START  worker-codex-final-qc", timeline)
        self.assertIn("START  worker-resume-codex-final-qc", timeline)

    def test_agy_unwraps_json_response_and_inherits_output_format(self) -> None:
        fake_agy = _make_fake_cli(
            self.root,
            "fake_agy",
            """
import json, sys
args = sys.argv[1:]
if "--resume" in args:
    cid = args[args.index("--resume") + 1]
    print(json.dumps({"conversation_id": cid, "response": "TURN2_OK\\n", "usage": {"total_tokens": 99}}))
else:
    print(json.dumps({"conversation_id": "58498690-362a-424b-b0d5-47de2006bfa3", "response": "TURN1_OK\\n", "usage": {"total_tokens": 42}}))
""",
        )
        res1 = rw.execute_worker(
            rw.RunSpec(
                worker="agy",
                role="subs-check",
                prompt="listen chunk 1",
                output_format="json",
                cwd=self.root,
                media_dir=self.media_dir,
                binary=str(fake_agy),
            )
        )
        self.assertIn("TURN1_OK", res1["output"])
        self.assertEqual(res1["session_id"], "58498690-362a-424b-b0d5-47de2006bfa3")

        spec2 = rw.build_resume_spec(
            res1["run_id"],
            "recheck chunk 1",
            media_dir=self.media_dir,
            overrides={"binary": str(fake_agy)},
        )
        self.assertEqual(spec2.output_format, "json")

    def test_non_utf8_stdout_does_not_crash_trace(self) -> None:
        fake_bin = _make_fake_cli(
            self.root,
            "fake_bin",
            """
import sys
sys.stdout.buffer.write(b"ok\\xff\\xfeend\\n")
""",
        )
        res = rw.execute_worker(
            rw.RunSpec(
                worker="claude",
                role="binary-out",
                prompt="hi",
                cwd=self.root,
                media_dir=self.media_dir,
                binary=str(fake_bin),
            )
        )
        self.assertEqual(res["status"], "ok")
        self.assertIn("ok", res["output"])
        self.assertIn("end", res["output"])

    def test_timeout_kills_process_group_and_records_timeout(self) -> None:
        pid_file = self.root / "grandchild.pid"
        fake_slow = _make_fake_cli(
            self.root,
            "fake_slow",
            f"""
import subprocess, time
from pathlib import Path
child = subprocess.Popen(["sleep", "30"])
Path({str(pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
time.sleep(30)
""",
        )
        res = rw.execute_worker(
            rw.RunSpec(
                worker="claude",
                role="slow-task",
                prompt="sleep",
                cwd=self.root,
                timeout_sec=1,
                media_dir=self.media_dir,
                binary=str(fake_slow),
            )
        )
        self.assertEqual(res["status"], "timeout")
        self.assertEqual(res["returncode"], 124)
        self.assertTrue(pid_file.is_file(), "grandchild pid file should have been written before timeout")
        gpid = int(pid_file.read_text(encoding="utf-8").strip())
        with self.assertRaises(ProcessLookupError):
            os.kill(gpid, 0)

    def test_corrupt_trace_index_is_backed_up_before_recovery(self) -> None:
        idx_json = self.media_dir / "logs" / "workers-trace.json"
        idx_md = self.media_dir / "logs" / "workers-trace.md"
        idx_json.parent.mkdir(parents=True, exist_ok=True)
        idx_json.write_text("{corrupt json", encoding="utf-8")

        rw.append_trace_index(idx_json, idx_md, {"run_id": "r1", "worker": "codex", "role": "a|b"})
        backups = list(idx_json.parent.glob("workers-trace.corrupt-*.json.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "{corrupt json")
        md_text = idx_md.read_text(encoding="utf-8")
        self.assertIn("a\\|b", md_text)

    def test_validate_run_dir_rejects_path_traversal(self) -> None:
        workers_root = self.media_dir / "logs" / "workers"
        for bad in ("../outside", "a/b", "..", ".hidden"):
            with self.assertRaises(ValueError):
                rw.validate_run_dir(workers_root, bad)

    def test_execute_failure_records_fail_in_timeline_and_failures_md(self) -> None:
        fake_claude = _make_fake_cli(
            self.root,
            "fake_claude",
            """
import os, sys
assert "http_proxy" not in os.environ
assert os.environ.get("NO_PROXY") == "*"
print("boom detail", file=sys.stderr)
sys.exit(2)
""",
        )
        old_proxy = os.environ.get("http_proxy")
        os.environ["http_proxy"] = "http://127.0.0.1:7890"
        try:
            spec = rw.RunSpec(
                worker="claude",
                role="code-review",
                prompt="fail please",
                cwd=self.root,
                media_dir=self.media_dir,
                binary=str(fake_claude),
            )
            res = rw.execute_worker(spec)
        finally:
            if old_proxy is None:
                os.environ.pop("http_proxy", None)
            else:
                os.environ["http_proxy"] = old_proxy

        self.assertEqual(res["status"], "fail")
        self.assertEqual(res["returncode"], 2)
        self.assertEqual(res["proxy_mode_applied"], "clear")
        self.assertIn("http_proxy", res["cleared_proxy_vars"])
        self.assertTrue((self.media_dir / "logs" / "failures.md").is_file())
        failures = (self.media_dir / "logs" / "failures.md").read_text(encoding="utf-8")
        self.assertIn("worker-claude-code-review", failures)

    def test_cli_dry_run_and_presets(self) -> None:
        rc = rw.main(["presets"])
        self.assertEqual(rc, 0)
        rc2 = rw.main(
            [
                "run",
                "--preset",
                "video-astra",
                "--role",
                "cold-open",
                "--media-dir",
                str(self.media_dir),
                "--prompt",
                "pick hook",
                "--dry-run",
            ]
        )
        self.assertEqual(rc2, 0)


if __name__ == "__main__":
    unittest.main()
