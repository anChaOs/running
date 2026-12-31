#!/usr/bin/env python3
"""Unified non-interactive, full-permission, traceable & resumable subagent CLI dispatcher.

Controller-agnostic wrapper supporting 4 heterogeneous CLI workers:
  - codex  : `codex exec --profile fasthub --model gpt-6.3-astra --dangerously-bypass-approvals-and-sandbox ... -- <prompt>`
             resume via `codex --profile fasthub exec resume ... -- <session_id> <prompt>`
  - claude : `claude -p --dangerously-skip-permissions --session-id <uuid> ... -- <prompt>` (auto-clears proxy)
             resume via `claude -p --dangerously-skip-permissions --resume <uuid> ... -- <prompt>`
  - grok   : `grok --always-approve --permission-mode bypassPermissions --sandbox disabled --session-id <uuid> ...`
             resume via `grok --always-approve --permission-mode bypassPermissions --sandbox disabled --resume <uuid> ...`
  - agy    : `agy --dangerously-skip-permissions --disable-slash-commands --output-format json -p <prompt>`
             resume via `agy --dangerously-skip-permissions --disable-slash-commands --resume <conversation_id> ...`

Every run is strictly non-interactive (stdin closed via DEVNULL), kills its entire process
group on timeout, captures its native `session_id` for multi-turn `resume <run_id>` chains,
and writes a full trace bundle under `<media_dir>/logs/workers/<run_id>/` plus top-level
episode indexes `<media_dir>/logs/workers-trace.json` and `<media_dir>/logs/workers-trace.md`
(automatically synced to Google Drive by `sync_retrospect_drive.py`) and wall-clock spans
in `<media_dir>/logs/timeline.txt`.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import log_timeline  # noqa: E402

SHANGHAI = ZoneInfo("Asia/Shanghai")

PROXY_ENV_KEYS = (
    "http_proxy",
    "https_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "all_proxy",
    "ALL_PROXY",
)

SUPPORTED_WORKERS = ("codex", "claude", "grok", "agy")
DISALLOWED_TOOLS_WORKERS = ("claude", "grok")
PROXY_MODES = ("auto", "inherit", "clear")

DEFAULT_CODEX_PROFILE = "fasthub"
DEFAULT_CODEX_MODEL = "gpt-6.3-astra"
DEFAULT_AGY_SUBS_MODEL = "gemini-4-hydrogen-medium"
DEFAULT_AGY_COVER_MODEL = "gemini-4-neon-high"
DEFAULT_TIMEOUT_SEC = 1800
DEFAULT_FALLBACK_TRACE_ROOT = Path("~/Movies/running-content/_worker-traces").expanduser()

_CODEX_SESSION_LINE_RE = re.compile(
    r"^\s*session id:\s*([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

# Empirically verified on local macOS setup:
# - claude points to Tailscale LAN endpoint (100.112.229.24:8317): hangs >30s if http_proxy is set,
#   succeeds in ~3.7s when proxy vars are cleared + NO_PROXY='*'.
# - grok is >2x faster with proxy inherited (5.6s vs 12.3s) and needs web search stability.
# - codex (fasthub) and agy succeed cleanly with inherited proxy.
DEFAULT_PROXY_POLICY: dict[str, str] = {
    "claude": "clear",
    "codex": "inherit",
    "grok": "inherit",
    "agy": "inherit",
}


@dataclass(frozen=True)
class WorkerPreset:
    name: str
    worker: str
    description: str
    best_for: str
    profile: str | None = None
    model: str | None = None
    effort: str | None = None
    proxy_mode: str = "auto"
    disallowed_tools: tuple[str, ...] = ()


PRESETS: dict[str, WorkerPreset] = {
    "video-astra": WorkerPreset(
        name="video-astra",
        worker="codex",
        profile=DEFAULT_CODEX_PROFILE,
        model=DEFAULT_CODEX_MODEL,
        description="Codex (--profile fasthub, gpt-6.3-astra) 原生多模态看完整视频/抽帧",
        best_for="理解完整原片与成片、挑选冷开场钩子、审剪辑动作停顿、独立视觉与成片 QC、核查卡片/HUD 遮挡",
    ),
    "subs-agy": WorkerPreset(
        name="subs-agy",
        worker="agy",
        model=DEFAULT_AGY_SUBS_MODEL,
        description="AGY (gemini-4-hydrogen-medium) 多模态音频与字幕处理",
        best_for="单段/疑难音频复听、字幕专名与断行核对（整片初稿仍推荐直接跑 tools/subs/multimodal_subs.py）",
    ),
    "cover-agy": WorkerPreset(
        name="cover-agy",
        worker="agy",
        model=DEFAULT_AGY_COVER_MODEL,
        description="AGY (gemini-4-neon-high) 封面美术指导与小图审图",
        best_for="调 image-generator 出封面候选、展开三比例构图、320px 缩略图与人脸相似度自检",
    ),
    "review-claude": WorkerPreset(
        name="review-claude",
        worker="claude",
        effort="high",
        proxy_mode="clear",
        disallowed_tools=(
            "Skill",
            "Agent",
            "Bash",
            "WebFetch",
            "WebSearch",
            "Edit",
            "Write",
            "NotebookEdit",
        ),
        description="Claude Code（自动清代理 + --effort high + 严格只读工具限制）代码与脚本 review",
        best_for="仅限只读代码 / skill / 单测 review（默认 effort=high，禁止派 Claude 写或打磨口播、简介文案与发布报告）",
    ),
    "code-codex": WorkerPreset(
        name="code-codex",
        worker="codex",
        profile=DEFAULT_CODEX_PROFILE,
        model=DEFAULT_CODEX_MODEL,
        description="Codex (--profile fasthub, gpt-6.3-astra) 工程排障与脚本改造",
        best_for="修复 tools/ 脚本与单测、处理 FFmpeg/导出报错、编排复杂动效卡片 cards.json",
    ),
    "research-grok": WorkerPreset(
        name="research-grok",
        worker="grok",
        proxy_mode="inherit",
        description="Grok Build（保留代理 + 实时联网）外网情报与热点调研",
        best_for="选题前期调研、赛事（如箱根/马拉松）与科技/金融实时新闻核实、外网/社媒一手信源检索",
    ),
}


@dataclass
class RunSpec:
    worker: str
    prompt: str
    role: str = "task"
    preset: str | None = None
    profile: str | None = None
    model: str | None = None
    effort: str | None = None
    proxy_mode: str = "auto"
    cwd: Path = field(default_factory=Path.cwd)
    add_dirs: list[Path] = field(default_factory=list)
    images: list[Path] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)
    output_format: str | None = None
    extra_args: list[str] = field(default_factory=list)
    timeout_sec: int = DEFAULT_TIMEOUT_SEC
    media_dir: Path | None = None
    episode_dir: Path | None = None
    trace_dir: Path | None = None
    out_path: Path | None = None
    caller: str | None = None
    log_timeline_enabled: bool = True
    timeline_step: str | None = None
    binary: str | None = None
    session_id: str | None = None
    resume_session_id: str | None = None
    parent_run_id: str | None = None


def _sanitize_token(raw: str, fallback: str = "task") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(raw).strip()).strip("-.")
    return cleaned[:40] if cleaned else fallback


def _md_cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def resolve_proxy_mode(worker: str, requested: str) -> str:
    if requested not in PROXY_MODES:
        raise ValueError(f"Unsupported proxy_mode: {requested!r}; expected one of {PROXY_MODES}")
    if requested == "auto":
        return DEFAULT_PROXY_POLICY[worker]
    return requested


def build_subprocess_env(
    worker: str,
    proxy_mode: str,
    base_env: dict[str, str] | None = None,
) -> tuple[dict[str, str], str, list[str]]:
    """Build subprocess environment according to resolved proxy policy.

    Returns (env, applied_mode, cleared_keys).
    """
    env = dict(os.environ if base_env is None else base_env)
    applied = resolve_proxy_mode(worker, proxy_mode)
    cleared: list[str] = []
    if applied == "clear":
        for key in PROXY_ENV_KEYS:
            if key in env:
                env.pop(key, None)
                cleared.append(key)
        env["NO_PROXY"] = "*"
        env["no_proxy"] = "*"
    return env, applied, cleared


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for p in paths:
        rp = str(p.expanduser().resolve())
        if rp not in seen:
            seen.add(rp)
            out.append(Path(rp))
    return out


def validate_run_dir(workers_root: Path, run_id: str) -> Path:
    """Safely resolve `<workers_root>/<run_id>` and reject path traversal."""
    if not _SAFE_RUN_ID_RE.match(run_id) or ".." in run_id:
        raise ValueError(f"Invalid run_id: {run_id!r}")
    root_resolved = workers_root.expanduser().resolve()
    candidate = (root_resolved / run_id).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"run_id escapes trace root: {run_id!r}") from exc
    if candidate == root_resolved:
        raise ValueError(f"Invalid run_id: {run_id!r}")
    return candidate


def build_worker_command(
    spec: RunSpec,
    *,
    prompt_file: Path,
    codex_last_msg_path: Path,
) -> list[str]:
    """Construct full-permission, strictly non-interactive CLI argv (fresh or resume)."""
    worker = spec.worker
    if worker not in SUPPORTED_WORKERS:
        raise ValueError(f"Unsupported worker {worker!r}; expected one of {SUPPORTED_WORKERS}")
    if spec.disallowed_tools and worker not in DISALLOWED_TOOLS_WORKERS:
        raise ValueError(
            f"--disallowed-tools is only supported on {DISALLOWED_TOOLS_WORKERS}, not {worker!r}"
        )

    bin_name = spec.binary or worker
    cwd_str = str(spec.cwd.expanduser().resolve())
    add_dirs = _dedupe_paths(spec.add_dirs)
    resume_sid = spec.resume_session_id

    if worker == "codex":
        profile = DEFAULT_CODEX_PROFILE if spec.profile is None else spec.profile
        model = DEFAULT_CODEX_MODEL if spec.model is None else spec.model

        if resume_sid:
            # `codex --profile <p> exec resume ... -- <session_id> <prompt>`
            # Note: `codex exec resume` does not accept -C / --add-dir / --color; cwd is set on subprocess.
            cmd = [bin_name]
            if profile:
                cmd += ["--profile", profile]
            cmd += ["exec", "resume"]
            if model:
                cmd += ["--model", model]
            if spec.effort:
                cmd += ["--effort", spec.effort]
            cmd += [
                "--dangerously-bypass-approvals-and-sandbox",
                "--skip-git-repo-check",
                "-o",
                str(codex_last_msg_path),
            ]
            for img in _dedupe_paths(spec.images):
                cmd += ["--image", str(img)]
            if spec.output_format == "json":
                cmd.append("--json")
            cmd += list(spec.extra_args)
            cmd += ["--", resume_sid, spec.prompt]
            return cmd

        cmd = [bin_name, "exec"]
        if profile:
            cmd += ["--profile", profile]
        if model:
            cmd += ["--model", model]
        if spec.effort:
            cmd += ["--effort", spec.effort]
        cmd += [
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "--color",
            "never",
            "-C",
            cwd_str,
            "-o",
            str(codex_last_msg_path),
        ]
        for d in add_dirs:
            cmd += ["--add-dir", str(d)]
        for img in _dedupe_paths(spec.images):
            cmd += ["--image", str(img)]
        if spec.output_format == "json":
            cmd.append("--json")
        cmd += list(spec.extra_args)
        cmd += ["--", spec.prompt]
        return cmd

    if worker == "claude":
        cmd = [bin_name, "-p", "--dangerously-skip-permissions"]
        if resume_sid:
            cmd += ["--resume", resume_sid]
        elif spec.session_id:
            cmd += ["--session-id", spec.session_id]
        if spec.model:
            cmd += ["--model", spec.model]
        if spec.effort:
            cmd += ["--effort", spec.effort]
        if spec.output_format:
            cmd += ["--output-format", spec.output_format]
        for d in add_dirs:
            cmd += ["--add-dir", str(d)]
        if spec.disallowed_tools:
            cmd += ["--disallowedTools", ",".join(spec.disallowed_tools)]
        cmd += list(spec.extra_args)
        # Always separate variadic options from the positional prompt with `--`.
        cmd += ["--", spec.prompt]
        return cmd

    if worker == "grok":
        cmd = [
            bin_name,
            "--always-approve",
            "--permission-mode",
            "bypassPermissions",
            "--sandbox",
            "disabled",
            "--cwd",
            cwd_str,
        ]
        if resume_sid:
            cmd += ["--resume", resume_sid]
        elif spec.session_id:
            cmd += ["--session-id", spec.session_id]
        if spec.model:
            cmd += ["--model", spec.model]
        if spec.effort:
            cmd += ["--reasoning-effort", spec.effort]
        if spec.output_format:
            cmd += ["--output-format", spec.output_format]
        # Note: grok's session backend rejects --add-dir ("additionalDirectories is not supported");
        # with --sandbox disabled + --always-approve, it already has full access from --cwd.
        if spec.disallowed_tools:
            cmd += ["--disallowed-tools", ",".join(spec.disallowed_tools)]
        cmd += list(spec.extra_args)
        cmd += ["--prompt-file", str(prompt_file)]
        return cmd

    if worker == "agy":
        cmd = [
            bin_name,
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ]
        if resume_sid:
            cmd += ["--resume", resume_sid]
        if spec.model:
            cmd += ["--model", spec.model]
        if spec.effort:
            cmd += ["--effort", spec.effort]
        # Default to `--output-format json` internally so we reliably capture `conversation_id`
        # and token usage while still writing clean `response` text to `output.txt`.
        agy_fmt = spec.output_format or "json"
        cmd += ["--output-format", agy_fmt]
        for d in add_dirs:
            cmd += ["--add-dir", str(d)]
        cmd += list(spec.extra_args)
        cmd += ["-p", spec.prompt]
        return cmd

    raise AssertionError(f"Unhandled worker: {worker}")


def _extract_agy_json(raw_stdout: str) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """Parse AGY `--output-format json` output -> (response_text, conversation_id, usage)."""
    text = raw_stdout.strip()
    if not text:
        return None, None, None

    def _from_dict(obj: Any) -> tuple[str | None, str | None, dict[str, Any] | None] | None:
        if not isinstance(obj, dict):
            return None
        cid = (
            obj.get("conversation_id")
            or obj.get("conversationId")
            or obj.get("session_id")
            or obj.get("sessionId")
        )
        resp = obj.get("response")
        if cid is None and resp is None:
            return None
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
        return (str(resp) if resp is not None else None), (str(cid) if cid else None), usage

    # 1. Exact whole-document JSON (standard case)
    try:
        parsed = _from_dict(json.loads(text))
        if parsed is not None:
            return parsed
    except json.JSONDecodeError:
        pass

    # 2. Fallback: scan lines from bottom for a standalone JSON envelope line (tolerates leading logs)
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{") or not stripped.endswith("}"):
            continue
        try:
            parsed = _from_dict(json.loads(stripped))
        except json.JSONDecodeError:
            continue
        if parsed is not None:
            return parsed

    return None, None, None


def _extract_codex_session_id(stdout_text: str, stderr_text: str) -> str | None:
    # Codex prints its session header on stderr; prefer stderr to avoid matching model body text.
    m = _CODEX_SESSION_LINE_RE.search(stderr_text)
    if m:
        return m.group(1)
    m = _CODEX_SESSION_LINE_RE.search(stdout_text)
    return m.group(1) if m else None


def _detect_caller(explicit: str | None) -> str:
    if explicit:
        return explicit
    for key, label in (
        ("ANTIGRAVITY_SOURCE_METADATA", "agy"),
        ("CLAUDECODE", "claude"),
        ("CODEX_THREAD_ID", "codex"),
        ("CODEX_HOME", "codex-env"),
        ("GROK_SESSION_ID", "grok"),
    ):
        if os.environ.get(key):
            return label
    return "manual"


def _git_head_short(cwd: Path) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(cwd),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
        ).strip()
        return out or None
    except Exception:
        return None


def resolve_trace_paths(spec: RunSpec) -> tuple[Path, Path, Path]:
    """Return (workers_root_dir, index_json_path, index_md_path)."""
    if spec.trace_dir is not None:
        base = spec.trace_dir.expanduser().resolve()
        return base / "workers", base / "workers-trace.json", base / "workers-trace.md"
    if spec.media_dir is not None:
        logs = spec.media_dir.expanduser().resolve() / "logs"
        return logs / "workers", logs / "workers-trace.json", logs / "workers-trace.md"
    base = DEFAULT_FALLBACK_TRACE_ROOT.resolve()
    return base / "workers", base / "workers-trace.json", base / "workers-trace.md"


def make_run_id(worker: str, role: str, now: datetime | None = None) -> str:
    moment = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    stamp = moment.strftime("%Y%m%d-%H%M%S")
    w = _sanitize_token(worker, "worker")
    r = _sanitize_token(role, "task")
    suffix = uuid.uuid4().hex[:6]
    return f"{stamp}-{w}-{r}-{suffix}"


def _allocate_run_dir(workers_root: Path, worker: str, role: str, now: datetime) -> tuple[str, Path]:
    """Atomically allocate a unique `<workers_root>/<run_id>` directory."""
    workers_root.mkdir(parents=True, exist_ok=True)
    for _ in range(16):
        run_id = make_run_id(worker, role, now=now)
        run_dir = workers_root / run_id
        try:
            run_dir.mkdir(exist_ok=False)
            return run_id, run_dir
        except FileExistsError:
            continue
    raise RuntimeError(f"Failed to allocate unique run directory under {workers_root}")


def _format_command_for_log(argv: list[str], prompt: str, prompt_file: Path) -> str:
    redacted = [f"<PROMPT:{prompt_file.name}>" if tok == prompt else tok for tok in argv]
    return " ".join(shlex.quote(x) for x in redacted)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _render_trace_markdown(records: list[dict[str, Any]]) -> str:
    lines = [
        "# Worker Runs Trace",
        "",
        "| Run ID | 开始时间 | Worker | Role | Model / Profile | Proxy | Session | Parent | 耗时 | 状态 | Output |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for rec in records:
        model_col = rec.get("model") or "(default)"
        if rec.get("profile"):
            model_col = f"{rec['profile']}/{model_col}"
        status = rec.get("status", "unknown")
        rc = rec.get("returncode")
        status_str = f"{status} (rc={rc})" if rc is not None else status
        elapsed = rec.get("elapsed_sec")
        elapsed_str = f"{elapsed:.1f}s" if isinstance(elapsed, (int, float)) else "-"
        out_rel = rec.get("output_rel") or rec.get("output_path") or "-"
        sid = rec.get("session_id")
        sid_short = f"`{_md_cell(sid[:8])}`" if sid else "-"
        parent = rec.get("parent_run_id")
        parent_str = f"`{_md_cell(parent)}`" if parent else "-"
        lines.append(
            f"| `{_md_cell(rec.get('run_id', '-'))}` | {_md_cell(rec.get('started_at', '-'))} | "
            f"`{_md_cell(rec.get('worker', '-'))}` | `{_md_cell(rec.get('role', '-'))}` | "
            f"`{_md_cell(model_col)}` | `{_md_cell(rec.get('proxy_mode_applied', '-'))}` | "
            f"{sid_short} | {parent_str} | "
            f"{elapsed_str} | {_md_cell(status_str)} | `{_md_cell(out_rel)}` |"
        )
    lines.append("")
    return "\n".join(lines)


def append_trace_index(
    index_json: Path,
    index_md: Path,
    summary: dict[str, Any],
) -> None:
    """Atomically append a worker run summary to JSON and Markdown indexes.

    If an existing JSON index is corrupted, preserve it as `.corrupt-<ts>.json.bak`
    instead of silently overwriting history.
    """
    index_json.parent.mkdir(parents=True, exist_ok=True)
    lock_path = index_json.with_suffix(".lock")
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            records: list[dict[str, Any]] = []
            if index_json.is_file():
                try:
                    loaded = json.loads(index_json.read_text(encoding="utf-8"))
                    if not isinstance(loaded, list):
                        raise ValueError("workers-trace.json root is not a JSON list")
                    records = loaded
                except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
                    stamp = datetime.now(SHANGHAI).strftime("%Y%m%d-%H%M%S")
                    backup = index_json.with_name(f"{index_json.stem}.corrupt-{stamp}.json.bak")
                    shutil.copy2(index_json, backup)
                    print(
                        f"[run_worker] warning: corrupted trace index {index_json} backed up to {backup} ({exc})",
                        file=sys.stderr,
                    )
                    records = []
            records.append(summary)
            tmp_json = index_json.with_suffix(".json.tmp")
            tmp_json.write_text(
                json.dumps(records, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            tmp_json.replace(index_json)

            tmp_md = index_md.with_suffix(".md.tmp")
            tmp_md.write_text(_render_trace_markdown(records), encoding="utf-8")
            tmp_md.replace(index_md)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _kill_process_group(pgid: int, proc: subprocess.Popen[str]) -> None:
    """Terminate and forcefully kill an entire subprocess group."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    # Unconditionally SIGKILL the process group in case leader exited while grandchildren remain.
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def _run_subprocess_group(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_sec: int,
) -> tuple[int, str, str, bool]:
    """Run argv in its own process group, UTF-8 safe, reaping the group on timeout or interrupt."""
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    pgid = proc.pid
    try:
        stdout_text, stderr_text = proc.communicate(timeout=timeout_sec)
        return proc.returncode, stdout_text or "", stderr_text or "", False
    except subprocess.TimeoutExpired:
        _kill_process_group(pgid, proc)
        try:
            stdout_text, stderr_text = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            stdout_text, stderr_text = "", ""
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
        stderr_out = ((stderr_text or "") + f"\n[run_worker] timed out after {timeout_sec}s\n").lstrip("\n")
        return 124, stdout_text or "", stderr_out, True
    except BaseException:
        if proc.poll() is None:
            _kill_process_group(pgid, proc)
        raise


