#!/usr/bin/env python3
"""时间表的两套时钟、预览/导出同一张表、todo 门闩。不依赖媒体盘。

有 ffmpeg 时再用合成片确认 close 没被 xfade 丢掉。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import program_edl as edl
import todo_list as todo


def _ready() -> dict:
    table = edl.empty_program("2026-01-02-demo")
    edl.set_source_sync(
        table,
        [
            {"clip": "2026-01-02-run-a.mp4", "fit": "2026-01-02-run-data.fit", "offset_s": 30.0},
            {"clip": "2026-01-02-run-b.mp4", "fit": "2026-01-02-run-data.fit", "offset_s": 90.0},
        ],
    )
    edl.upsert_keeps(
        table,
        [
            {"clip": "2026-01-02-open.mp4", "src_start_s": 0.0, "src_end_s": 8.0},
            {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 12.3},
            {"clip": "2026-01-02-close.mp4", "src_start_s": 0.0, "src_end_s": 6.0},
        ],
    )
    edl.record_hud(table, shoe_name="Fly", shoe_km_after=100.0, weather_city="shanghai")
    return table


class ClockTest(unittest.TestCase):
    def test_cold_open_does_not_shift_run_source(self) -> None:
        table = _ready()
        run = next(seg for seg in table["program"] if seg["type"] == "run")
        self.assertAlmostEqual(run["program_start_s"], 8.0 - edl.XFADE_S)
        self.assertEqual(edl.hud_source_time(table, run["program_start_s"]), ("2026-01-02-run-a.mp4", 0.0))
        # 成片第 10 秒不是原片第 10 秒，也不用成片时间查 FIT。
        clip, src = edl.hud_source_time(table, 10.0) or ("", 0.0)
        self.assertEqual(clip, "2026-01-02-run-a.mp4")
        self.assertAlmostEqual(src, 10.0 - run["program_start_s"])
        self.assertAlmostEqual(edl.fit_time(table, clip, src), 30.0 + src)
        self.assertIsNone(edl.hud_source_time(table, 0.0))

    def test_pause_cut_drops_source_seconds_and_keeps_hud_on_source_clock(self) -> None:
        table = edl.empty_program("2026-01-02-demo")
        edl.set_source_sync(table, [{"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0}])
        edl.upsert_keeps(
            table,
            [
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 5.0},
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 8.0, "src_end_s": 12.0},
            ],
        )
        first, second = table["program"]
        self.assertEqual(second["program_start_s"], 5.0)
        self.assertEqual(edl.hud_source_time(table, 5.0), ("2026-01-02-run-a.mp4", 8.0))
        self.assertIsNone(edl.source_to_program(table, "2026-01-02-run-a.mp4", 6.0))
        self.assertAlmostEqual(edl.source_to_program(table, "2026-01-02-run-a.mp4", 8.0) or -1, 5.0)
        self.assertEqual(edl.fit_time(table, first["clip"], 0.0), 0.0)

    def test_insert_pushes_program_time_not_run_clock(self) -> None:
        table = edl.empty_program("2026-01-02-demo")
        edl.set_source_sync(table, [{"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 4.0}])
        edl.upsert_keeps(
            table,
            [
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 5.0},
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 8.0, "src_end_s": 12.0},
            ],
        )
        edl.add_insert(
            table,
            {
                "id": "card",
                "clip": "card.mp4",
                "src_start_s": 0.0,
                "src_end_s": 4.0,
                "after_id": "2026-01-02-run-a-1",
            },
        )
        insert = next(seg for seg in table["program"] if seg["type"] == "insert")
        nxt = next(seg for seg in table["program"] if seg["id"] == "2026-01-02-run-a-2")
        self.assertFalse(insert["hud"])
        self.assertAlmostEqual(insert["program_start_s"], 5.0)
        self.assertAlmostEqual(nxt["program_start_s"], 9.0)
        self.assertEqual(edl.hud_source_time(table, nxt["program_start_s"]), ("2026-01-02-run-a.mp4", 8.0))
        self.assertAlmostEqual(edl.fit_time(table, "2026-01-02-run-a.mp4", 8.0), 12.0)
        self.assertIsNone(edl.hud_source_time(table, 5.0))

    def test_lead_from_run_uses_that_clips_source_time(self) -> None:
        table = _ready()
        edl.set_lead(
            table,
            {"clip": "2026-01-02-run-a.mp4", "src_start_s": 10.0, "src_end_s": 18.0, "hud": True},
        )
        lead = table["program"][0]
        self.assertEqual(lead["type"], "cold_open")
        self.assertEqual(edl.hud_source_time(table, 0.0), ("2026-01-02-run-a.mp4", 10.0))
        run = next(seg for seg in table["program"] if seg["type"] == "run")
        self.assertEqual(edl.hud_source_time(table, run["program_start_s"]), ("2026-01-02-run-a.mp4", 0.0))
        self.assertNotAlmostEqual(run["src_start_s"], run["program_start_s"])

    def test_preview_and_export_share_source_ranges(self) -> None:
        table = _ready()
        edl.add_overlay(table, {"asset": "stats.jpg", "program_start_s": 20.0, "program_end_s": 24.0, "role": "stats"})
        preview = edl.preview_actions(table)
        export = edl.export_slices(table)
        self.assertEqual(
            [(row["clip"], row["src_start_s"], row["src_end_s"]) for row in preview],
            [(row["clip"], row["src_start_s"], row["src_end_s"]) for row in export],
        )
        self.assertEqual([edl.frame_range(row["src_start_s"], row["src_end_s"]) for row in preview],
                         [edl.frame_range(row["src_start_s"], row["src_end_s"]) for row in export])
        self.assertTrue(all(row["mode"] == "copy" for row in preview))
        self.assertNotIn("49", " ".join(edl.light_video_args("hevc")))
        self.assertNotIn("prores", " ".join(edl.light_video_args("h264")))
        jobs = edl.hud_jobs(table)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["overlay_profile"], "qtrle")
        self.assertEqual(jobs[0]["src_start_s"], 0.0)
        self.assertEqual(jobs[0]["src_end_s"], 12.3)

    def test_partial_run_is_stream_copied(self) -> None:
        table = edl.empty_program("2026-01-02-demo")
        edl.set_source_sync(table, [{"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0}])
        edl.upsert_keeps(
            table,
            [
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 1.0, "src_end_s": 4.0},
            ],
        )
        actions = edl.preview_actions(table)
        self.assertEqual(actions[0]["mode"], "copy")
        self.assertNotEqual(actions[0]["reason"], "kept-range")

    def test_freeze_blocks_cuts_and_stales_subtitles(self) -> None:
        table = _ready()
        edl.freeze(table)
        with self.assertRaises(ValueError):
            edl.upsert_keeps(table, [{"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 3.0}])
        table["frozen"] = False
        edl.upsert_keeps(table, [{"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 3.0}])
        self.assertTrue(table["subs_stale"])
        self.assertTrue(edl.validate(table))

    def test_source_sync_stays_locked_after_layout(self) -> None:
        table = _ready()
        with self.assertRaises(ValueError):
            edl.set_source_sync(table, [{"clip": "2026-01-02-run-a.mp4", "fit": "other.fit", "offset_s": 1.0}])

    def test_kept_alpha_mtime_uses_source_end(self) -> None:
        # 原片结束 1000，时长 100，保留到第 40 秒 → mtime 应是 940，开始才落在原片第 20 秒（若从 20 裁到 40）。
        self.assertEqual(edl.kept_alpha_mtime(1000.0, 100.0, 40.0), 940.0)

    def test_roundtrip_and_validate(self) -> None:
        table = _ready()
        self.assertEqual(edl.validate(table), [])
        with tempfile.TemporaryDirectory() as td:
            edl.save(td, table)
            loaded = edl.load_media(td)
        self.assertEqual(edl.validate(loaded), [])
        self.assertAlmostEqual(edl.program_duration(loaded), 8 + 12.3 + 6 - 2 * edl.XFADE_S)

    def test_graphic_overlay_refuses_another_cuts_times(self) -> None:
        table = _ready()
        graphic = {
            "asset": "16week.jpg",
            "program_start_s": 10.0,
            "program_end_s": 12.0,
            "role": "graphic",
        }
        with self.assertRaises(ValueError) as missing:
            edl.add_overlay(table, graphic)
        self.assertIn("expect_duration", str(missing.exception))
        with self.assertRaises(ValueError) as wrong:
            edl.add_overlay(table, graphic, expect_duration_s=1152.6)
        self.assertIn("refusing", str(wrong.exception))
        edl.add_overlay(table, graphic, expect_duration_s=edl.program_duration(table))
        self.assertEqual(edl.validate(table), [])
        with tempfile.TemporaryDirectory() as td:
            edl.save(td, table)
            self.assertEqual(edl.validate(edl.load_media(td)), [])
        edl.upsert_keeps(table, [{"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 4.0}])
        problems = edl.validate(table)
        self.assertTrue(any("no longer matches" in item for item in problems))

    def test_published_cut_keeps_close_on_the_frame_grid(self) -> None:
        # 2026-11-12-8020 的七段时长。#90 里 close 被浮点 xfade 丢掉；新表只有冷开场和 close 做 0.2s。
        durations = [
            ("2026-11-12-open.mp4", 86.4),
            ("2026-11-12-run-a.mp4", 201.866667),
            ("2026-11-12-run-b.mp4", 111.8),
            ("2026-11-12-run-c.mp4", 113.4),
            ("2026-11-12-run-d.mp4", 116.333333),
            ("2026-11-12-run-e.mp4", 263.933333),
            ("2026-11-12-close.mp4", 259.266667),
        ]
        table = edl.empty_program("2026-11-12-8020")
        table["xfade_s"] = 0.2
        edl.set_source_sync(
            table,
            [
                {"clip": name, "fit": "2026-11-12-run-data.fit", "offset_s": 0.0}
                for name, _dur in durations
                if "-run-" in name
            ],
        )
        edl.upsert_keeps(
            table,
            [{"clip": name, "src_start_s": 0.0, "src_end_s": dur} for name, dur in durations],
        )
        timeline = edl.frame_timeline(table)
        self.assertEqual([seg["fade_frames"] for seg in timeline], [0, 6, 0, 0, 0, 0, 6])
        close = timeline[-1]
        self.assertEqual(close["program_start_frame"], 26800)
        self.assertEqual(close["frames"], 7778)
        self.assertEqual(close["program_start_frame"] + close["frames"], 34578)
        self.assertAlmostEqual(edl.frame_program_duration(table), 1152.6)
        self.assertLess(close["program_start_frame"], close["program_start_frame"] + close["fade_frames"])

    def test_short_open_cannot_xfade_away_the_next_segment(self) -> None:
        table = edl.empty_program("2026-01-02-demo")
        table["xfade_s"] = 0.2
        edl.set_source_sync(table, [{"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0}])
        edl.upsert_keeps(
            table,
            [
                {"clip": "2026-01-02-open.mp4", "src_start_s": 0.0, "src_end_s": 0.21},
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 5.0},
                {"clip": "2026-01-02-close.mp4", "src_start_s": 0.0, "src_end_s": 5.0},
            ],
        )
        problems = edl.validate(table)
        self.assertTrue(any("refusing to drop" in item for item in problems))

    def test_wind_between_different_run_clips_does_not_shorten(self) -> None:
        table = edl.empty_program("2026-01-02-demo")
        edl.set_source_sync(
            table,
            [
                {"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0},
                {"clip": "2026-01-02-run-b.mp4", "fit": "run.fit", "offset_s": 10.0},
            ],
        )
        edl.upsert_keeps(
            table,
            [
                {"clip": "2026-01-02-open.mp4", "src_start_s": 0.0, "src_end_s": 4.0},
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 6.0},
                {"clip": "2026-01-02-run-b.mp4", "src_start_s": 0.0, "src_end_s": 5.0},
                {"clip": "2026-01-02-close.mp4", "src_start_s": 0.0, "src_end_s": 3.0},
            ],
        )
        winds = edl.wind_transitions(table)
        self.assertEqual(len(winds), 3)
        self.assertEqual(
            [item["before_id"] for item in winds],
            ["2026-01-02-run-a-1", "2026-01-02-run-b-1", "2026-01-02-close-1"],
        )
        self.assertEqual(winds[1]["type"], "wind")
        self.assertAlmostEqual(winds[1]["duration_s"], edl.WIND_S)
        run_b = next(seg for seg in table["program"] if seg["id"] == "2026-01-02-run-b-1")
        self.assertAlmostEqual(winds[1]["at_program_s"], run_b["program_start_s"])
        self.assertAlmostEqual(edl.program_duration(table), 4 + 6 + 5 + 3)
        self.assertEqual(edl.validate(table), [])
        actions = edl.preview_actions(table)
        run_actions = [row for row in actions if row["type"] == "run"]
        self.assertTrue(all(row["trim_head_s"] == 0 and row["trim_tail_s"] == 0 for row in run_actions))

    def test_same_clip_keeps_and_inserts_do_not_get_wind(self) -> None:
        table = edl.empty_program("2026-01-02-demo")
        edl.set_source_sync(
            table,
            [
                {"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0},
                {"clip": "2026-01-02-run-b.mp4", "fit": "run.fit", "offset_s": 8.0},
            ],
        )
        edl.upsert_keeps(
            table,
            [
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 3.0},
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 4.0, "src_end_s": 6.0},
            ],
        )
        self.assertEqual(edl.wind_transitions(table), [])
        edl.add_insert(
            table,
            {
                "id": "card",
                "clip": "card.mp4",
                "src_start_s": 0.0,
                "src_end_s": 2.0,
                "after_id": "2026-01-02-run-a-1",
            },
        )
        self.assertEqual(edl.wind_transitions(table), [])
        edl.upsert_keeps(
            table,
            [
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 3.0},
                {"clip": "2026-01-02-run-b.mp4", "src_start_s": 0.0, "src_end_s": 3.0},
            ],
        )
        edl.add_insert(
            table,
            {
                "id": "card",
                "clip": "card.mp4",
                "src_start_s": 0.0,
                "src_end_s": 2.0,
                "after_id": "2026-01-02-run-a-1",
                "transition": "wind",
            },
        )
        winds = edl.wind_transitions(table)
        self.assertEqual([item["before_id"] for item in winds], ["card"])
        self.assertFalse(any(item["type"] == "xfade" for item in table["transitions"]))
        card = next(seg for seg in table["program"] if seg["id"] == "card")
        nxt = next(seg for seg in table["program"] if seg["id"] == "2026-01-02-run-b-1")
        self.assertAlmostEqual(nxt["program_start_s"], card["program_start_s"] + 2.0)

    def test_close_stats_share_the_close_segment(self) -> None:
        table = _ready()
        edl.add_close_stats(table, ["stats-01.jpg", "stats-02.jpg"])
        close = next(seg for seg in table["program"] if seg["type"] == "close")
        stats = [ov for ov in table["overlays"] if ov.get("role") == "stats"]
        self.assertEqual(len(stats), 2)
        self.assertAlmostEqual(stats[0]["program_start_s"], close["program_start_s"])
        self.assertAlmostEqual(stats[-1]["program_end_s"], close["program_start_s"] + edl.seg_duration(close))
        self.assertEqual(edl.validate(table), [])

    def test_close_stats_span_sentence_cuts_on_close(self) -> None:
        table = edl.empty_program("2026-01-02-demo")
        edl.set_source_sync(table, [{"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0}])
        edl.upsert_keeps(
            table,
            [
                {"clip": "2026-01-02-open.mp4", "src_start_s": 0.0, "src_end_s": 4.0},
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 10.0},
                {"clip": "2026-01-02-close.mp4", "src_start_s": 0.0, "src_end_s": 3.0},
                {"clip": "2026-01-02-close.mp4", "src_start_s": 4.0, "src_end_s": 8.0},
            ],
        )
        edl.record_hud(table, shoe_name="Fly", shoe_km_after=100.0, weather_city="shanghai")
        edl.add_close_stats(table, ["stats-01.jpg", "stats-02.jpg"])
        closes = [seg for seg in table["program"] if seg["type"] == "close"]
        self.assertEqual(len(closes), 2)
        stats = [ov for ov in table["overlays"] if ov.get("role") == "stats"]
        self.assertEqual(len(stats), 2)
        start = closes[0]["program_start_s"]
        end = closes[-1]["program_start_s"] + edl.seg_duration(closes[-1])
        self.assertAlmostEqual(end - start, 7.0)
        self.assertAlmostEqual(stats[0]["program_start_s"], start)
        self.assertAlmostEqual(stats[0]["program_end_s"], start + 3.5)
        self.assertAlmostEqual(stats[-1]["program_start_s"], start + 3.5)
        self.assertAlmostEqual(stats[-1]["program_end_s"], end)
        self.assertEqual(edl.validate(table), [])

    def test_transition_override_forces_cut_or_wind_and_clear_restores_default(self) -> None:
        table = edl.empty_program("2026-01-02-demo")
        self.assertEqual(table["transition_overrides"], {})
        edl.set_source_sync(
            table,
            [
                {"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0},
                {"clip": "2026-01-02-run-b.mp4", "fit": "run.fit", "offset_s": 8.0},
            ],
        )
        edl.upsert_keeps(
            table,
            [
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 3.0},
                {"clip": "2026-01-02-run-a.mp4", "src_start_s": 4.0, "src_end_s": 6.0},
                {"clip": "2026-01-02-run-b.mp4", "src_start_s": 0.0, "src_end_s": 5.0},
            ],
        )
        same_id = "2026-01-02-run-a-2"
        cross_id = "2026-01-02-run-b-1"
        self.assertEqual(
            [seg["id"] for seg in table["program"]],
            ["2026-01-02-run-a-1", same_id, cross_id],
        )
        duration = edl.program_duration(table)
        self.assertEqual([item["before_id"] for item in edl.wind_transitions(table)], [cross_id])

        edl.set_transition_override(table, cross_id, "cut")
        self.assertEqual(edl.wind_transitions(table), [])
        self.assertEqual(table["transition_overrides"], {cross_id: "cut"})
        self.assertAlmostEqual(edl.program_duration(table), duration)
        self.assertFalse(table["subs_stale"])
        self.assertEqual(edl.validate(table), [])

        edl.set_transition_override(table, same_id, "wind", duration_s=0.12)
        winds = edl.wind_transitions(table)
        self.assertEqual([item["before_id"] for item in winds], [same_id])
        self.assertAlmostEqual(winds[0]["duration_s"], 0.12)
        self.assertAlmostEqual(winds[0]["at_program_s"], table["program"][1]["program_start_s"])
        self.assertEqual(
            table["transition_overrides"][same_id],
            {"type": "wind", "duration_s": 0.12},
        )
        self.assertAlmostEqual(edl.program_duration(table), duration)
        self.assertFalse(table["subs_stale"])
        self.assertEqual(edl.validate(table), [])

        kept = dict(table["transition_overrides"])
        with self.assertRaises(ValueError) as missing:
            edl.set_transition_override(table, "missing-seg", "cut")
        self.assertIn("missing-seg", str(missing.exception))
        first_id = table["program"][0]["id"]
        with self.assertRaises(ValueError) as first:
            edl.set_transition_override(table, first_id, "wind", duration_s=0.1)
        self.assertIn(first_id, str(first.exception))
        self.assertEqual(table["transition_overrides"], kept)
        self.assertFalse(table["subs_stale"])

        with tempfile.TemporaryDirectory() as td:
            edl.save(td, table)
            self.assertEqual(edl.main(["--media-dir", td, "transition", "--before", same_id, "--clear"]), 0)
            cleared_same = edl.load_media(td)
            self.assertEqual(cleared_same["transition_overrides"], {cross_id: "cut"})
            self.assertEqual(edl.wind_transitions(cleared_same), [])
            self.assertAlmostEqual(edl.program_duration(cleared_same), duration)
            self.assertFalse(cleared_same["subs_stale"])
            self.assertEqual(edl.validate(cleared_same), [])

            self.assertEqual(edl.main(["--media-dir", td, "transition", "--before", cross_id, "--clear"]), 0)
            restored = edl.load_media(td)
            self.assertEqual(restored["transition_overrides"], {})
            restored_winds = edl.wind_transitions(restored)
            self.assertEqual([item["before_id"] for item in restored_winds], [cross_id])
            self.assertAlmostEqual(restored_winds[0]["duration_s"], edl.WIND_S)
            self.assertAlmostEqual(edl.program_duration(restored), duration)
            self.assertFalse(restored["subs_stale"])
            self.assertEqual(edl.validate(restored), [])


class SameTableTest(unittest.TestCase):
    def test_preview_commands_stay_light_and_export_burns(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import final_export
        import preview_episode

        table = _ready()
        edl.freeze(table)
        graph = final_export.build_program_filter(table, ["full"], 0, Path("/tmp/cues.ass"))
        self.assertGreaterEqual(graph.count("trim=start=0.000000:end=12.300000"), 2)
        self.assertIn("subtitles=", graph)
        self.assertIn("loudnorm", graph)
        self.assertIn("dblur=", graph)
        actions = edl.preview_actions(table)
        sources = {row["clip"]: Path("/media") / row["clip"] for row in actions}
        rows = preview_episode.playlist_rows(actions, sources)
        document = preview_episode.mpv_edl_text(rows)
        self.assertTrue(document.startswith("# mpv EDL v0\n"))
        body = [line for line in document.splitlines() if line and not line.startswith("#")]
        self.assertEqual(len(body), len(actions))
        # 统一用 wind 转场，不再扣减 open 尾或 close 头。时长是长度，不是出点。
        expected = {
            "2026-01-02-open.mp4": ("0.000000", "8.000000"),
            "2026-01-02-run-a.mp4": ("0.000000", "12.300000"),
            "2026-01-02-close.mp4": ("0.000000", "6.000000"),
        }
        for action, line in zip(actions, body, strict=True):
            path, start, length = line.split(",")
            self.assertEqual(path, str(sources[action["clip"]]))
            self.assertEqual((start, length), expected[action["clip"]])
        virtual = preview_episode.virtual_duration(rows)
        self.assertAlmostEqual(virtual, edl.frame_program_duration(table), places=3)
        self.assertAlmostEqual(virtual, 8.0 + 12.3 + 6.0, places=3)
        blob = document + " " + " ".join(preview_episode.mpv_play_command(Path("/tmp/review.edl"), None))
        self.assertNotIn("libx264", blob)
        self.assertNotIn("hevc_videotoolbox", blob)
        self.assertNotIn("trim=start=", blob)
        self.assertNotIn("ffmpeg", blob)
        self.assertNotIn("-c copy", document)
        for name in (
            "build_program_preview_commands",
            "copy_range_command",
            "program_preview_duration_bounds",
            "assert_program_preview_duration",
            "_run_program_preview_commands",
        ):
            self.assertFalse(hasattr(preview_episode, name), name)
        slices = [(row["clip"], row["src_start_s"], row["src_end_s"]) for row in actions]
        self.assertEqual(slices, [(row["clip"], row["src_start_s"], row["src_end_s"]) for row in edl.export_slices(table)])
        self.assertEqual(graph.count("xfade="), 0)
        self.assertEqual(graph.count("dblur="), 2)
        self.assertIn("amix=inputs=", graph)

    def test_kept_range_preview_uses_input_seek_copy(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        sys.path.insert(0, str(Path(__file__).resolve().parent / "hud"))
        import preview_episode
        import render_running_hud as hud

        table = edl.empty_program("2026-01-02-demo")
        edl.set_source_sync(table, [{"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0}])
        edl.upsert_keeps(
            table,
            [{"clip": "2026-01-02-run-a.mp4", "src_start_s": 12.5, "src_end_s": 18.25}],
        )
        actions = edl.preview_actions(table)
        self.assertEqual(actions[0]["mode"], "copy")
        source = Path("/media/2026-01-02-run-a.mp4")
        rows = preview_episode.playlist_rows(actions, {"2026-01-02-run-a.mp4": source})
        document = preview_episode.mpv_edl_text(rows)
        start = float(actions[0]["src_start_s"])
        end = float(actions[0]["src_end_s"])
        play_start, play_length = preview_episode.preview_play_span(actions[0])
        self.assertGreater(start, 12.0)
        self.assertLess(end, 18.3)
        self.assertAlmostEqual(play_start, start)
        self.assertAlmostEqual(play_length, end - start)
        self.assertNotEqual(f"{play_start:.6f}", "0.000000")
        line = next(item for item in document.splitlines() if item and not item.startswith("#"))
        self.assertEqual(
            line,
            f"{source},{play_start:.6f},{play_length:.6f}",
        )
        self.assertNotIn("trim=", document)
        self.assertNotIn("libx264", document)
        self.assertNotIn("atrim=", document)
        self.assertNotIn("ffmpeg", document)

        plans = hud.plan_alpha_jobs(Path("/media"), table)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["source"], Path("/media/2026-01-02-run-a.mp4"))
        self.assertNotIn("keeps", plans[0]["dest"].parts)
        self.assertNotIn("keeps", plans[0]["dest"].as_posix())
        self.assertTrue(plans[0]["ranged"])
        cmd = hud.hud_overlay_command(
            gopro_python=Path("/venv/bin/python"),
            gopro_dashboard=Path("/venv/bin/gopro-dashboard.py"),
            clip=plans[0]["source"],
            out=plans[0]["dest"],
            font=Path("/font.otf"),
            fit=Path("/media/run.fit"),
            template=Path("/tmp/layout.xml"),
            cache_dir=Path("/tmp/cache"),
            video_end_time_mode="file-modified",
            overlay_profile="qtrle",
            shoe_name="Fly",
            shoe_total_km_after_run=10,
            range_start=plans[0]["src_start_s"],
            range_end=plans[0]["src_end_s"],
        )
        self.assertLess(cmd.index("--hud-start"), cmd.index("--hud-end"))
        self.assertEqual(cmd[2], str(plans[0]["source"]))
        self.assertNotIn("libx264", cmd)
        self.assertNotIn("hud-renders/keeps", " ".join(cmd))
        self.assertEqual(hud.kept_source_steps([12.4, 12.5, 18.2, 18.25], 12.5, 18.25), [12.5, 18.2])

        keep = hud.hud_keep_trim_cmd(Path("/media/run.mp4"), Path("/tmp/keep.mp4"), 12.5, 18.25)
        keep_blob = " ".join(keep)
        self.assertLess(keep.index("-ss"), keep.index("-i"))
        self.assertEqual(keep[keep.index("-ss") + 1], "12.500000")
        self.assertGreater(keep.index("-t"), keep.index("-i"))
        self.assertEqual(keep[keep.index("-t") + 1], "5.750000")
        self.assertNotIn("trim=", keep_blob)
        self.assertNotIn("atrim=", keep_blob)
        self.assertIn("libx264", keep)
        argv = hud.overlay_render_argv(
            render_dir=Path("/media/keeps"),
            clips=["a.mp4", "b.mp4"],
            output_dir=Path("/media/out"),
            fit=Path("/media/run.fit"),
            hud={"shoe_name": "Fly", "shoe_km_after": 10, "weather_city": "shanghai"},
            weather=Path("/media/weather-hourly.json"),
            profile="qtrle",
            jobs=hud.HUD_EXPORT_JOBS,
        )
        self.assertGreaterEqual(hud.HUD_EXPORT_JOBS, 2)
        self.assertEqual(argv[argv.index("-j") + 1], "2")
        self.assertNotEqual(argv[argv.index("-j") + 1], "1")

    def test_preview_edl_matches_timeline_without_keyframe_preroll(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import preview_episode

        durations = [
            ("2026-11-12-open.mp4", 86.4),
            ("2026-11-12-run-a.mp4", 201.866667),
            ("2026-11-12-run-b.mp4", 111.8),
            ("2026-11-12-run-c.mp4", 113.4),
            ("2026-11-12-run-d.mp4", 116.333333),
            ("2026-11-12-run-e.mp4", 263.933333),
            ("2026-11-12-close.mp4", 259.266667),
        ]
        table = edl.empty_program("2026-11-12-8020")
        table["xfade_s"] = 0.2
        edl.set_source_sync(
            table,
            [
                {"clip": name, "fit": "2026-11-12-run-data.fit", "offset_s": 0.0}
                for name, _dur in durations
                if "-run-" in name
            ],
        )
        edl.upsert_keeps(
            table,
            [{"clip": name, "src_start_s": 0.0, "src_end_s": dur} for name, dur in durations],
        )
        actions = edl.preview_actions(table)
        sources = {row["clip"]: Path("/media") / row["clip"] for row in actions}
        rows = preview_episode.playlist_rows(actions, sources)
        self.assertEqual(len(rows), 7)
        timeline = edl.frame_program_duration(table)
        virtual = preview_episode.virtual_duration(rows)
        self.assertAlmostEqual(timeline, 1152.6)
        self.assertAlmostEqual(virtual, timeline, places=3)
        # 四道跑步接缝的 0.08 秒风刮不缩短。130 刀的关键帧预卷曾经多出约 55 秒。
        self.assertLess(abs(virtual - timeline), 0.05)
        self.assertNotAlmostEqual(virtual, timeline + 55, delta=1)
        run_rows = [row for action, row in zip(actions, rows, strict=True) if action["type"] == "run"]
        self.assertEqual(len(run_rows), 5)
        for action, (_, start, length) in zip(
            [item for item in actions if item["type"] == "run"], run_rows, strict=True
        ):
            self.assertAlmostEqual(start, action["src_start_s"])
            self.assertAlmostEqual(length, action["src_end_s"] - action["src_start_s"])

        cut = edl.empty_program("2026-01-02-demo")
        edl.set_source_sync(
            cut,
            [
                {"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0},
                {"clip": "2026-01-02-run-b.mp4", "fit": "run.fit", "offset_s": 0.0},
            ],
        )
        keeps = [{"clip": "2026-01-02-open.mp4", "src_start_s": 0.0, "src_end_s": 8.0}]
        for index in range(130):
            src = 10.0 + index * 3.0
            keeps.append({"clip": "2026-01-02-run-a.mp4", "src_start_s": src, "src_end_s": src + 1.0})
        keeps.append({"clip": "2026-01-02-run-b.mp4", "src_start_s": 0.0, "src_end_s": 4.0})
        keeps.append({"clip": "2026-01-02-close.mp4", "src_start_s": 0.0, "src_end_s": 6.0})
        edl.upsert_keeps(cut, keeps)
        edl.record_hud(cut, shoe_name="Fly", shoe_km_after=100.0, weather_city="shanghai")
        self.assertEqual(len(edl.wind_transitions(cut)), 3)
        cut_actions = edl.preview_actions(cut)
        cut_rows = preview_episode.playlist_rows(
            cut_actions, {row["clip"]: Path("/media") / row["clip"] for row in cut_actions}
        )
        self.assertEqual(len(cut_rows), 133)
        cut_timeline = edl.frame_program_duration(cut)
        cut_virtual = preview_episode.virtual_duration(cut_rows)
        self.assertAlmostEqual(cut_virtual, cut_timeline, places=3)
        self.assertLess(cut_virtual, cut_timeline + 1.0)
        runs = [row for action, row in zip(cut_actions, cut_rows, strict=True) if action["type"] == "run"]
        self.assertTrue(all(action["trim_head_s"] == 0 and action["trim_tail_s"] == 0
                            for action in cut_actions if action["type"] == "run"))
        self.assertAlmostEqual(sum(length for _, _, length in runs), 130.0 + 4.0, places=3)

    def test_mpv_edl_quotes_special_paths(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import preview_episode

        plain = "/media/2026-01-02-run-a.mp4"
        self.assertEqual(preview_episode.quote_mpv_edl_value(plain), plain)
        spaced = "/media/my run/clip.mp4"
        self.assertEqual(preview_episode.quote_mpv_edl_value(spaced), spaced)
        for value in ("dir/a,b.mp4", "a;b.mp4", "a\nb.mp4", "go!clip.mp4", "#clip.mp4", "%2Falready.mp4", ""):
            quoted = preview_episode.quote_mpv_edl_value(value)
            raw = value.encode("utf-8")
            self.assertEqual(quoted, f"%{len(raw)}%{value}")
        weird = Path("/media/a,b/跑.mp4")
        text = preview_episode.mpv_edl_text([(str(weird), 1.5, 2.25)])
        encoded = str(weird).encode("utf-8")
        self.assertEqual(text, f"# mpv EDL v0\n%{len(encoded)}%{weird},1.500000,2.250000\n")
        self.assertEqual(
            preview_episode.playlist_source(Path("/media/a.mp4"), Path("/media/review.edl")),
            "a.mp4",
        )
        outside = preview_episode.playlist_source(Path("/elsewhere/a.mp4"), Path("/media/review.edl"))
        self.assertTrue(outside.endswith("/elsewhere/a.mp4"))
        mpv = preview_episode.mpv_play_command(Path("/tmp/review.edl"), Path("/tmp/review.srt"))
        iina = preview_episode.iina_play_command(Path("/tmp/review.edl"), Path("/tmp/review.srt"))
        self.assertEqual(mpv[0], "mpv")
        self.assertNotIn("--no-stdin", mpv)
        self.assertIn("--sub-file=/tmp/review.srt", mpv)
        self.assertNotIn("--sub-files=/tmp/review.srt", mpv)
        self.assertEqual(preview_episode.mpv_play_command(Path("/tmp/review.edl"), None), ["mpv", "/tmp/review.edl"])
        self.assertEqual(
            iina,
            ["iina", "--no-stdin", "/tmp/review.edl", "--", "--sub-files=/tmp/review.srt"],
        )
        self.assertNotIn("--mpv-sub-file=/tmp/review.srt", iina)
        self.assertEqual(
            preview_episode.iina_play_command(Path("/tmp/review.edl"), None),
            ["iina", "--no-stdin", "/tmp/review.edl"],
        )

    def test_program_preview_writes_edl_not_mp4(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import preview_episode

        table = _ready()
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp)
            for name in ("2026-01-02-open.mp4", "2026-01-02-run-a.mp4", "2026-01-02-close.mp4"):
                (media / name).write_bytes(b"")
            edl.save(media, table)
            for step in ("ingest", "edl", "hud-record", "layout"):
                todo.mark(media, step, "done")
            subs = media / "subtitles.txt"
            subs.write_text("0:00:01.00–0:00:02.50  听这一句\n", encoding="utf-8")
            argv = ["--media-dir", str(media), "--subtitles", str(subs), "--play"]
            with unittest.mock.patch.object(
                preview_episode.subprocess, "Popen", side_effect=FileNotFoundError("mpv")
            ):
                rc = preview_episode.main(argv)
            self.assertEqual(rc, 0)
            playlist = media / "2026-01-02-review-preview.edl"
            sidecar = media / "2026-01-02-review-preview.srt"
            self.assertTrue(playlist.is_file())
            self.assertFalse((media / "2026-01-02-review-preview.mp4").exists())
            text = playlist.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("# mpv EDL v0\n"))
            body = [line for line in text.splitlines() if line and not line.startswith("#")]
            self.assertEqual(len(body), 3)
            self.assertTrue(body[0].startswith("2026-01-02-open.mp4,0.000000,8.000000"))
            self.assertFalse(body[0].startswith("/"))
            self.assertIn("听这一句", sidecar.read_text(encoding="utf-8"))
            self.assertIn("00:00:01,000", sidecar.read_text(encoding="utf-8"))
            self.assertNotIn("libx264", text)
            self.assertNotIn("trim=start=", text)
            log = (media / "logs" / "timeline.txt").read_text(encoding="utf-8")
            self.assertIn("START  review-preview", log)
            self.assertIn("END    review-preview", log)
            self.assertEqual(todo.load(media)["preview"], "done")
            with self.assertRaises(SystemExit):
                preview_episode.main(["--media-dir", str(media), "--out", str(media / "nope.mp4"), "--dry-run"])

    def test_export_seeks_cut_sources_and_trims_from_zero(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import final_export

        table = edl.empty_program("2026-01-02-demo")
        edl.set_source_sync(table, [{"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0}])
        edl.upsert_keeps(
            table,
            [{"clip": "2026-01-02-run-a.mp4", "src_start_s": 8.0, "src_end_s": 12.0}],
        )
        for seg in table["program"]:
            seg["hud"] = False
        args = final_export.program_input_args(Path("/media"), table, [])
        self.assertLess(args.index("-ss"), args.index("-i"))
        self.assertEqual(args[args.index("-ss") + 1], "8.000000")
        graph = final_export.build_program_filter(table, [], 0, None, apply_loudness=False)
        self.assertIn("trim=start=0.000000:end=4.000000", graph)
        self.assertIn("atrim=start=0.000000:end=4.000000", graph)
        self.assertNotIn("trim=start=8.000000", graph)

    def test_window_alphas_collapse_to_one_track_per_run(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import final_export

        table = edl.empty_program("2026-01-02-demo")
        edl.set_source_sync(
            table,
            [
                {"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0},
                {"clip": "2026-01-02-run-b.mp4", "fit": "run.fit", "offset_s": 1.0},
            ],
        )
        rows = [{"clip": "2026-01-02-open.mp4", "src_start_s": 0.0, "src_end_s": 2.0}]
        for name in ("2026-01-02-run-a.mp4", "2026-01-02-run-b.mp4"):
            for index in range(3):
                start = 4.0 + index * 2
                rows.append({"clip": name, "src_start_s": start, "src_end_s": start + 1.0})
        rows.append({"clip": "2026-01-02-close.mp4", "src_start_s": 0.0, "src_end_s": 2.0})
        edl.upsert_keeps(table, rows)
        alphas = [Path(f"/media/hud-renders/qtrle/{index}.mov") for index in range(6)]
        groups = final_export.confirmed_alpha_groups(table, alphas)
        self.assertEqual([len(group) for group in groups], [3, 3])
        self.assertEqual(groups[0], tuple(alphas[:3]))
        self.assertEqual(groups[1], tuple(alphas[3:]))
        with tempfile.TemporaryDirectory() as td:
            args = final_export.program_input_args(Path("/media"), table, alphas, list_dir=Path(td))
        inputs = [args[index + 1] for index, flag in enumerate(args) if flag == "-i"]
        self.assertEqual(sum(path.endswith(".mp4") for path in inputs), 4)
        self.assertEqual(inputs.count(str(Path("/media/2026-01-02-run-a.mp4"))), 1)
        self.assertEqual(inputs.count(str(Path("/media/2026-01-02-run-b.mp4"))), 1)
        self.assertEqual(sum(path.endswith(".ffconcat") for path in inputs), 2)
        self.assertFalse(any(path.endswith(".mov") for path in inputs))
        self.assertNotIn("hud-renders/keeps", " ".join(args))
        graph = final_export.build_program_filter(table, ["kept"] * 6, 0, None, apply_loudness=False)
        self.assertEqual(graph.count("overlay=eof_action=pass:shortest=0:format=auto"), 2)
        self.assertIn("[4:v]trim=duration=3.000000", graph)
        self.assertIn("[5:v]trim=duration=3.000000", graph)
        self.assertNotIn("[6:v]trim=duration=", graph)
        self.assertIn("[1:v]fps=30:start_time=0,select=", graph)
        self.assertNotIn("[1:v]split=", graph)
        self.assertIn("concat=n=3:v=0:a=1", graph)
        cmd = final_export.build_encode_cmd(
            final_export.InputPlan(tuple(args), 4, (), (), 0.0),
            graph,
            Path("/tmp/out.mp4"),
        )
        self.assertEqual(cmd[cmd.index("-filter_complex_threads") + 1], "1")
        self.assertLess(cmd.index("-filter_complex_threads"), cmd.index("-i"))
        self.assertEqual(cmd.count("hevc_videotoolbox"), 1)

    def test_unaligned_keeps_do_not_push_close_xfade_past_the_picture(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import final_export

        table = edl.empty_program("2026-01-02-demo")
        table["xfade_s"] = 0.2
        runs = [f"2026-01-02-run-{index:02d}.mp4" for index in range(20)]
        edl.set_source_sync(table, [{"clip": name, "fit": "run.fit", "offset_s": 0.0} for name in runs])
        rows = [{"clip": "2026-01-02-open.mp4", "src_start_s": 0.0, "src_end_s": 10.016}]
        rows.extend({"clip": name, "src_start_s": 0.0, "src_end_s": 10.016} for name in runs)
        rows.append({"clip": "2026-01-02-close.mp4", "src_start_s": 0.0, "src_end_s": 10.016})
        edl.upsert_keeps(table, rows)
        close = edl.frame_timeline(table)[-1]
        graph = final_export.build_program_filter(
            table, ["full"] * len(runs), 0, None, apply_loudness=False,
        )
        offset = close["program_start_frame"] / 30
        self.assertAlmostEqual(offset, 209.6)
        self.assertIn(f"offset={offset:.6f}", graph)
        self.assertNotIn("offset=209.936", graph)
        self.assertEqual(graph.count("xfade="), 2)
        self.assertEqual(graph.count("dblur="), 19)

    def test_published_close_xfade_matches_frame_offset(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import final_export

        durations = [
            ("2026-11-12-open.mp4", 86.4),
            ("2026-11-12-run-a.mp4", 201.866667),
            ("2026-11-12-run-b.mp4", 111.8),
            ("2026-11-12-run-c.mp4", 113.4),
            ("2026-11-12-run-d.mp4", 116.333333),
            ("2026-11-12-run-e.mp4", 263.933333),
            ("2026-11-12-close.mp4", 259.266667),
        ]
        table = edl.empty_program("2026-11-12-8020")
        table["xfade_s"] = 0.2
        edl.set_source_sync(
            table,
            [{"clip": name, "fit": "fit.fit", "offset_s": 0.0} for name, _dur in durations if "-run-" in name],
        )
        edl.upsert_keeps(table, [{"clip": name, "src_start_s": 0.0, "src_end_s": dur} for name, dur in durations])
        graph = final_export.build_program_filter(table, ["full"] * 5, 0, Path("/tmp/cues.ass"), apply_loudness=False)
        self.assertIn("xfade=transition=fade:duration=0.200000:offset=893.333333", graph)
        self.assertEqual(graph.count("xfade="), 2)
        self.assertEqual(len(edl.wind_transitions(table)), 4)
        self.assertIn("tpad=stop_mode=clone:stop=7", graph)
        self.assertIn("dblur=angle=0:radius=135", graph)
        self.assertIn("adelay=delays=", graph)
        self.assertIn("subtitles=", graph)
        self.assertAlmostEqual(edl.frame_program_duration(table), 1152.6)

    def test_ffmpeg_keeps_close_when_source_times_are_off_the_frame_grid(self) -> None:
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg not installed")
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import final_export

        dur = 0.349
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            names = ["2026-01-02-open.mp4", *[f"2026-01-02-run-{i:02d}.mp4" for i in range(20)], "2026-01-02-close.mp4"]
            for name in names:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", f"color=c=blue:s=160x90:r=30:d={dur}",
                        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={dur}",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                        str(root / name),
                    ],
                    check=True,
                )
            table = edl.empty_program("2026-01-02-demo")
            table["wind_s"] = 0
            runs = [name for name in names if "-run-" in name]
            edl.set_source_sync(table, [{"clip": name, "fit": "run.fit", "offset_s": 0.0} for name in runs])
            edl.upsert_keeps(table, [{"clip": name, "src_start_s": 0.0, "src_end_s": dur} for name in names])
            for seg in table["program"]:
                seg["hud"] = False
            expected = edl.frame_program_duration(table)
            graph = final_export.build_program_filter(table, [], 0, None, apply_loudness=False)
            out = root / "out.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    *final_export.program_input_args(root, table, []),
                    "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    str(out),
                ],
                check=True,
            )
            actual = final_export.probe_duration(out)
        self.assertLess(abs(actual - expected), 0.15)

    def test_ffmpeg_wind_does_not_shorten_two_runs(self) -> None:
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg not installed")
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import final_export

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name, color in (("2026-01-02-run-a.mp4", "red"), ("2026-01-02-run-b.mp4", "blue")):
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=30:d=1",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                        str(root / name),
                    ],
                    check=True,
                )
            table = edl.empty_program("2026-01-02-demo")
            edl.set_source_sync(
                table,
                [
                    {"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0},
                    {"clip": "2026-01-02-run-b.mp4", "fit": "run.fit", "offset_s": 1.0},
                ],
            )
            edl.upsert_keeps(
                table,
                [
                    {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 1.0},
                    {"clip": "2026-01-02-run-b.mp4", "src_start_s": 0.0, "src_end_s": 1.0},
                ],
            )
            for seg in table["program"]:
                seg["hud"] = False
            self.assertEqual(len(edl.wind_transitions(table)), 1)
            graph = final_export.build_program_filter(table, [], 0, None, apply_loudness=False)
            self.assertIn("dblur=", graph)
            self.assertNotIn("xfade=", graph)
            out = root / "out.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    *final_export.program_input_args(root, table, []),
                    "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    str(out),
                ],
                check=True,
            )
            actual = final_export.probe_duration(out)
        self.assertAlmostEqual(edl.frame_program_duration(table), 2.0)
        self.assertLess(abs(actual - 2.0), 0.05)

    def test_ffmpeg_shared_input_keeps_two_slices_of_one_clip(self) -> None:
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg not installed")
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import final_export

        def yuv(path: Path, at: float) -> tuple[float, float, float]:
            # -ss 放在 -i 后面才会落到这一帧。signalstats 会把 seek 丢掉的前面几帧也打出来，取最后一组。
            info = subprocess.check_output(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-i", str(path), "-ss", f"{at:.3f}", "-frames:v", "1",
                    "-vf", "signalstats,metadata=print:file=-", "-f", "null", "-",
                ],
                stderr=subprocess.STDOUT,
                text=True,
            )
            y = u = v = None
            for line in info.splitlines():
                if "YAVG=" in line:
                    y = float(line.rsplit("=", 1)[-1])
                elif "UAVG=" in line:
                    u = float(line.rsplit("=", 1)[-1])
                elif "VAVG=" in line:
                    v = float(line.rsplit("=", 1)[-1])
            if y is None or u is None or v is None:
                raise AssertionError(f"no color for {path} at {at}: {info[-400:]}")
            return y, u, v

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            colors = ("red", "green", "blue", "yellow")
            cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
            for color in colors:
                cmd.extend(["-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=30:d=1"])
            cmd.extend(["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4"])
            cmd.extend(
                [
                    "-filter_complex", "[0:v][1:v][2:v][3:v]concat=n=4:v=1:a=0[v]",
                    "-map", "[v]", "-map", "4:a",
                    "-c:v", "libx264", "-g", "30", "-keyint_min", "30",
                    "-force_key_frames", "expr:gte(t,n_forced*1)",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                    str(root / "2026-01-02-run-a.mp4"),
                ]
            )
            subprocess.run(cmd, check=True)
            for name, color in (("2026-01-02-open.mp4", "white"), ("2026-01-02-close.mp4", "black")):
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=30:d=1",
                        "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=1",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                        str(root / name),
                    ],
                    check=True,
                )
            table = edl.empty_program("2026-01-02-demo")
            edl.set_source_sync(table, [{"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0}])
            edl.upsert_keeps(
                table,
                [
                    {"clip": "2026-01-02-open.mp4", "src_start_s": 0.0, "src_end_s": 1.0},
                    {"clip": "2026-01-02-run-a.mp4", "src_start_s": 1.0, "src_end_s": 2.0},
                    {"clip": "2026-01-02-run-a.mp4", "src_start_s": 3.0, "src_end_s": 4.0},
                    {"clip": "2026-01-02-close.mp4", "src_start_s": 0.0, "src_end_s": 1.0},
                ],
            )
            for seg in table["program"]:
                seg["hud"] = False
            args = final_export.program_input_args(root, table, [])
            run_inputs = [args[i + 1] for i, flag in enumerate(args) if flag == "-i" and args[i + 1].endswith("run-a.mp4")]
            self.assertEqual(len(run_inputs), 1)
            self.assertEqual(args[args.index("-ss") + 1], "1.000000")
            graph = final_export.build_program_filter(table, [], 0, None, apply_loudness=False)
            self.assertIn("[1:v]fps=30:start_time=0,select=", graph)
            self.assertNotIn("[1:v]split=", graph)
            self.assertIn("fps=30:start_time=0", graph)
            self.assertIn("gte(t\\,1.983333)*lt(t\\,2.983333)", graph)
            self.assertIn("atrim=start=2.000000:end=3.000000", graph)
            out = root / "out.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-filter_complex_threads", "1",
                    *args, "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    str(out),
                ],
                check=True,
            )
            expected = edl.frame_program_duration(table)
            actual = final_export.probe_duration(out)
            self.assertLess(abs(actual - expected), 0.05)
            green = yuv(root / "2026-01-02-run-a.mp4", 1.5)
            yellow = yuv(root / "2026-01-02-run-a.mp4", 3.5)
            for got, want in ((yuv(out, 1.5), green), (yuv(out, 2.5), yellow)):
                self.assertTrue(all(abs(a - b) < 12 for a, b in zip(got, want, strict=True)), (got, want))
            self.assertGreater(abs(green[2] - yellow[2]), 40)

    def test_ffmpeg_segment_concat_keeps_frame_alignment(self) -> None:
        """短分段编码再流拷贝。段界在一条连续画面中间，帧还是对齐的。"""
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg not installed")
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import final_export

        def yuv(path: Path, at: float) -> tuple[float, float, float]:
            info = subprocess.check_output(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-i", str(path), "-ss", f"{at:.3f}", "-frames:v", "1",
                    "-vf", "signalstats,metadata=print:file=-", "-f", "null", "-",
                ],
                stderr=subprocess.STDOUT,
                text=True,
            )
            y = u = v = None
            for line in info.splitlines():
                if "YAVG=" in line:
                    y = float(line.rsplit("=", 1)[-1])
                elif "UAVG=" in line:
                    u = float(line.rsplit("=", 1)[-1])
                elif "VAVG=" in line:
                    v = float(line.rsplit("=", 1)[-1])
            if y is None or u is None or v is None:
                raise AssertionError(f"no color for {path} at {at}: {info[-400:]}")
            return y, u, v

        measured = {
            "input_i": "-23.4",
            "input_tp": "-3.1",
            "input_lra": "8.0",
            "input_thresh": "-33.0",
            "target_offset": "1.2",
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 2 秒红 + 10 秒蓝。段长 2 秒时，剩下的 10 秒不并进上一段，段界正好在变色处。
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=red:s=160x90:r=30:d=2",
                    "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=30:d=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=12",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                    "-map", "[v]", "-map", "2:a",
                    "-c:v", "libx264", "-g", "30", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                    str(root / "2026-01-02-run-a.mp4"),
                ],
                check=True,
            )
            table = edl.empty_program("2026-01-02-demo")
            edl.set_source_sync(table, [{"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0}])
            edl.upsert_keeps(table, [{"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 12.0}])
            for seg in table["program"]:
                seg["hud"] = False
            segments = final_export.plan_confirmed_segments(table, max_s=2.0)
            self.assertEqual([(seg.start_frame, seg.end_frame) for seg in segments], [(0, 60), (60, 360)])
            paths = []
            for index, seg in enumerate(segments):
                dest = root / f"seg-{index}.mp4"
                cmd = final_export.confirmed_segment_cmd(
                    root, table, seg, [], [],
                    [("0:00:11.50", "0:00:12.00", "尾")],
                    measured, root, index, dest, test_codec="libx264",
                )
                self.assertEqual(cmd[cmd.index("-c:v") + 1], "libx264")
                self.assertEqual(cmd[cmd.index("-filter_complex_threads") + 1], "3")
                self.assertIn("-an", cmd)
                self.assertNotIn("hevc_videotoolbox", cmd)
                self.assertNotIn("-threads", cmd)
                self.assertNotIn("loudnorm=", cmd[cmd.index("-filter_complex") + 1])
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                final_export._require_segment_frames(dest, seg.frames, first=(index == 0))
                paths.append(dest)
            audio = root / "program-audio.m4a"
            audio_cmd = final_export.program_audio_cmd(root, table, measured, audio)
            self.assertIn("-vn", audio_cmd)
            self.assertIn("loudnorm=", audio_cmd[audio_cmd.index("-filter_complex") + 1])
            subprocess.run(audio_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            listing = root / "segments.ffconcat"
            final_export._write_alpha_concat(tuple(paths), listing)
            out = root / "out.mp4"
            join = final_export.mux_final_cmd(listing, audio, out)
            self.assertEqual(join[join.index("-c") + 1], "copy")
            self.assertNotIn("-filter_complex", join)
            subprocess.run(join, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertEqual(final_export.probe_video_frames(out), 360)
            red = yuv(root / "2026-01-02-run-a.mp4", 0.5)
            blue = yuv(root / "2026-01-02-run-a.mp4", 3.0)
            got_red = yuv(out, 0.5)
            got_blue = yuv(out, 3.0)
            self.assertTrue(all(abs(a - b) < 12 for a, b in zip(got_red, red, strict=True)), (got_red, red))
            self.assertTrue(all(abs(a - b) < 12 for a, b in zip(got_blue, blue, strict=True)), (got_blue, blue))
            self.assertGreater(max(abs(a - b) for a, b in zip(red, blue, strict=True)), 30)

    def test_ffmpeg_wind_keeps_planned_frames_and_wipe(self) -> None:
        """两段 180 帧的跑，中间一次风刮。擦帧要留在成片里，总帧数不能少。"""
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg not installed")
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import final_export

        def y_of(path: Path, frame: int, crop: str) -> float:
            info = subprocess.check_output(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-i", str(path),
                    "-vf", f"select=eq(n\\,{frame}),{crop},signalstats,metadata=print:file=-",
                    "-frames:v", "1", "-f", "null", "-",
                ],
                stderr=subprocess.STDOUT,
                text=True,
            )
            y = None
            for line in info.splitlines():
                if "YAVG=" in line:
                    y = float(line.rsplit("=", 1)[-1])
            if y is None:
                raise AssertionError(f"no YAVG for {path} frame {frame}: {info[-400:]}")
            return y

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name, color in (("2026-01-02-run-a.mp4", "red"), ("2026-01-02-run-b.mp4", "blue")):
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=30:d=6",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                        str(root / name),
                    ],
                    check=True,
                )
            table = edl.empty_program("2026-01-02-demo")
            edl.set_source_sync(
                table,
                [
                    {"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0},
                    {"clip": "2026-01-02-run-b.mp4", "fit": "run.fit", "offset_s": 6.0},
                ],
            )
            edl.upsert_keeps(
                table,
                [
                    {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 6.0},
                    {"clip": "2026-01-02-run-b.mp4", "src_start_s": 0.0, "src_end_s": 6.0},
                ],
            )
            for seg in table["program"]:
                seg["hud"] = False
            self.assertEqual(len(edl.wind_transitions(table)), 1)
            segments = final_export.plan_confirmed_segments(table)
            self.assertEqual(len(segments), 1)
            self.assertEqual(segments[0].frames, 360)
            dest = root / "seg-000.mp4"
            cmd = final_export.confirmed_segment_cmd(
                root, table, segments[0], [], [],
                [("0:00:01.00", "0:00:02.00", "风")],
                None, root, 0, dest, test_codec="libx264",
            )
            graph = cmd[cmd.index("-filter_complex") + 1]
            self.assertIn("hstack=inputs=2", graph)
            self.assertIn("dblur=angle=0:radius=135", graph)
            self.assertIn("trim=end_frame=14[whip1]", graph)
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            final_export._require_segment_frames(dest, 360, first=True)
            self.assertEqual(final_export._count_frames(dest), 360)
            # 无缝甩镜：接缝前后均不应出现纯黑边（红/蓝亮度都 > 30）
            red_body = y_of(dest, 90, "crop=16:90:0:0")
            seam_left = y_of(dest, 179, "crop=16:90:0:0")
            seam_right = y_of(dest, 180, "crop=16:90:1904:0")
            blue_body = y_of(dest, 270, "crop=16:90:1904:0")
            self.assertGreater(red_body, 60)
            self.assertGreater(seam_left, 25, (red_body, seam_left, seam_right, blue_body))
            self.assertGreater(seam_right, 25, (red_body, seam_left, seam_right, blue_body))
            self.assertLess(seam_left, red_body - 10, (red_body, seam_left, seam_right, blue_body))

    def test_ffmpeg_still_insert_writes_its_frames_and_silence(self) -> None:
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg not installed")
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import final_export

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=green:s=160x90",
                    "-frames:v", "1", str(root / "card.jpg"),
                ],
                check=True,
            )
            for name, color in (("2026-01-02-run-a.mp4", "red"), ("2026-01-02-run-b.mp4", "blue")):
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=30:d=1",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                        str(root / name),
                    ],
                    check=True,
                )
            table = edl.empty_program("2026-01-02-demo")
            edl.set_source_sync(table, [{"clip": "2026-01-02-run-a.mp4", "fit": "run.fit", "offset_s": 0.0}])
            edl.upsert_keeps(
                table,
                [
                    {"clip": "2026-01-02-run-a.mp4", "src_start_s": 0.0, "src_end_s": 1.0},
                    {"clip": "2026-01-02-run-b.mp4", "src_start_s": 0.0, "src_end_s": 1.0},
                ],
            )
            edl.add_insert(
                table,
                {
                    "id": "card",
                    "clip": "card.jpg",
                    "src_start_s": 0.0,
                    "src_end_s": 1.0,
                    "after_id": table["program"][0]["id"],
                    "transition": "cut",
                },
            )
            for seg in table["program"]:
                seg["hud"] = False
            segments = final_export.plan_confirmed_segments(table)
            self.assertEqual(sum(seg.frames for seg in segments), 90)
            dest = root / "seg-000.mp4"
            cmd = final_export.confirmed_segment_cmd(
                root, table, segments[0], [], [], [], None, root, 0, dest, test_codec="libx264",
            )
            card = str(root / "card.jpg")
            at = cmd.index(card)
            self.assertEqual(cmd[at - 7:at], ["-loop", "1", "-framerate", "30", "-t", "1.000000", "-i"])
            self.assertNotIn("-ss", cmd[at - 7:at])
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            final_export._require_segment_frames(dest, 90, first=True)
            audio = root / "program-audio.m4a"
            audio_cmd = final_export.program_audio_cmd(root, table, None, audio)
            self.assertTrue(any(item.startswith("anullsrc=") for item in audio_cmd))
            self.assertNotIn(card, audio_cmd)
            subprocess.run(audio_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertGreater(final_export.probe_duration(audio), 2.5)

    def test_overlay_cli_fade_and_hold_last_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            table = _ready()
            edl.save(media, table)
            (media / "overlays").mkdir()
            (media / "overlays" / "card.mov").write_bytes(b"fake")
            dur = edl.program_duration(table)
            rc = edl.main([
                "--media-dir", str(media),
                "overlay",
                "--asset", "overlays/card.mov",
                "--start", "2.0",
                "--end", "12.0",
                "--fade-in", "0.4",
                "--fade-out", "0.5",
                "--hold-last",
                "--role", "graphic",
                "--expect-duration", f"{dur:.3f}",
            ])
            self.assertEqual(rc, 0)
            loaded = edl.load_media(media)
            ov = loaded["overlays"][0]
            self.assertAlmostEqual(ov["fade_in"], 0.4)
            self.assertAlmostEqual(ov["fade_out"], 0.5)
            self.assertTrue(ov["hold_last"])
            self.assertEqual(edl.validate(loaded, require_frozen=False), [])

            with self.assertRaises(ValueError):
                edl.add_overlay(loaded, {
                    "asset": "overlays/card.mov", "program_start_s": 2.0, "program_end_s": 3.0,
                    "fade_in": -0.1, "role": "graphic",
                }, expect_duration_s=dur)
            with self.assertRaises(ValueError):
                edl.add_overlay(loaded, {
                    "asset": "overlays/card.mov", "program_start_s": 2.0, "program_end_s": 2.5,
                    "fade_in": 0.3, "fade_out": 0.3, "role": "graphic",
                }, expect_duration_s=dur)
            with self.assertRaises(ValueError):
                edl.add_overlay(loaded, {
                    "asset": "overlays/card.mov", "program_start_s": 2.0, "program_end_s": 4.0,
                    "hold_last": "yes", "role": "graphic",
                }, expect_duration_s=dur)

            import copy

            bad = copy.deepcopy(loaded)
            bad["overlays"][0]["fade_in"] = 9.8
            bad["overlays"][0]["fade_out"] = 0.5
            self.assertTrue(any("fade_in + fade_out" in p for p in edl.validate(bad, require_frozen=False)))

    def test_cross_segment_overlay_fade_and_hold_last_real_ffmpeg(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "assemble"))
        import final_export

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "raw").mkdir()
            (root / "overlays").mkdir()
            work = root / "work"
            work.mkdir()
            base_mp4 = root / "raw" / "2026-01-02-open.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=30:d=6.0",
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=6.0",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                str(base_mp4),
            ], check=True)
            # 1) Static RGBA PNG covering left half (x<80) in bright red, right half transparent.
            card_png = root / "overlays" / "card.png"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i",
                "color=c=black@0.0:s=160x90:d=0.04,format=rgba,"
                "geq=r='250':g='10':b='10':a='if(lt(X,80),255,0)'",
                "-frames:v", "1", str(card_png),
            ], check=True)
            # 2) Short 1.0s 24fps qtrle RGBA .mov covering right half (x>=80); last frame R=240, G=200, B=40.
            intro_mov = root / "overlays" / "intro.mov"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i",
                "color=c=black@0.0:s=160x90:r=24:d=1.0,format=rgba,"
                "geq=r='if(eq(N,23),240,N*4)':g='if(eq(N,23),200,40)':b='40':a='if(gte(X,80),255,0)'",
                "-c:v", "qtrle", "-pix_fmt", "argb", str(intro_mov),
            ], check=True)

            table = edl.empty_program("2026-01-02-ov-demo")
            edl.upsert_keeps(table, [{"clip": "raw/2026-01-02-open.mp4", "src_start_s": 0.0, "src_end_s": 6.0}])
            dur = edl.program_duration(table)
            # PNG starts at 2.75s with 0.5s fade-in -> segment cut at 3.0s splits mid-fade-in!
            edl.add_overlay(table, {
                "asset": "overlays/card.png", "program_start_s": 2.75, "program_end_s": 5.5,
                "fade_in": 0.5, "fade_out": 0.5, "role": "graphic",
            }, expect_duration_s=dur)
            # 1s 24fps .mov starts at 1.0s, held to 5.0s with 0.5s fade-out -> seg1 enters _hold_tail!
            edl.add_overlay(table, {
                "asset": "overlays/intro.mov", "program_start_s": 1.0, "program_end_s": 5.0,
                "hold_last": True, "fade_out": 0.5, "role": "graphic",
            }, expect_duration_s=dur)

            import dataclasses

            cues = [("0:00:00.00", "0:00:00.50", "test")]
            spec = dataclasses.replace(
                final_export.FINAL_SPEC,
                timeline=dataclasses.replace(final_export.FINAL_SPEC.timeline, width=160, height=90),
            )
            seg0 = final_export.ExportSegment(0, 90)    # 0.0 .. 3.0s
            seg1 = final_export.ExportSegment(90, 180)  # 3.0 .. 6.0s
            out0 = work / "seg0.mp4"
            out1 = work / "seg1.mp4"
            for idx, (seg, dest) in enumerate(((seg0, out0), (seg1, out1))):
                cmd = final_export.confirmed_segment_cmd(
                    root, table, seg, [], [], cues, None, work, idx, dest, test_codec="libx264", spec=spec
                )
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                final_export._require_segment_frames(dest, seg.frames, first=(idx == 0))

            def sample_rgb(video: Path, frame_idx: int, x: int) -> tuple[int, int, int]:
                raw = subprocess.check_output([
                    "ffmpeg", "-v", "error", "-i", str(video),
                    "-vf", f"select=eq(n\\,{frame_idx})", "-frames:v", "1",
                    "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
                ])
                off = (45 * 160 + x) * 3
                return raw[off], raw[off + 1], raw[off + 2]

            # seg0 t=2.5s (frame 75): mov is holding last frame on right half (R~240,G~200), left half still blue
            l_s0 = sample_rgb(out0, 75, 40)
            r_s0 = sample_rgb(out0, 75, 120)
            self.assertGreater(l_s0[2], 200)
            self.assertGreater(r_s0[0], 210)
            self.assertGreater(r_s0[1], 175)

            # seg1 t=0.0s (frame 0 = global 3.0s): PNG is 50% into 0.5s fade-in on left; mov holds last frame on right
            l_s1_start = sample_rgb(out1, 0, 40)
            r_s1_start = sample_rgb(out1, 0, 120)
            self.assertTrue(80 < l_s1_start[0] < 170, f"expected ~50% red mid-fade-in, got {l_s1_start}")
            self.assertGreater(r_s1_start[0], 210, f"expected held last frame in seg1, got {r_s1_start}")
            self.assertGreater(r_s1_start[1], 175, f"expected held last frame green in seg1, got {r_s1_start}")

            # seg1 t=0.5s (frame 15 = global 3.5s): PNG fully opaque red on left; mov still holding last frame on right
            l_s1_full = sample_rgb(out1, 15, 40)
            self.assertGreater(l_s1_full[0], 220, f"expected full red, got {l_s1_full}")
            self.assertLess(l_s1_full[2], 40)

            # seg1 t=1.75s (frame 52 = global 4.75s): mov 50% faded out on right; PNG still full red on left
            r_s1_mid_out = sample_rgb(out1, 52, 120)
            self.assertTrue(70 < r_s1_mid_out[0] < 180, f"expected mid fade-out on mov, got {r_s1_mid_out}")

            # seg1 t=2.8s (frame 84 = global 5.8s): both overlays ended -> pure blue background everywhere
            l_s1_end = sample_rgb(out1, 84, 40)
            r_s1_end = sample_rgb(out1, 84, 120)
            self.assertGreater(l_s1_end[2], 220)
            self.assertLess(l_s1_end[0], 30)
            self.assertGreater(r_s1_end[2], 220)
            self.assertLess(r_s1_end[0], 30)

    def test_locate_program_span_and_cli_locate_lead(self) -> None:
        table = edl.empty_program("2026-12-25-demo")
        edl.upsert_keeps(
            table,
            [
                {"clip": "raw/2026-12-25-open.mp4", "src_start_s": 2.0, "src_end_s": 12.0},
                {"clip": "raw/2026-12-25-run-a.mp4", "src_start_s": 10.0, "src_end_s": 40.0},
                {"clip": "raw/2026-12-25-run-a.mp4", "src_start_s": 50.0, "src_end_s": 80.0},
            ],
        )
        # 落在 run-a 第一段内部：program 15..22s -> src 15..22s (因为 open 占 0..10s，run-a 从 src=10 开始)
        m_single = edl.locate_program_span(table, 15.0, 22.0)
        self.assertEqual(len(m_single), 1)
        self.assertEqual(m_single[0]["clip"], "raw/2026-12-25-run-a.mp4")
        self.assertAlmostEqual(m_single[0]["src_start_s"], 15.0)
        self.assertAlmostEqual(m_single[0]["src_end_s"], 22.0)
        self.assertTrue(m_single[0]["hud"])
        cmd = edl.format_lead_command("/tmp/m", m_single[0])
        self.assertIn("lead --clip raw/2026-12-25-run-a.mp4 --start 15.000 --end 22.000 --hud", cmd)
        cmd_no_hud = edl.format_lead_command("/tmp/m", m_single[0], hud=False)
        self.assertNotIn("--hud", cmd_no_hud)

        # 横跨句间刀（program 38..43s：前段 src 38..40s，后段 src 50..53s）
        m_cross = edl.locate_program_span(table, 38.0, 43.0)
        self.assertEqual(len(m_cross), 2)
        self.assertAlmostEqual(m_cross[0]["src_start_s"], 38.0)
        self.assertAlmostEqual(m_cross[0]["src_end_s"], 40.0)
        self.assertAlmostEqual(m_cross[1]["src_start_s"], 50.0)
        self.assertAlmostEqual(m_cross[1]["src_end_s"], 53.0)

        # 边界 0.0002s 伪重叠不产出 0 秒片段
        m_edge = edl.locate_program_span(table, 10.0 - 0.0002, 15.0)
        self.assertEqual(len(m_edge), 1)
        self.assertEqual(m_edge[0]["clip"], "raw/2026-12-25-run-a.mp4")

        with self.assertRaises(ValueError):
            edl.locate_program_span(table, 100.0, 105.0)
        with self.assertRaises(ValueError):
            edl.locate_program_span(table, 60.0, 75.0)

        # CLI locate-lead：--json、纯文本单段（支持 MM:SS 与 --no-hud）以及跨多段文本输出
        import json

        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            edl.save(media, table)
            cli = [sys.executable, str(Path(__file__).resolve().parent / "program_edl.py"), "--media-dir", str(media)]
            out_json = subprocess.check_output(
                [*cli, "locate-lead", "--start", "0:00:15.00", "--end", "00:22", "--json"],
                text=True,
            )
            payload = json.loads(out_json)
            self.assertEqual(len(payload), 1)
            self.assertAlmostEqual(payload[0]["src_start_s"], 15.0)
            self.assertIn("--hud", payload[0]["command"])

            out_txt = subprocess.check_output(
                [*cli, "locate-lead", "--start", "15", "--end", "22", "--no-hud"],
                text=True,
            )
            self.assertIn("match:", out_txt)
            self.assertNotIn("--hud", out_txt)

            out_cross = subprocess.check_output(
                [*cli, "locate-lead", "--start", "38", "--end", "43", "--hud"],
                text=True,
            )
            self.assertIn("crosses 2 segments", out_cross)
            self.assertIn("suggested (longest segment):", out_cross)
            self.assertIn("--hud", out_cross)


class TodoTest(unittest.TestCase):
    def test_later_steps_cannot_skip_ahead(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            with self.assertRaises(ValueError):
                todo.mark(media, "preview", "done")
            todo.mark(media, "ingest", "done")
            todo.mark(media, "edl", "done")
            todo.mark(media, "hud-record", "done")
            todo.mark(media, "layout", "done")
            with self.assertRaises(ValueError):
                todo.mark(media, "hud-render", "done")
            todo.mark(media, "preview", "done")
            todo.mark(media, "subs", "waiting-review")
            todo.mark(media, "hud-render", "done")
            todo.mark(media, "loudness-measure", "done")
            self.assertEqual(todo.load(media)["subs"], "waiting-review")
            with self.assertRaises(ValueError):
                todo.mark(media, "final-export", "done")
            with self.assertRaises(ValueError):
                todo.mark(media, "subs", "confirmed")
            todo.mark(media, "subs", "aligned")
            todo.mark(media, "subs", "confirmed", confirmed=True)
            with self.assertRaises(ValueError):
                todo.assert_export_allowed(media) if False else todo.mark(media, "final-qc", "done")
            todo.mark(media, "final-export", "done")
            todo.mark(media, "final-qc", "done")
            todo.assert_pack_allowed(media)
            with self.assertRaises(ValueError):
                todo.assert_publish_allowed(media)
            text = todo.todo_path(media).read_text(encoding="utf-8")
            self.assertRegex(text, r"- \[x\] subs: \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} confirmed —")
            self.assertRegex(text, r"- \[ \] cleanup: pending —")
            self.assertIn("原片对齐", text)
            again = todo.parse(text)
            self.assertEqual(again["subs"], "confirmed")
            self.assertEqual(again["youtube"], "pending")
            self.assertEqual(again["cleanup"], "pending")
            self.assertEqual(again.times["youtube"], "")
            self.assertEqual(again.times["cleanup"], "")
            self.assertRegex(again.times["subs"], r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")

    def test_export_gate_requires_confirmed_subs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media = Path(td)
            for step in ("ingest", "edl", "hud-record", "layout", "preview"):
                todo.mark(media, step, "done")
            todo.mark(media, "subs", "waiting-review")
            with self.assertRaises(ValueError):
                todo.assert_export_allowed(media)
            todo.mark(media, "subs", "confirmed", confirmed=True)
            todo.assert_export_allowed(media)


if __name__ == "__main__":
    unittest.main()
