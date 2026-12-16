from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import render_running_hud as hud  # noqa: E402
import venv_locate  # noqa: E402


def _make_venv(bin_dir: Path, *, py_name: str = "python", with_dashboard: bool = True) -> tuple[Path, Path]:
    bin_dir.mkdir(parents=True, exist_ok=True)
    py = bin_dir / py_name
    py.write_text("", encoding="utf-8")
    dash = bin_dir / "gopro-dashboard.py"
    if with_dashboard:
        dash.write_text("", encoding="utf-8")
    return py, dash


class TestFlexibleVenvDiscovery(unittest.TestCase):
    def test_empty_local_venv_does_not_block_main_repo_venv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_repo = root / "main-repo"
            worktree = main_repo / ".worktrees" / "ep"
            worktree.mkdir(parents=True)
            # Local worktree has an empty .venv (python only, NO gopro-dashboard.py)
            _make_venv(worktree / ".venv" / "bin", with_dashboard=False)
            # Main repo has a real gopro-overlay .venv
            main_py, main_dash = _make_venv(main_repo / ".venv" / "bin", with_dashboard=True)
            sys_py, _ = _make_venv(root / "sys" / "bin", py_name="python3", with_dashboard=False)

            with (
                patch.object(venv_locate, "git_common_repo_root", return_value=main_repo),
                patch.object(venv_locate.shutil, "which", return_value=None),
            ):
                self.assertEqual(hud.resolve_gopro_python(worktree, executable=sys_py, virtual_env=""), main_py)
                self.assertEqual(venv_locate.resolve_gopro_dashboard(worktree, executable=sys_py, virtual_env=""), main_dash)

    def test_priority_order_with_all_competing_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_repo = root / "main-repo"
            worktree = main_repo / ".worktrees" / "ep"
            worktree.mkdir(parents=True)

            exe_py, _ = _make_venv(root / "exe-venv" / "bin")
            ve_py, _ = _make_venv(root / "ve-venv" / "bin")
            local_py, _ = _make_venv(worktree / ".venv" / "bin")
            main_py, _ = _make_venv(main_repo / ".venv" / "bin")
            path_py, path_dash = _make_venv(root / "path-venv" / "bin")
            plain_py, _ = _make_venv(root / "sys" / "bin", py_name="python3", with_dashboard=False)

            with (
                patch.object(venv_locate, "git_common_repo_root", return_value=main_repo),
                patch.object(venv_locate.shutil, "which", return_value=str(path_dash)),
            ):
                # 1. Current executable wins over VIRTUAL_ENV, local, main, PATH
                self.assertEqual(hud.resolve_gopro_python(worktree, executable=exe_py, virtual_env=str(root / "ve-venv")), exe_py)
                # 2. VIRTUAL_ENV wins over local, main, PATH
                self.assertEqual(hud.resolve_gopro_python(worktree, executable=plain_py, virtual_env=str(root / "ve-venv")), ve_py)
                # 3. Local .venv wins over main, PATH
                self.assertEqual(hud.resolve_gopro_python(worktree, executable=plain_py, virtual_env=""), local_py)
                # 4. Main repo .venv wins over PATH when local lacks dashboard
                (worktree / ".venv" / "bin" / "gopro-dashboard.py").unlink()
                self.assertEqual(hud.resolve_gopro_python(worktree, executable=plain_py, virtual_env=""), main_py)
                # 5. PATH wins when main also lacks dashboard
                (main_repo / ".venv" / "bin" / "gopro-dashboard.py").unlink()
                self.assertEqual(hud.resolve_gopro_python(worktree, executable=plain_py, virtual_env=""), path_py)

    def test_executable_symlink_is_not_resolved_to_system_bin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sys_py, _ = _make_venv(root / "homebrew" / "bin", py_name="python3.10", with_dashboard=False)
            venv_bin = root / "my-venv" / "bin"
            venv_bin.mkdir(parents=True)
            link_py = venv_bin / "python"
            link_py.symlink_to(sys_py)
            venv_dash = venv_bin / "gopro-dashboard.py"
            venv_dash.write_text("", encoding="utf-8")

            pair = venv_locate.resolve_gopro_env(root / "empty-repo", executable=link_py, virtual_env="")
            self.assertEqual(pair, (link_py, venv_dash))

    def test_virtual_env_python3_only_and_missing_dashboard_fallthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            plain_py, _ = _make_venv(root / "sys" / "bin", with_dashboard=False)

            ve_py3, _ = _make_venv(root / "ve3" / "bin", py_name="python3", with_dashboard=True)
            self.assertEqual(hud.resolve_gopro_python(repo, executable=plain_py, virtual_env=str(root / "ve3")), ve_py3)

            # VIRTUAL_ENV without dashboard must fall through to local .venv
            _make_venv(root / "ve-empty" / "bin", with_dashboard=False)
            local_py, _ = _make_venv(repo / ".venv" / "bin", with_dashboard=True)
            self.assertEqual(hud.resolve_gopro_python(repo, executable=plain_py, virtual_env=str(root / "ve-empty")), local_py)

    def test_broken_dashboard_symlink_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            py, _ = _make_venv(repo / ".venv" / "bin", with_dashboard=False)
            (repo / ".venv" / "bin" / "gopro-dashboard.py").symlink_to(root / "does-not-exist")
            plain_py, _ = _make_venv(root / "sys" / "bin", with_dashboard=False)

            with (
                patch.object(venv_locate, "git_common_repo_root", return_value=None),
                patch.object(venv_locate.shutil, "which", return_value=None),
            ):
                self.assertIsNone(hud.resolve_gopro_python(repo, executable=plain_py, virtual_env=""))
                self.assertIsNone(hud.resolve_gopro_python(repo, executable=py, virtual_env=""))

    def test_path_pipx_symlink_resolves_to_target_venv_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "empty"
            repo.mkdir()
            plain_py, _ = _make_venv(root / "sys" / "bin", with_dashboard=False)
            pipx_py, pipx_dash = _make_venv(root / "pipx-venv" / "bin", with_dashboard=True)
            local_bin = root / "local-bin"
            local_bin.mkdir()
            # Decoy python3 in ~/.local/bin must NOT hijack a pipx symlinked gopro-dashboard.py
            (local_bin / "python3").write_text("", encoding="utf-8")
            shim = local_bin / "gopro-dashboard.py"
            shim.symlink_to(pipx_dash)

            with (
                patch.object(venv_locate, "git_common_repo_root", return_value=None),
                patch.object(venv_locate.shutil, "which", return_value=str(shim)),
            ):
                self.assertEqual(hud.resolve_gopro_python(repo, executable=plain_py, virtual_env=""), pipx_py.resolve())

    def test_git_common_repo_root_resolves_relative_and_strips_git_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_repo = root / "main"
            worktree = main_repo / ".worktrees" / "wt"
            worktree.mkdir(parents=True)
            seen_env: dict[str, str] = {}

            def fake_check_output(cmd, **kwargs):
                seen_env.update(kwargs.get("env") or {})
                return "../../.git\n"

            with (
                patch.dict(
                    os.environ,
                    {"GIT_DIR": "/bogus/.git", "GIT_WORK_TREE": "/bogus", "GIT_COMMON_DIR": "/bogus/.git"},
                    clear=False,
                ),
                patch.object(venv_locate.subprocess, "check_output", side_effect=fake_check_output),
            ):
                found = venv_locate.git_common_repo_root(worktree)
            self.assertEqual(found, main_repo)
            self.assertNotIn("GIT_DIR", seen_env)
            self.assertNotIn("GIT_WORK_TREE", seen_env)
            self.assertNotIn("GIT_COMMON_DIR", seen_env)


if __name__ == "__main__":
    unittest.main()