def execute_worker(spec: RunSpec, *, dry_run: bool = False) -> dict[str, Any]:
    """Execute (or resume) a worker non-interactively with full traceability."""
    cwd = spec.cwd.expanduser().resolve()
    workers_root, index_json, index_md = resolve_trace_paths(spec)

    # Ensure media_dir and episode_dir are accessible if supplied
    effective_add_dirs = list(spec.add_dirs)
    if spec.media_dir is not None:
        effective_add_dirs.append(spec.media_dir)
    if spec.episode_dir is not None:
        effective_add_dirs.append(spec.episode_dir)

    # For claude & grok fresh runs, pre-assign a deterministic UUID4 session_id so every
    # completed run is guaranteed resumable via `run_worker.py resume <run_id>`.
    assigned_session_id = spec.session_id
    if not spec.resume_session_id and not assigned_session_id and spec.worker in ("claude", "grok"):
        assigned_session_id = str(uuid.uuid4())

    spec = RunSpec(
        **{
            **asdict(spec),
            "cwd": cwd,
            "add_dirs": _dedupe_paths(effective_add_dirs),
            "images": _dedupe_paths(spec.images),
            "session_id": assigned_session_id,
        }
    )

    now_start = datetime.now(SHANGHAI)
    env, applied_proxy, cleared_proxy = build_subprocess_env(spec.worker, spec.proxy_mode)

    effective_profile = (
        (DEFAULT_CODEX_PROFILE if spec.profile is None else spec.profile)
        if spec.worker == "codex"
        else spec.profile
    )
    effective_model = (
        (DEFAULT_CODEX_MODEL if spec.model is None else spec.model)
        if spec.worker == "codex"
        else spec.model
    )

    if dry_run:
        run_id = make_run_id(spec.worker, spec.role, now=now_start)
        run_dir = workers_root / run_id
        prompt_file = run_dir / "prompt.txt"
        output_file = run_dir / "output.txt"
        argv = build_worker_command(
            spec,
            prompt_file=prompt_file,
            codex_last_msg_path=output_file,
        )
        return {
            "dry_run": True,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "worker": spec.worker,
            "preset": spec.preset,
            "role": spec.role,
            "profile": effective_profile,
            "model": effective_model,
            "effort": spec.effort,
            "output_format": spec.output_format,
            "timeout_sec": spec.timeout_sec,
            "session_id": spec.resume_session_id or assigned_session_id,
            "is_resume": bool(spec.resume_session_id),
            "parent_run_id": spec.parent_run_id,
            "proxy_mode_requested": spec.proxy_mode,
            "proxy_mode_applied": applied_proxy,
            "cleared_proxy_vars": cleared_proxy,
            "cwd": str(cwd),
            "command": _format_command_for_log(argv, spec.prompt, prompt_file),
            "argv": argv,
        }

    # Validate command construction and executable before allocating trace dir or writing timeline START.
    probe_dir = workers_root / "probe"
    probe_argv = build_worker_command(
        spec,
        prompt_file=probe_dir / "prompt.txt",
        codex_last_msg_path=probe_dir / "output.txt",
    )
    bin_path = shutil.which(probe_argv[0])
    if not bin_path:
        raise FileNotFoundError(f"Worker CLI not found on PATH: {probe_argv[0]!r}")

    run_id, run_dir = _allocate_run_dir(workers_root, spec.worker, spec.role, now=now_start)
    prompt_file = run_dir / "prompt.txt"
    stdout_file = run_dir / "stdout.txt"
    stderr_file = run_dir / "stderr.txt"
    output_file = run_dir / "output.txt"
    meta_file = run_dir / "meta.json"

    argv = build_worker_command(
        spec,
        prompt_file=prompt_file,
        codex_last_msg_path=output_file,
    )
    cmd_preview = _format_command_for_log(argv, spec.prompt, prompt_file)
    prompt_file.write_text(spec.prompt, encoding="utf-8")

    step_prefix = "worker-resume" if spec.resume_session_id else "worker"
    timeline_step = spec.timeline_step or f"{step_prefix}-{_sanitize_token(spec.worker)}-{_sanitize_token(spec.role)}"
    use_timeline = bool(spec.media_dir and spec.log_timeline_enabled)
    if use_timeline and spec.media_dir is not None:
        try:
            log_timeline.start(spec.media_dir, timeline_step, now=now_start)
        except Exception:
            pass

    t0 = time.monotonic()
    timed_out = False
    stdout_text = ""
    stderr_text = ""
    returncode: int

    try:
        returncode, stdout_text, stderr_text, timed_out = _run_subprocess_group(
            argv,
            cwd=cwd,
            env=env,
            timeout_sec=spec.timeout_sec,
        )
    except Exception as exc:
        returncode = 1
        stderr_text = f"[run_worker] subprocess error: {type(exc).__name__}: {exc}\n"

    elapsed = round(time.monotonic() - t0, 2)
    now_end = datetime.now(SHANGHAI)

    stdout_file.write_text(stdout_text, encoding="utf-8")
    stderr_file.write_text(stderr_text, encoding="utf-8")

    # Extract final clean output, native session_id, and optional usage metadata
    captured_session_id: str | None = spec.resume_session_id or assigned_session_id
    usage: dict[str, Any] | None = None

    if spec.worker == "codex":
        parsed_sid = _extract_codex_session_id(stdout_text, stderr_text)
        if parsed_sid:
            captured_session_id = parsed_sid
        last_msg = (
            output_file.read_text(encoding="utf-8", errors="replace")
            if output_file.is_file()
            else ""
        )
        if last_msg.strip():
            final_output = last_msg
        else:
            final_output = stdout_text
            output_file.write_text(final_output, encoding="utf-8")
    elif spec.worker == "agy":
        resp_text, cid, agy_usage = _extract_agy_json(stdout_text)
        if cid:
            captured_session_id = cid
        if agy_usage:
            usage = agy_usage
        if spec.output_format == "json":
            final_output = stdout_text
        elif resp_text is not None:
            final_output = resp_text
        else:
            final_output = stdout_text
        output_file.write_text(final_output, encoding="utf-8")
    else:
        final_output = stdout_text
        output_file.write_text(final_output, encoding="utf-8")

    if spec.out_path is not None:
        out_dest = spec.out_path.expanduser().resolve()
        out_dest.parent.mkdir(parents=True, exist_ok=True)
        out_dest.write_text(final_output, encoding="utf-8")

    status = "timeout" if timed_out else ("ok" if returncode == 0 else "fail")

    try:
        output_rel = str(output_file.relative_to(index_json.parent))
    except ValueError:
        output_rel = str(output_file)

    meta: dict[str, Any] = {
        "run_id": run_id,
        "parent_run_id": spec.parent_run_id,
        "is_resume": bool(spec.resume_session_id),
        "session_id": captured_session_id,
        "status": status,
        "returncode": returncode,
        "timed_out": timed_out,
        "worker": spec.worker,
        "preset": spec.preset,
        "role": spec.role,
        "caller": _detect_caller(spec.caller),
        "binary": bin_path,
        "profile": effective_profile,
        "model": effective_model,
        "effort": spec.effort,
        "output_format": spec.output_format,
        "proxy_mode_requested": spec.proxy_mode,
        "proxy_mode_applied": applied_proxy,
        "cleared_proxy_vars": cleared_proxy,
        "cwd": str(cwd),
        "git_head": _git_head_short(cwd),
        "add_dirs": [str(p) for p in spec.add_dirs],
        "images": [str(p) for p in spec.images],
        "disallowed_tools": list(spec.disallowed_tools),
        "media_dir": str(spec.media_dir.expanduser().resolve()) if spec.media_dir else None,
        "episode_dir": str(spec.episode_dir.expanduser().resolve()) if spec.episode_dir else None,
        "started_at": now_start.strftime("%Y-%m-%d %H:%M:%S"),
        "finished_at": now_end.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": elapsed,
        "timeout_sec": spec.timeout_sec,
        "command": cmd_preview,
        "prompt_path": str(prompt_file),
        "prompt_sha256": _sha256_text(spec.prompt),
        "stdout_path": str(stdout_file),
        "stderr_path": str(stderr_file),
        "output_path": str(output_file),
        "output_rel": output_rel,
        "copied_out_path": str(spec.out_path.expanduser().resolve()) if spec.out_path else None,
        "stdout_bytes": len(stdout_text.encode("utf-8")),
        "stderr_bytes": len(stderr_text.encode("utf-8")),
        "output_bytes": len(final_output.encode("utf-8")),
        "output_sha256": _sha256_text(final_output),
        "usage": usage,
        "timeline_step": timeline_step if use_timeline else None,
    }
    meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = {
        "run_id": run_id,
        "parent_run_id": spec.parent_run_id,
        "session_id": captured_session_id,
        "started_at": meta["started_at"],
        "finished_at": meta["finished_at"],
        "elapsed_sec": elapsed,
        "worker": spec.worker,
        "preset": spec.preset,
        "role": spec.role,
        "profile": effective_profile,
        "model": effective_model,
        "proxy_mode_applied": applied_proxy,
        "status": status,
        "returncode": returncode,
        "output_rel": output_rel,
        "output_path": str(output_file),
        "meta_path": str(meta_file),
    }
    append_trace_index(index_json, index_md, summary)

    if use_timeline and spec.media_dir is not None:
        sid_note = f" sid={captured_session_id[:8]}" if captured_session_id else ""
        parent_note = f" parent={spec.parent_run_id}" if spec.parent_run_id else ""
        note = f"run_id={run_id} model={effective_model or 'default'} proxy={applied_proxy}{sid_note}{parent_note}"
        try:
            if returncode == 0:
                log_timeline.end(spec.media_dir, timeline_step, rc=0, note=note, now=now_end)
            else:
                err_hint = (stderr_text.strip() or final_output.strip()).splitlines()
                tail = err_hint[-1][:80] if err_hint else ""
                fail_note = f"{note} {tail}".strip()
                log_timeline.fail(spec.media_dir, timeline_step, rc=returncode, note=fail_note, now=now_end)
        except Exception:
            pass

    return {
        **meta,
        "output": final_output,
        "index_json": str(index_json),
        "index_md": str(index_md),
    }


