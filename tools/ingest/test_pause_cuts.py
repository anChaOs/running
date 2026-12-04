#!/usr/bin/env python3
"""句间刀清单：冻结前把 cut 改成 keep，不重新检测人声。"""

from __future__ import annotations

import json
import sys
import tempfile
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


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
