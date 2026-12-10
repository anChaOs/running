#!/usr/bin/env python3
"""refine_subs.py 与 draft_subs 停顿流自检（无模型、无音频）。

运行：.venv/bin/python tools/subs/test_refine_subs.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import draft_subs as ds  # noqa: E402
import refine_subs as rs  # noqa: E402
import subs_core as sc  # noqa: E402


def C(s: float, e: float, text: str) -> sc.Cue:
    return sc.Cue(s, e, text)


def W(s: float, e: float, w: str, p: float = 0.95) -> sc.Word:
    return sc.Word(s, e, w, p)


def test_pause_stream_format():
    toks = [
        W(0.0, 0.8, "我第一次跑步"),
        W(0.85, 1.3, "就是三公里"),
        W(1.85, 2.3, "配速", p=0.45),
        W(2.32, 2.8, "八分多"),
        W(4.80, 5.2, "后来"),
    ]
    out = ds.format_pause_stream(toks)
    assert "[00:00.00]" in out, out
    assert "[0.55s]" in out, out
    assert "{配速?0.45}" in out, out
    assert "[00:04.80] 后来" in out, out


def test_pinyin_lock_allows_homophones_and_numbers():
    draft = [
        C(0.0, 2.0, "上马恢复的七七八八了"),
        C(2.2, 4.0, "跑了三公里配速五分半"),
        C(4.2, 6.0, "测一下乳酸域"),
    ]
    # 拆行 + 同音纠错（的→得、域→阈）+ 数字格式（三→3、五→5）
    edited = [
        C(0.0, 1.0, "上马恢复得"),
        C(1.0, 2.0, "七七八八了"),
        C(2.2, 3.0, "跑了3公里"),
        C(3.0, 4.0, "配速5分半"),
        C(4.2, 6.0, "测一下乳酸阈"),
    ]
    glossary = rs.load_glossary(rs.DEFAULT_GLOSSARY)
    edits = rs.check_pinyin_lock(draft, edited, glossary=glossary)
    blocked = [e for e in edits if e.severity == "block"]
    assert not blocked, blocked
    reasons = {e.reason for e in edits}
    assert "同音纠错" in reasons, edits
    assert "数字格式" in reasons, edits


def test_pinyin_lock_blocks_polishing_and_deletion():
    draft = [
        C(0.0, 2.0, "我的脚脚的左脚受了点伤"),
        C(2.2, 4.0, "其实我觉得完全没有问题"),
    ]
    edited = [
        C(0.0, 2.0, "我的左脚受了点伤"),          # 擅自删掉口语重复
        C(2.2, 4.0, "我认为毫无问题"),            # 擅自把口语润色成书面语
    ]
    edits = rs.check_pinyin_lock(draft, edited)
    blocked = [e for e in edits if e.severity == "block"]
    assert len(blocked) >= 2, edits
    reasons = {e.reason for e in blocked}
    assert "疑似删字" in reasons, edits
    assert "疑似润色/非同音改写" in reasons, edits


def test_pinyin_lock_warns_filler_delete_only():
    draft = [C(0.0, 2.0, "呃周四抱歉")]
    edited = [C(0.0, 2.0, "周四抱歉")]
    edits = rs.check_pinyin_lock(draft, edited)
    assert len(edits) == 1 and edits[0].severity == "warn", edits


def test_near_homophone_allowed():
    draft = [C(0.0, 2.0, "今天心律很稳")]
    edited = [C(0.0, 2.0, "今天心率很稳")]
    edits = rs.check_pinyin_lock(draft, edited)
    assert len(edits) == 1 and edits[0].severity == "allow", edits


def test_low_prob_and_hygiene_report():
    words = [
        W(0.0, 0.5, "今天", p=0.95),
        W(0.5, 1.0, "配速", p=0.42),
        W(1.0, 1.5, "还可以", p=0.92),
    ]
    edited = [
        C(0.0, 1.6, "今天配速还可以"),
        C(1.8, 3.0, "这是一个超过十六个字的非常非常长的单行字幕测试"),
        C(3.1, 4.0, "大概跑了18"),
        C(4.1, 5.0, "公里左右"),
    ]
    low_rows = rs.find_low_prob_cues(edited, words, low_prob=0.60)
    assert len(low_rows) == 1 and "配速(0.42)" in low_rows[0]["detail"], low_rows

    hyg = rs.check_split_hygiene(edited, max_chars=16)
    kinds = {r["kind"] for r in hyg}
    assert "偏长行" in kinds, hyg
    assert "数字单位拆开" in kinds, hyg

    rep = rs.render_report("subtitles.txt", len(edited), [], low_rows, hyg)
    assert "护栏通过" in rep and "配速(0.42)" in rep, rep


def test_polyphone_and_decimal_number_allowed():
    draft = [
        C(0.0, 2.0, "慢慢的跑了十五点九八公里"),
        C(2.2, 4.0, "脚趾有一点痛"),
    ]
    edited = [
        C(0.0, 2.0, "慢慢地跑了15.98公里"),
        C(2.2, 4.0, "脚趾有一点痛"),
    ]
    edits = rs.check_pinyin_lock(draft, edited)
    blocked = [e for e in edits if e.severity == "block"]
    assert not blocked, edits
    reasons = {e.reason for e in edits}
    assert "同音纠错" in reasons and "数字格式" in reasons, edits


def test_report_escapes_pipe():
    rep = rs.render_report("subtitles.txt", 1, [], [], [{"kind": "偏长行", "i": 1, "start": 0.0, "text": "A|B测试", "detail": "x|y"}])
    assert "A\\|B测试" in rep and "x\\|y" in rep, rep


def test_glossary_anchor_blocks_synonym_polishing_and_allows_proper_nouns():
    glossary = rs.load_glossary(rs.DEFAULT_GLOSSARY)
    # 1. 非同音润色即使命中词库也必须拦截（重点→核心、腿紧→抽筋、吃东西→补给）
    bad_draft = [
        C(0.0, 2.0, "今天的重点是稳住"),
        C(2.2, 4.0, "跑完觉得有点腿紧"),
        C(4.2, 6.0, "半程记得吃东西"),
    ]
    bad_edited = [
        C(0.0, 2.0, "今天的核心是稳住"),
        C(2.2, 4.0, "跑完觉得有点抽筋"),
        C(4.2, 6.0, "半程记得补给"),
    ]
    bad_edits = rs.check_pinyin_lock(bad_draft, bad_edited, glossary=glossary)
    blocked = [e for e in bad_edits if e.severity == "block"]
    assert len(blocked) == 3, bad_edits

    # 2. 生僻多字专名纠错（卡进树→髂胫束）与英文专名（阔罗斯→COROS）放行
    good_draft = [
        C(0.0, 2.0, "感觉有点卡进树不适"),
        C(2.2, 4.0, "手表用的阔罗斯"),
    ]
    good_edited = [
        C(0.0, 2.0, "感觉有点髂胫束不适"),
        C(2.2, 4.0, "手表用的COROS"),
    ]
    good_edits = rs.check_pinyin_lock(good_draft, good_edited, glossary=glossary)
    assert all(e.severity == "allow" for e in good_edits) and len(good_edits) == 2, good_edits


def test_load_glossary_merges_episode_terms():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)
        (p / "episode.md").write_text("专名：吞噬星空、邪气凛然\n", encoding="utf-8")
        g = rs.load_glossary(rs.DEFAULT_GLOSSARY, near_txt=p / "subtitles.txt")
        assert "配速" in g and "吞噬星空" in g and "邪气凛然" in g


def main() -> int:
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