def _read_prompt_arg(args: argparse.Namespace) -> str:
    if args.prompt and args.prompt_file:
        raise SystemExit("Specify either --prompt or --prompt-file, not both.")
    if args.prompt_file:
        return Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
    if args.prompt:
        return args.prompt
    raise SystemExit("Must specify --prompt or --prompt-file.")


def _apply_preset(args: argparse.Namespace) -> RunSpec:
    preset_obj: WorkerPreset | None = None
    if args.preset:
        if args.preset not in PRESETS:
            raise SystemExit(f"Unknown preset: {args.preset!r}. Run `presets` subcommand to list.")
        preset_obj = PRESETS[args.preset]

    worker = args.worker or (preset_obj.worker if preset_obj else None)
    if not worker:
        raise SystemExit("Must specify --worker or --preset.")

    prompt = _read_prompt_arg(args)
    profile = args.profile if args.profile is not None else (preset_obj.profile if preset_obj else None)
    model = args.model if args.model is not None else (preset_obj.model if preset_obj else None)
    effort = args.effort if args.effort is not None else (preset_obj.effort if preset_obj else None)
    proxy_mode = args.proxy_mode if args.proxy_mode is not None else (preset_obj.proxy_mode if preset_obj else "auto")
    timeout_sec = args.timeout if args.timeout is not None else DEFAULT_TIMEOUT_SEC

    disallowed: list[str] = []
    if preset_obj and preset_obj.disallowed_tools:
        disallowed.extend(preset_obj.disallowed_tools)
    if args.disallowed_tools:
        for item in args.disallowed_tools:
            for part in item.split(","):
                part = part.strip()
                if part and part not in disallowed:
                    disallowed.append(part)

    return RunSpec(
        worker=worker,
        prompt=prompt,
        role=args.role or (preset_obj.name if preset_obj else worker),
        preset=preset_obj.name if preset_obj else None,
        profile=profile,
        model=model,
        effort=effort,
        proxy_mode=proxy_mode,
        cwd=Path(args.cwd) if args.cwd else Path.cwd(),
        add_dirs=[Path(d) for d in (args.add_dir or [])],
        images=[Path(i) for i in (args.image or [])],
        disallowed_tools=disallowed,
        output_format=args.output_format,
        extra_args=list(args.extra_arg or []),
        timeout_sec=timeout_sec,
        media_dir=Path(args.media_dir) if args.media_dir else None,
        episode_dir=Path(args.episode_dir) if args.episode_dir else None,
        trace_dir=Path(args.trace_dir) if args.trace_dir else None,
        out_path=Path(args.out) if args.out else None,
        caller=args.caller,
        log_timeline_enabled=not args.no_timeline,
        timeline_step=args.timeline_step,
        binary=args.binary,
    )


