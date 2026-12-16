from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import render_running_hud as hud  # noqa: E402


class TestFlexibleVenvDiscovery(unittest.TestCase):
    def test_prefers_current_executable_when_gopro_dashboard_is_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_repo = root / "worktree"
            fake_repo.mkdir()
            custom_venv_bin = root / "anywhere" / "my-venv" / "bin"
            custom_venv_bin.mkdir(parents=True)
            py = custom_venv_bin / "python"
            py.write_text("", encoding="utf-8")
            (custom_venv_bin / "gopro-dashboard.py").write_text("", encoding="utf-8")

            found = hud.resolve_gopro_python(fake_repo, executable=py, virtual_env="")
            self.assertEqual(found, py)

    def test_uses_virtual_env_when_executable_differs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_repo = root / "worktree"
            fake_repo.mkdir()
            other_py = root / "sys" / "python3"
            other_py.parent.mkdir(parents=True)
            other_py.write_text("", encoding="utf-8")
            ve_dir = root / "custom-ve"
            (ve_dir / "bin").mkdir(parents=True)
            ve_py = ve_dir / "bin" / "python"
            ve_py.write_text("", encoding="utf-8")
            (ve_dir / "bin" / "gopro-dashboard.py").write_text("", encoding="utf-8")

            found = hud.resolve_gopro_python(fake_repo, executable=other_py, virtual_env=str(ve_dir))
            self.assertEqual(found, ve_py)

    def test_falls_back_to_git_common_repo_venv_for_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_repo = root / "main-repo"
            worktree = root / "main-repo" / ".worktrees" / "ep"
            worktree.mkdir(parents=True)
            main_py = main_repo / ".venv" / "bin" / "python"
            main_py.parent.mkdir(parents=True)
            main_py.write_text("", encoding="utf-8")
            other_py = root / "sys" / "python3"
            other_py.parent.mkdir(parents=True)
            other_py.write_text("", encoding="utf-8")

            with (
                patch.object(hud, "_git_common_repo_root", return_value=main_repo),
                patch.object(hud.shutil, "which", return_value=None),
            ):
                found = hud.resolve_gopro_python(worktree, executable=other_py, virtual_env="")
            self.assertEqual(found, main_py)

    def test_returns_none_when_no_venv_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_repo = root / "empty"
            fake_repo.mkdir()
            other_py = root / "sys" / "python3"
            other_py.parent.mkdir(parents=True)
            other_py.write_text("", encoding="utf-8")

            with (
                patch.object(hud, "_git_common_repo_root", return_value=None),
                patch.object(hud.shutil, "which", return_value=None),
            ):
                found = hud.resolve_gopro_python(fake_repo, executable=other_py, virtual_env="")
            self.assertIsNone(found)


if __name__ == "__main__":
    unittest.main()
