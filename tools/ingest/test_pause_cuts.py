#!/usr/bin/env python3
"""句间刀清单：冻结前把 cut 改成 keep，不重新检测人声。"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TOOLS / "ingest"))

import program_edl as edl  # noqa: E402
import todo_list  # noqa: E402
import trim_talk_pauses as trim  # noqa: E402


def _covers(windows, moment: float) -> bool:
    return any(start - 1e-6 <= moment <= end + 1e-6 for start, end in windows)


def test_keep_decision_restores_the_gap() -> None:
    clip = {
        "clip": "raw/open.mp4",
        "duration": 12.0,
        "speech": [[1.0, 2.0], [8.0, 9.0]],
        "keep_lead_silence": True,
        "keep_gap": 0.5,
        "outliers": [[2.0, 8.0]],
    }
    cut = trim.windows_from_saved(clip, {})
    kept = trim.windows_from_saved(clip, {trim.gap_key("raw/open.mp4", 2.0, 8.0): "keep"})
    assert not _covers(cut, 4.0)
    assert _covers(kept, 4.0)


def test_parse_only_accepts_cut_or_keep() -> None:
    text = trim.render_cut_list([("raw/open.mp4", 2.0, 8.0, "cut")])
    parsed = trim.parse_cut_list(text)
    assert parsed[trim.gap_key("raw/open.mp4", 2.0, 8.0)] == "cut"
    try:
        trim.parse_cut_list("raw/open.mp4\t2.00\t8.00\t6.00\theld\n")
    except SystemExit as exc:
        assert "cut" in str(exc)
    else:
        raise AssertionError("bad decision should fail")


def test_apply_cuts_before_freeze_and_refuses_after() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        media = Path(tmp)
        (media / "logs").mkdir()
        todo_list.init(media)
        todo_list.mark(media, "ingest", "done")
        edl.save(media, edl.empty_program("demo"))
        payload = {
            "version": 1,
            "clips": [
                {
                    "clip": "raw/demo-open.mp4",
                    "duration": 12.0,
                    "speech": [[1.0, 2.0], [8.0, 9.0]],
                    "keep_lead_silence": True,
                    "mean": 1.0,
                    "keep_gap": 0.5,
                    "outliers": [[2.0, 8.0]],
                }
            ],
        }
        (media / "logs" / "pause-cuts.json").write_text(json.dumps(payload), encoding="utf-8")
        (media / "logs" / "pause-cuts.txt").write_text(
            trim.render_cut_list([("raw/demo-open.mp4", 2.0, 8.0, "keep")]),
            encoding="utf-8",
        )
        assert trim.apply_saved_cuts(media) == 0
        table = edl.load_media(media)
        assert any(row["src_start_s"] < 4 < row["src_end_s"] for row in table["keeps"])
        assert "keep" in (media / "logs" / "pause-cuts.txt").read_text(encoding="utf-8")
        table["frozen"] = True
        edl.save(media, table)
        try:
            trim.apply_saved_cuts(media)
        except SystemExit as exc:
            assert "冻结" in str(exc)
        else:
            raise AssertionError("frozen timeline should refuse")


CLIP = "raw/2026-01-02-run-a.mp4"


def _clip_payload(rel: str = CLIP) -> dict:
    return {
        "clip": rel,
        "duration": 12.0,
        "speech": [[1.0, 2.0], [8.0, 9.0]],
        "keep_lead_silence": True,
        "mean": 1.0,
        "keep_gap": 0.5,
        "outliers": [[2.0, 8.0]],
    }


def _write_cuts(media: Path, decision: str, rel: str = CLIP) -> None:
    (media / "logs" / "pause-cuts.json").write_text(
        json.dumps({"version": 1, "clips": [_clip_payload(rel)]}, ensure_ascii=False),
        encoding="utf-8",
    )
    (media / "logs" / "pause-cuts.txt").write_text(
        trim.render_cut_list([(rel, 2.0, 8.0, decision)]),
        encoding="utf-8",
    )


def _record_cut_timeline(media: Path) -> None:
    """先 --record 出一张当时就能冻结的时间表。subs 仍是 pending。"""
    todo_list.init(media)
    todo_list.mark(media, "ingest", "done")
    table = edl.empty_program("2026-01-02-demo")
    edl.set_source_sync(table, [{"clip": CLIP, "fit": "data/run.fit", "offset_s": 0.0}])
    edl.record_hud(table, shoe_name="Fly", shoe_km_after=100.0, weather_city="shanghai")
    edl.save(media, table)
    source = media / CLIP
    source.parent.mkdir(parents=True, exist_ok=True)
    trim.record_keeps(media, [{"source": source, "windows": trim.windows_from_saved(_clip_payload(), {})}])
    _write_cuts(media, "cut")
    recorded = edl.load_media(media)
    assert not recorded.get("subs_stale")
    assert todo_list.load(media).get("subs") == "pending"
    edl.freeze(copy.deepcopy(recorded))


def _edl_seconds(path: Path) -> float:
    total = 0.0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        total += float(line.split(",")[2])
    return total


def test_apply_cuts_after_record_still_freezes_without_draft() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        media = Path(tmp)
        _record_cut_timeline(media)
        text = (media / "logs" / "pause-cuts.txt").read_text(encoding="utf-8")
        (media / "logs" / "pause-cuts.txt").write_text(text.replace("\tcut", "\tkeep"), encoding="utf-8")
        assert trim.apply_saved_cuts(media) == 0
        table = edl.load_media(media)
        assert not table.get("subs_stale")
        assert todo_list.load(media).get("subs") == "pending"
        assert any(row["src_start_s"] < 4 < row["src_end_s"] for row in table["keeps"])
        edl.freeze(copy.deepcopy(table))
        assert trim.apply_saved_cuts(media) == 0
        again = edl.load_media(media)
        assert not again.get("subs_stale")
        edl.freeze(copy.deepcopy(again))
        again["frozen"] = True
        edl.save(media, again)
        try:
            trim.apply_saved_cuts(media)
        except SystemExit as exc:
            assert "冻结" in str(exc)
        else:
            raise AssertionError("frozen timeline should refuse")


def test_apply_cuts_with_subtitle_draft_stays_stale() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        media = Path(tmp)
        _record_cut_timeline(media)
        todo_list.mark(media, "hud-record", "done")
        todo_list.mark(media, "layout", "done")
        todo_list.mark(media, "preview", "done")
        todo_list.mark(media, "subs", "waiting-review")
        assert trim.apply_saved_cuts(media) == 0
        unchanged = edl.load_media(media)
        assert not unchanged.get("subs_stale")
        edl.freeze(copy.deepcopy(unchanged))
        text = (media / "logs" / "pause-cuts.txt").read_text(encoding="utf-8")
        (media / "logs" / "pause-cuts.txt").write_text(text.replace("\tcut", "\tkeep"), encoding="utf-8")
        assert trim.apply_saved_cuts(media) == 0
        changed = edl.load_media(media)
        assert changed.get("subs_stale") is True
        assert todo_list.load(media).get("subs") == "stale"
        try:
            edl.freeze(changed)
        except ValueError as exc:
            assert "stale" in str(exc)
        else:
            raise AssertionError("a real cut change after a draft should block freeze")
        assert trim.apply_saved_cuts(media) == 0
        noop = edl.load_media(media)
        assert noop.get("subs_stale") is True
        assert todo_list.load(media).get("subs") == "stale"
        try:
            edl.freeze(noop)
        except ValueError as exc:
            assert "stale" in str(exc)
        else:
            raise AssertionError("a no-op apply must not clear an existing stale flag")


def test_apply_cuts_rewrites_preview_and_audio() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        media = Path(tmp)
        _record_cut_timeline(media)
        _silent_mp4(media / CLIP)
        todo_list.mark(media, "hud-record", "done")
        todo_list.mark(media, "layout", "done")
        assemble = TOOLS / "assemble"
        subs = TOOLS / "subs"
        for entry in (str(assemble), str(subs)):
            if entry not in sys.path:
                sys.path.insert(0, entry)
        import preview_episode

        assert preview_episode.main(["--media-dir", str(media)]) == 0
        playlist = media / "preview" / "2026-01-02-review-preview.edl"
        assert playlist.is_file()
        before = _edl_seconds(playlist)
        text = (media / "logs" / "pause-cuts.txt").read_text(encoding="utf-8")
        (media / "logs" / "pause-cuts.txt").write_text(text.replace("\tcut", "\tkeep"), encoding="utf-8")
        assert trim.apply_saved_cuts(media) == 0
        after = _edl_seconds(playlist)
        assert after > before + 1.0
        wav = media / "asr" / "2026-01-02-run-final.wav"
        assert wav.is_file()
        assert wav.stat().st_mtime >= playlist.stat().st_mtime
        with wave.open(str(wav)) as handle:
            assert handle.getnframes() > 0
        table = edl.load_media(media)
        assert not table.get("subs_stale")
        edl.freeze(copy.deepcopy(table))


def _silent_mp4(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=64x64:d=12:r=30",
            "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
            "-shortest", "-t", "12",
            str(path),
        ],
        check=True,
    )


def _wav_seconds(path: Path) -> float:
    with wave.open(str(path)) as handle:
        return handle.getnframes() / float(handle.getframerate())


def test_apply_cuts_refreshes_preview_when_overlay_is_stale() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        media = Path(tmp)
        _record_cut_timeline(media)
        _silent_mp4(media / CLIP)
        table = edl.load_media(media)
        duration = edl.program_duration(table)
        edl.add_overlay(
            table,
            {
                "asset": "covers/card.png",
                "program_start_s": 0.0,
                "program_end_s": min(1.0, duration),
                "x": "40",
                "y": "40",
            },
            expect_duration_s=duration,
        )
        edl.save(media, table)
        todo_list.mark(media, "hud-record", "done")
        todo_list.mark(media, "layout", "done")
        assemble = TOOLS / "assemble"
        if str(assemble) not in sys.path:
            sys.path.insert(0, str(assemble))
        import preview_episode

        assert preview_episode.main(["--media-dir", str(media)]) == 0
        playlist = media / "preview" / "2026-01-02-review-preview.edl"
        before = _edl_seconds(playlist)
        text = (media / "logs" / "pause-cuts.txt").read_text(encoding="utf-8")
        (media / "logs" / "pause-cuts.txt").write_text(text.replace("\tcut", "\tkeep"), encoding="utf-8")
        assert trim.apply_saved_cuts(media) == 0
        updated = edl.load_media(media)
        after = _edl_seconds(playlist)
        program_s = edl.frame_program_duration(updated)
        wav = media / "asr" / "2026-01-02-run-final.wav"
        assert wav.is_file()
        wav_s = _wav_seconds(wav)
        assert after > before + 1.0
        assert abs(after - program_s) < 0.05
        assert abs(wav_s - after) < 0.2
        assert any(row["src_start_s"] < 4 < row["src_end_s"] for row in updated["keeps"])
        assert not edl.signatures_match(
            updated["overlays"][0]["authored_signature"],
            edl.layout_signature(updated),
        )
        problems = edl.validate(updated)
        assert any("no longer matches" in item for item in problems)
        assert not any("subtitles are stale" in item for item in problems)
        try:
            edl.freeze(copy.deepcopy(updated))
        except ValueError as exc:
            assert "no longer matches" in str(exc)
        else:
            raise AssertionError("a stale overlay must still block freeze and export")


def test_rerecord_preserves_keep_decisions() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        media = Path(tmp)
        todo_list.init(media)
        todo_list.mark(media, "ingest", "done")
        edl.save(media, edl.empty_program("demo"))
        plan = {
            "path": media / "raw" / "demo-open.mp4",
            "speech": [(1.0, 2.0), (8.0, 9.0)],
            "duration": 12.0,
            "keep_lead_silence": True,
            "mean": 1.0,
            "keep_gap": 0.5,
            "outliers": [(2.0, 8.0)],
        }
        trim.commit_recorded_plans(media, [plan])
        txt = media / "logs" / "pause-cuts.txt"
        data = [line for line in txt.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
        assert data and data[0].endswith("cut")
        txt.write_text(txt.read_text(encoding="utf-8").replace("\tcut", "\tkeep"), encoding="utf-8")
        trim.commit_recorded_plans(media, [plan])
        data = [line for line in txt.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
        assert data and data[0].endswith("keep")
        table = edl.load_media(media)
        assert any(row["src_start_s"] < 4 < row["src_end_s"] for row in table["keeps"])
        assert not table.get("subs_stale")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
