"""Flexible discovery of the Python venv that holds gopro-overlay / gopro-dashboard.py."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

DASHBOARD_SCRIPT = "gopro-dashboard.py"


def git_common_repo_root(repo_root: Path) -> Path | None:
    """Resolve the main repository root from a git worktree via --git-common-dir.

    Avoids --path-format=absolute (Git 2.31+) by resolving relative output against repo_root,
    and strips GIT_DIR / GIT_WORK_TREE so inherited git hook env vars cannot hijack discovery.
    """
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")}
    try:
        raw = subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            stderr=subprocess.DEVNULL,
            text=True,
            env=env,
        ).strip()
    except (subprocess.CalledProcessError, OSError):
        return None
    if not raw:
        return None
    git_dir = Path(raw)
    if not git_dir.is_absolute():
        git_dir = (repo_root / git_dir).resolve()
    else:
        git_dir = git_dir.resolve()
    if git_dir.name == ".git":
        return git_dir.parent
    return None


def _pair_in_bin(bin_dir: Path) -> tuple[Path, Path] | None:
    dash = bin_dir / DASHBOARD_SCRIPT
    if not dash.exists():
        return None
    for name in ("python", "python3"):
        py = bin_dir / name
        if py.exists():
            return (py, dash)
    return None


def resolve_gopro_env(
    repo_root: Path,
    *,
    executable: str | Path | None = None,
    virtual_env: str | None = None,
) -> tuple[Path, Path] | None:
    """Locate ``(python_path, gopro_dashboard_script)`` inside a venv that has gopro-overlay.

    Priority (every tier requires both Python and ``gopro-dashboard.py`` in the same bin dir):
      1. Currently running interpreter (preserving symlink path without ``resolve()``)
      2. Active ``VIRTUAL_ENV``
      3. ``repo_root/.venv/bin``
      4. Main repo ``.venv/bin`` discovered via ``git rev-parse --git-common-dir`` (git worktree)
      5. ``gopro-dashboard.py`` on ``PATH`` (checking both raw and resolved parent for pipx symlinks)
    """
    exe = Path(sys.executable if executable is None else executable)
    exe_dash = exe.parent / DASHBOARD_SCRIPT
    if exe.exists() and exe_dash.exists():
        return (exe, exe_dash)

    ve = os.environ.get("VIRTUAL_ENV") if virtual_env is None else virtual_env
    if ve:
        pair = _pair_in_bin(Path(ve) / "bin")
        if pair is not None:
            return pair

    pair = _pair_in_bin(repo_root / ".venv" / "bin")
    if pair is not None:
        return pair

    common_root = git_common_repo_root(repo_root)
    if common_root is not None and common_root.resolve() != repo_root.resolve():
        pair = _pair_in_bin(common_root / ".venv" / "bin")
        if pair is not None:
            return pair

    on_path = shutil.which(DASHBOARD_SCRIPT)
    if on_path:
        raw_path = Path(on_path)
        cand_dirs = (raw_path.resolve().parent,) if raw_path.is_symlink() else (raw_path.parent,)
        for cand_dir in cand_dirs:
            pair = _pair_in_bin(cand_dir)
            if pair is not None:
                return pair

    return None


def resolve_gopro_python(
    repo_root: Path,
    *,
    executable: str | Path | None = None,
    virtual_env: str | None = None,
) -> Path | None:
    pair = resolve_gopro_env(repo_root, executable=executable, virtual_env=virtual_env)
    return pair[0] if pair is not None else None


def resolve_gopro_dashboard(
    repo_root: Path,
    *,
    executable: str | Path | None = None,
    virtual_env: str | None = None,
) -> Path | None:
    pair = resolve_gopro_env(repo_root, executable=executable, virtual_env=virtual_env)
    return pair[1] if pair is not None else None