def build_resume_spec(
    parent_run_id: str,
    prompt: str,
    *,
    media_dir: Path | None = None,
    trace_dir: Path | None = None,
    overrides: dict[str, Any] | None = None,
) -> RunSpec:
    """Load parent run's meta.json and build a chained resume RunSpec."""
    probe = RunSpec(worker="codex", prompt="", media_dir=media_dir, trace_dir=trace_dir)
    workers_root, _, _ = resolve_trace_paths(probe)
    parent_dir = validate_run_dir(workers_root, parent_run_id)
    meta_file = parent_dir / "meta.json"
    if not meta_file.is_file():
        raise FileNotFoundError(f"Parent run not found: {meta_file}")
    parent = json.loads(meta_file.read_text(encoding="utf-8"))

    session_id = parent.get("session_id")
    if not session_id:
        raise ValueError(
            f"Parent run {parent_run_id!r} has no recorded session_id and cannot be resumed."
        )

    ov = overrides or {}
    worker = parent["worker"]
    parent_media = Path(parent["media_dir"]) if parent.get("media_dir") else None
    parent_episode = Path(parent["episode_dir"]) if parent.get("episode_dir") else None

    disallowed = list(parent.get("disallowed_tools") or [])
    if ov.get("disallowed_tools"):
        for item in ov["disallowed_tools"]:
            for part in item.split(","):
                part = part.strip()
                if part and part not in disallowed:
                    disallowed.append(part)

    add_dirs = [Path(d) for d in (parent.get("add_dirs") or [])]
    for d in ov.get("add_dirs") or []:
        add_dirs.append(Path(d))

    timeout_ov = ov.get("timeout_sec")
    effective_timeout = (
        int(timeout_ov)
        if timeout_ov is not None
        else int(parent.get("timeout_sec") or DEFAULT_TIMEOUT_SEC)
    )

    output_fmt_ov = ov.get("output_format")
    effective_output_fmt = (
        output_fmt_ov if output_fmt_ov is not None else parent.get("output_format")
    )

    return RunSpec(
        worker=worker,
        prompt=prompt,
        role=ov.get("role") or parent.get("role") or worker,
        preset=parent.get("preset"),
        profile=ov["profile"] if ov.get("profile") is not None else parent.get("profile"),
        model=ov["model"] if ov.get("model") is not None else parent.get("model"),
        effort=ov["effort"] if ov.get("effort") is not None else parent.get("effort"),
        proxy_mode=ov.get("proxy_mode") or parent.get("proxy_mode_requested") or "auto",
        cwd=Path(ov["cwd"]) if ov.get("cwd") else Path(parent.get("cwd") or Path.cwd()),
        add_dirs=add_dirs,
        images=[Path(i) for i in (ov.get("images") or [])],
        disallowed_tools=disallowed,
        output_format=effective_output_fmt,
        extra_args=list(ov.get("extra_args") or []),
        timeout_sec=effective_timeout,
        media_dir=media_dir or parent_media,
        episode_dir=Path(ov["episode_dir"]) if ov.get("episode_dir") else parent_episode,
        trace_dir=trace_dir,
        out_path=Path(ov["out_path"]) if ov.get("out_path") else None,
        caller=ov.get("caller") or parent.get("caller"),
        log_timeline_enabled=not ov.get("no_timeline", False),
        timeline_step=ov.get("timeline_step"),
        binary=ov.get("binary"),
        resume_session_id=str(session_id),
        parent_run_id=parent_run_id,
    )


