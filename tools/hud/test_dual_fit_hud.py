from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import program_edl as edl  # noqa: E402
import render_running_hud as hud  # noqa: E402


def _make_table(sync_rows: list[dict], keeps: list[dict], *, shoe_km: float = 659.22) -> dict:
    table = edl.empty_program("2026-12-16-demo")
    edl.set_source_sync(table, sync_rows)
    edl.upsert_keeps(table, keeps)
    edl.record_hud(table, shoe_name="Plaid 1.5", shoe_km_after=shoe_km, weather_city=None)
    return table


class TestDualFitHud(unittest.TestCase):
    def test_set_source_sync_shoe_km_validation(self) -> None:
        table = edl.empty_program("2026-12-16-demo")
        edl.set_source_sync(
            table,
            [{"clip": "raw/2026-12-16-open.mp4", "fit": "data/fit1.fit", "offset_s": 0.0, "shoe_km_after": 0.0}],
        )
        self.assertEqual(table["source_sync"][0]["shoe_km_after"], 0.0)

        with self.assertRaises(ValueError):
            edl.set_source_sync(
                edl.empty_program("2026-12-16-demo"),
                [{"clip": "raw/2026-12-16-open.mp4", "fit": "data/fit1.fit", "offset_s": 0.0, "shoe_km_after": -1.0}],
            )
        with self.assertRaises(ValueError):
            edl.set_source_sync(
                edl.empty_program("2026-12-16-demo"),
                [{"clip": "raw/2026-12-16-open.mp4", "fit": "data/fit1.fit", "offset_s": 0.0, "shoe_km_after": float("nan")}],
            )

    def test_signature_invalidates_on_single_fit_change_or_single_clip_override(self) -> None:
        keeps = [
            {"clip": "raw/2026-12-16-run-a.mp4", "src_start_s": 0.0, "src_end_s": 10.0},
            {"clip": "raw/2026-12-16-run-b.mp4", "src_start_s": 0.0, "src_end_s": 10.0},
        ]
        t_default = _make_table([], keeps)
        t_one_override = _make_table(
            [{"clip": "raw/2026-12-16-run-a.mp4", "fit": "data/fit-a.fit", "offset_s": 0.0}],
            keeps,
        )
        t_swapped = _make_table(
            [{"clip": "raw/2026-12-16-run-a.mp4", "fit": "data/fit-b.fit", "offset_s": 0.0}],
            keeps,
        )
        self.assertNotIn("fit", hud.hud_signature(t_default)["jobs"][0])
        self.assertEqual(hud.hud_signature(t_one_override)["jobs"][0].get("fit"), "data/fit-a.fit")
        self.assertNotEqual(hud.hud_signature(t_default), hud.hud_signature(t_one_override))
        self.assertNotEqual(hud.hud_signature(t_one_override), hud.hud_signature(t_swapped))

    def test_export_alphas_fails_on_missing_per_clip_fit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mdir = Path(tmp)
            (mdir / "raw").mkdir()
            (mdir / "data").mkdir()
            (mdir / "data" / "2026-12-16-run-data.fit").write_bytes(b"fit2")
            (mdir / "raw" / "2026-12-16-open.mp4").write_bytes(b"v")
            table = _make_table(
                [{"clip": "raw/2026-12-16-open.mp4", "fit": "data/missing-fit1.fit", "offset_s": 0.0}],
                [{"clip": "raw/2026-12-16-open.mp4", "src_start_s": 0.0, "src_end_s": 5.0}],
            )
            with self.assertRaises(SystemExit) as ctx:
                hud.export_alphas(mdir, table, {"raw/2026-12-16-open.mp4": 10.0}, dry_run=False)
            self.assertIn("Missing per-clip FIT", str(ctx.exception))

    def test_export_alphas_groups_dual_fit_and_invalidates_stale_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mdir = Path(tmp)
            (mdir / "raw").mkdir()
            (mdir / "data").mkdir()
            fit1 = mdir / "data" / "2026-12-16-fit1.fit"
            fit2 = mdir / "data" / "2026-12-16-run-data.fit"
            fit1.write_bytes(b"fit1")
            fit2.write_bytes(b"fit2")
            (mdir / "raw" / "2026-12-16-open.mp4").write_bytes(b"v1")
            (mdir / "raw" / "2026-12-16-run-a.mp4").write_bytes(b"v2")

            keeps = [
                {"clip": "raw/2026-12-16-open.mp4", "src_start_s": 0.0, "src_end_s": 5.0},
                {"clip": "raw/2026-12-16-run-a.mp4", "src_start_s": 0.0, "src_end_s": 5.0},
            ]
            table1 = _make_table(
                [
                    {"clip": "raw/2026-12-16-open.mp4", "fit": "data/2026-12-16-fit1.fit", "offset_s": 0.0, "shoe_km_after": 640.13},
                    {"clip": "raw/2026-12-16-run-a.mp4", "fit": "data/2026-12-16-run-data.fit", "offset_s": 0.0},
                ],
                keeps,
            )

            render_calls: list[tuple[str, float, list[str]]] = []

            def fake_render(args) -> int:
                render_calls.append((Path(args.fit).name, float(args.shoe_total_km_after_run), [p["clip"] for p in args.alpha_jobs]))
                for p in args.alpha_jobs:
                    Path(p["dest"]).parent.mkdir(parents=True, exist_ok=True)
                    Path(p["dest"]).write_bytes(b"alpha-bytes")
                return 0

            durations = {"raw/2026-12-16-open.mp4": 10.0, "raw/2026-12-16-run-a.mp4": 10.0}
            with (
                patch.object(hud, "_render_main", side_effect=fake_render),
                patch.object(hud, "_alpha_matches", return_value=True),
            ):
                hud.export_alphas(mdir, table1, durations, dry_run=False)
                self.assertEqual(len(render_calls), 2)
                self.assertEqual(
                    set((f, sk, tuple(cs)) for f, sk, cs in render_calls),
                    {
                        ("2026-12-16-fit1.fit", 640.13, ("raw/2026-12-16-open.mp4",)),
                        ("2026-12-16-run-data.fit", 659.22, ("raw/2026-12-16-run-a.mp4",)),
                    },
                )
                manifest = json.loads(hud.hud_manifest_path(mdir).read_text(encoding="utf-8"))
                self.assertEqual(len(manifest["files"]), 2)
                self.assertTrue(hud.alphas_ready(mdir, table1))

                # Changing open's shoe_km_after must re-render open without reusing stale alpha, while reusing run-a.
                render_calls.clear()
                table2 = _make_table(
                    [
                        {"clip": "raw/2026-12-16-open.mp4", "fit": "data/2026-12-16-fit1.fit", "offset_s": 0.0, "shoe_km_after": 641.00},
                        {"clip": "raw/2026-12-16-run-a.mp4", "fit": "data/2026-12-16-run-data.fit", "offset_s": 0.0},
                    ],
                    keeps,
                )
                self.assertFalse(hud.alphas_ready(mdir, table2))
                hud.export_alphas(mdir, table2, durations, dry_run=False)
                self.assertEqual(render_calls, [("2026-12-16-fit1.fit", 641.0, ["raw/2026-12-16-open.mp4"])])
                self.assertTrue(hud.alphas_ready(mdir, table2))

    def test_export_alphas_does_not_reuse_without_manifest_or_after_mid_render_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mdir = Path(tmp)
            (mdir / "raw").mkdir()
            (mdir / "data").mkdir()
            (mdir / "data" / "fit-old.fit").write_bytes(b"old")
            (mdir / "data" / "fit-new.fit").write_bytes(b"new")
            (mdir / "data" / "2026-12-16-run-data.fit").write_bytes(b"main")
            (mdir / "raw" / "2026-12-16-open.mp4").write_bytes(b"v1")
            (mdir / "raw" / "2026-12-16-run-a.mp4").write_bytes(b"v2")

            keeps = [
                {"clip": "raw/2026-12-16-open.mp4", "src_start_s": 0.0, "src_end_s": 5.0},
                {"clip": "raw/2026-12-16-run-a.mp4", "src_start_s": 0.0, "src_end_s": 5.0},
            ]
            durations = {"raw/2026-12-16-open.mp4": 10.0, "raw/2026-12-16-run-a.mp4": 10.0}
            table_old = _make_table(
                [
                    {"clip": "raw/2026-12-16-open.mp4", "fit": "data/fit-old.fit", "offset_s": 0.0},
                    {"clip": "raw/2026-12-16-run-a.mp4", "fit": "data/2026-12-16-run-data.fit", "offset_s": 0.0},
                ],
                keeps,
            )
            table_new = _make_table(
                [
                    {"clip": "raw/2026-12-16-open.mp4", "fit": "data/fit-new.fit", "offset_s": 0.0},
                    {"clip": "raw/2026-12-16-run-a.mp4", "fit": "data/2026-12-16-run-data.fit", "offset_s": 0.0},
                ],
                keeps,
            )

            # Seed stale alpha files on disk with NO manifest -> must re-render both clips, never reuse.
            for plan in hud.plan_alpha_jobs(mdir, table_old, durations):
                plan["dest"].parent.mkdir(parents=True, exist_ok=True)
                plan["dest"].write_bytes(b"stale-old-alpha")

            rendered: list[str] = []

            def fake_ok(args) -> int:
                for p in args.alpha_jobs:
                    rendered.append(f"{Path(args.fit).name}:{p['clip']}")
                    Path(p["dest"]).parent.mkdir(parents=True, exist_ok=True)
                    Path(p["dest"]).write_bytes(b"fresh-alpha")
                return 0

            with (
                patch.object(hud, "_render_main", side_effect=fake_ok),
                patch.object(hud, "_alpha_matches", return_value=True),
            ):
                hud.export_alphas(mdir, table_old, durations, dry_run=False)
            self.assertEqual(len(rendered), 2)

            # Switch open to fit-new, simulate crash during render AFTER manifest is unlinked.
            with (
                patch.object(hud, "_render_main", return_value=1),
                patch.object(hud, "_alpha_matches", return_value=True),
            ):
                with self.assertRaises(SystemExit):
                    hud.export_alphas(mdir, table_new, durations, dry_run=False)
            self.assertFalse(hud.hud_manifest_path(mdir).is_file())

            # Retry with table_new must NOT reuse the unverified stale files; must re-render both.
            rendered.clear()
            with (
                patch.object(hud, "_render_main", side_effect=fake_ok),
                patch.object(hud, "_alpha_matches", return_value=True),
            ):
                hud.export_alphas(mdir, table_new, durations, dry_run=False)
            self.assertIn("fit-new.fit:raw/2026-12-16-open.mp4", rendered)
            self.assertEqual(len(rendered), 2)
            self.assertTrue(hud.alphas_ready(mdir, table_new))


if __name__ == "__main__":
    unittest.main()