def _cmd_presets(_args: argparse.Namespace) -> int:
    print("Available worker presets:")
    for p in PRESETS.values():
        prof = f" profile={p.profile}" if p.profile else ""
        mod = f" model={p.model}" if p.model else ""
        prx = resolve_proxy_mode(p.worker, p.proxy_mode)
        print(f"  - {p.name:<15} [{p.worker}{prof}{mod} proxy={prx}]")
        print(f"      说明: {p.description}")
        print(f"      适合: {p.best_for}")
    return 0


def _resolve_index_from_args(args: argparse.Namespace) -> tuple[Path, Path]:
    spec = RunSpec(
        worker="codex",
        prompt="",
        media_dir=Path(args.media_dir) if getattr(args, "media_dir", None) else None,
        trace_dir=Path(args.trace_dir) if getattr(args, "trace_dir", None) else None,
    )
    workers_root, index_json, _ = resolve_trace_paths(spec)
    return workers_root, index_json


def _cmd_history(args: argparse.Namespace) -> int:
    _, index_json = _resolve_index_from_args(args)
    if not index_json.is_file():
        print(f"No worker trace index found at {index_json}")
        return 0
    records = json.loads(index_json.read_text(encoding="utf-8"))
    if args.limit and args.limit > 0:
        records = records[-args.limit :]
    print(_render_trace_markdown(records))
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    workers_root, _ = _resolve_index_from_args(args)
    try:
        run_dir = validate_run_dir(workers_root, args.run_id)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    meta_file = run_dir / "meta.json"
    if not meta_file.is_file():
        print(f"Run not found: {meta_file}", file=sys.stderr)
        return 1
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    if args.with_output:
        out_p = run_dir / "output.txt"
        if out_p.is_file():
            print("\n=== OUTPUT ===")
            print(out_p.read_text(encoding="utf-8"))
    if args.with_prompt:
        pr_p = run_dir / "prompt.txt"
        if pr_p.is_file():
            print("\n=== PROMPT ===")
            print(pr_p.read_text(encoding="utf-8"))
    return 0


def _emit_run_result(result: dict[str, Any], *, dry_run: bool, print_json: bool) -> int:
    if dry_run:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if print_json:
        printable = {k: v for k, v in result.items() if k != "output"}
        printable["output_preview"] = result["output"][:400]
        print(json.dumps(printable, ensure_ascii=False, indent=2))
    else:
        sid = result.get("session_id")
        sid_part = f" sid={sid[:8]}" if sid else ""
        parent = result.get("parent_run_id")
        parent_part = f" parent={parent}" if parent else ""
        print(
            f"[worker:{result['run_id']}] status={result['status']} rc={result['returncode']} "
            f"elapsed={result['elapsed_sec']}s proxy={result['proxy_mode_applied']}"
            f"{sid_part}{parent_part} trace={result['output_path']}",
            file=sys.stderr,
        )
        if result["output"]:
            sys.stdout.write(result["output"])
            if not result["output"].endswith("\n"):
                sys.stdout.write("\n")
    return 0 if result["returncode"] == 0 else int(result["returncode"])


def _cmd_run(args: argparse.Namespace) -> int:
    spec = _apply_preset(args)
    result = execute_worker(spec, dry_run=args.dry_run)
    return _emit_run_result(result, dry_run=args.dry_run, print_json=args.print_json)


def _cmd_resume(args: argparse.Namespace) -> int:
    prompt = _read_prompt_arg(args)
    spec = build_resume_spec(
        args.run_id,
        prompt,
        media_dir=Path(args.media_dir) if args.media_dir else None,
        trace_dir=Path(args.trace_dir) if args.trace_dir else None,
        overrides={
            "role": args.role,
            "profile": args.profile,
            "model": args.model,
            "effort": args.effort,
            "proxy_mode": args.proxy_mode,
            "cwd": args.cwd,
            "add_dirs": args.add_dir,
            "images": args.image,
            "disallowed_tools": args.disallowed_tools,
            "output_format": args.output_format,
            "extra_args": args.extra_arg,
            "timeout_sec": args.timeout,
            "episode_dir": args.episode_dir,
            "out_path": args.out,
            "caller": args.caller,
            "no_timeline": args.no_timeline,
            "timeline_step": args.timeline_step,
            "binary": args.binary,
        },
    )
    result = execute_worker(spec, dry_run=args.dry_run)
    return _emit_run_result(result, dry_run=args.dry_run, print_json=args.print_json)


def _add_shared_exec_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--role", help="Logical role label for trace & timeline (e.g. final-qc, code-review)")
    p.add_argument("--prompt", help="Prompt text")
    p.add_argument("--prompt-file", help="Path to UTF-8 prompt file")
    p.add_argument("--profile", default=None, help="Profile name (codex default: fasthub; pass '' to disable)")
    p.add_argument("--model", default=None, help="Model override (codex default: gpt-6.3-astra)")
    p.add_argument("--effort", default=None, help="Reasoning effort override (low/medium/high/xhigh/max)")
    p.add_argument(
        "--proxy-mode",
        choices=PROXY_MODES,
        default=None,
        help="Proxy env policy: auto (claude=clear, others=inherit), inherit, or clear",
    )
    p.add_argument("--cwd", help="Working directory for the worker (default: current directory)")
    p.add_argument("--add-dir", action="append", help="Extra directory to expose to worker (repeatable)")
    p.add_argument("--image", action="append", help="Image attachment for codex (repeatable)")
    p.add_argument(
        "--disallowed-tools",
        action="append",
        help="Comma-separated tools to disable (claude/grok only; repeatable)",
    )
    p.add_argument("--output-format", help="Backend output format (e.g. text/plain/json)")
    p.add_argument("--extra-arg", action="append", help="Extra raw CLI argument passed through (repeatable)")
    p.add_argument(
        "--timeout",
        type=int,
        default=None,
        help=f"Timeout in seconds (run default: {DEFAULT_TIMEOUT_SEC}; resume inherits parent timeout)",
    )
    p.add_argument("--media-dir", help="Episode media dir; traces go to <media_dir>/logs/workers/")
    p.add_argument("--episode-dir", help="Episode repo dir (auto-added to --add-dir and recorded in trace)")
    p.add_argument("--trace-dir", help="Custom trace root directory (overrides --media-dir trace location)")
    p.add_argument("--out", help="Also write clean worker output to this path")
    p.add_argument("--caller", help="Main controller label (auto-detected if omitted)")
    p.add_argument("--timeline-step", help="Custom timeline step name (default: worker-<worker>-<role>)")
    p.add_argument("--no-timeline", action="store_true", help="Do not append START/END/FAIL to logs/timeline.txt")
    p.add_argument("--binary", help="Override CLI executable path (mainly for testing)")
    p.add_argument("--dry-run", action="store_true", help="Print resolved command & env policy without running")
    p.add_argument("--print-json", action="store_true", help="Print run metadata JSON to stdout instead of raw output")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Unified non-interactive full-permission traceable & resumable subagent CLI dispatcher.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_presets = sub.add_parser("presets", help="List built-in worker presets and recommended uses")
    p_presets.set_defaults(func=_cmd_presets)

    p_run = sub.add_parser("run", help="Run a worker CLI non-interactively with full permissions and trace logging")
    p_run.add_argument("--worker", choices=SUPPORTED_WORKERS, help="Backend CLI worker")
    p_run.add_argument("--preset", choices=sorted(PRESETS.keys()), help="Named worker preset (sets defaults)")
    _add_shared_exec_args(p_run)
    p_run.set_defaults(func=_cmd_run)

    p_resume = sub.add_parser(
        "resume",
        help="Resume a completed worker run by run_id (chains parent_run_id and reuses native session_id)",
    )
    p_resume.add_argument("run_id", help="Previous run_id to resume")
    _add_shared_exec_args(p_resume)
    p_resume.set_defaults(func=_cmd_resume)

    p_hist = sub.add_parser("history", help="Show worker trace history table")
    p_hist.add_argument("--media-dir", help="Episode media dir")
    p_hist.add_argument("--trace-dir", help="Custom trace root dir")
    p_hist.add_argument("--limit", type=int, default=0, help="Show only the last N runs")
    p_hist.set_defaults(func=_cmd_history)

    p_show = sub.add_parser("show", help="Inspect a single historical worker run")
    p_show.add_argument("run_id", help="Run ID from history")
    p_show.add_argument("--media-dir", help="Episode media dir")
    p_show.add_argument("--trace-dir", help="Custom trace root dir")
    p_show.add_argument("--with-output", action="store_true", help="Also print output.txt")
    p_show.add_argument("--with-prompt", action="store_true", help="Also print prompt.txt")
    p_show.set_defaults(func=_cmd_show)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
