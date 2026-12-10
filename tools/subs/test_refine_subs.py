#!/usr/bin/env python3
"""refine_subs.py 与 draft_subs 停顿流自检（无模型、无音频）。

运行：.venv/bin/python tools/subs/test_refine_subs.py
"""
from __future__ import annotations

import subprocess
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
    # 真实近音：平翘舌（思→师）、前后鼻音（星→心）、n/l（蓝→南）
    draft = [C(0.0, 2.0, "今天思星蓝状态很好")]
    edited = [C(0.0, 2.0, "今天师心南状态很好")]
    edits = rs.check_pinyin_lock(draft, edited)
    assert len(edits) == 1 and edits[0].severity == "allow" and edits[0].reason == "近音纠错", edits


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
        C(4.1, 5.0, "公里左右，"),
    ]
    low_rows = rs.find_low_prob_cues(edited, words, low_prob=0.60)
    assert len(low_rows) == 1 and "配速(0.42)" in low_rows[0]["detail"], low_rows
    # 低置信行时间戳应指向词级起点（0.50）而非整行起点（0.00）
    assert abs(low_rows[0]["start"] - 0.5) < 0.01, low_rows

    hyg = rs.check_split_hygiene(edited, max_chars=16)
    kinds = {r["kind"] for r in hyg}
    assert "偏长行" in kinds, hyg
    assert "数字单位拆开" in kinds, hyg
    assert "残留标点" in kinds, hyg

    rep = rs.render_report("subtitles.txt", len(edited), [], low_rows, hyg)
    assert "护栏通过" in rep and "配速(0.42)" in rep, rep


def test_split_reuse_timestamp_uses_word_pause():
    # 阶段一拆出的两行沿用同一时间戳，但词间实际有 0.50s 停顿 → 不应误报「词组拆开」
    words = [
        W(0.0, 0.8, "今天"),
        W(0.8, 1.6, "跑完了"),
        W(2.1, 2.8, "明天"),
        W(2.8, 3.5, "休息"),
    ]
    edited = [
        C(0.0, 3.5, "今天跑完了"),
        C(0.0, 3.5, "明天休息"),
    ]
    hyg = rs.check_split_hygiene(edited, words=words)
    assert not any(r["kind"] == "词组拆开" for r in hyg), hyg

    # 词间紧贴（0.05s）且收尾挂在「的」→ 必须报「词组拆开」
    tight_words = [
        W(0.0, 0.8, "今天的"),
        W(0.85, 1.6, "训练"),
    ]
    tight_edited = [
        C(0.0, 1.6, "今天的"),
        C(0.0, 1.6, "训练"),
    ]
    hyg_tight = rs.check_split_hygiene(tight_edited, words=tight_words)
    assert any(r["kind"] == "词组拆开" for r in hyg_tight), hyg_tight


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


def test_number_equiv_percent_oral_pace_and_decimal_guard():
    # 合法数字格式等价：百分比、全角％、口语省尾单位、万、配速冒号
    good_pairs = [
        ("心率控制在百分之八十", "心率控制在80%"),
        ("心率控制在百分之八十", "心率控制在80％"),
        ("今天心率一百五", "今天心率150"),
        ("跑了一万米", "跑了10000米"),
        ("配速四分三十", "配速4:30"),
        ("配速五分零五", "配速5:05"),
        ("半程21点0975已经到了", "半程21.0975已经到了"),
    ]
    for a, b in good_pairs:
        edits = rs.check_pinyin_lock([C(0.0, 2.0, a)], [C(0.0, 2.0, b)])
        assert edits and all(e.severity == "allow" and e.reason == "数字格式" for e in edits), (a, b, edits)

    # 非法数字误改必须拦截：口语一百五误写成 105、丢小数点
    bad_pairs = [
        ("今天心率一百五", "今天心率105"),
        ("跑了一点五公里", "跑了15公里"),
        ("跑了15.98公里", "跑了1598公里"),
    ]
    for a, b in bad_pairs:
        edits = rs.check_pinyin_lock([C(0.0, 2.0, a)], [C(0.0, 2.0, b)])
        assert any(e.severity == "block" for e in edits), (a, b, edits)


def test_report_escapes_pipe_and_marks_truncation():
    blocked = [
        rs.EditItem("replace", "甲", "乙", i, float(i), "甲|乙", "疑似润色/非同音改写", "block")
        for i in range(1, 5)
    ]
    warned = [
        rs.EditItem("delete", "呃", "", i, float(i), "测试", "删语气词（需确认）", "warn")
        for i in range(1, 5)
    ]
    rep = rs.render_report(
        "subtitles.txt",
        4,
        blocked + warned,
        [],
        [{"kind": "偏长行", "i": 1, "start": 0.0, "text": "A|B测试", "detail": "x|y"}],
        max_rows=2,
    )
    assert "A\\|B测试" in rep and "x\\|y" in rep, rep
    assert "另有 2 处" in rep, rep
    assert rep.count("另有 2 处") == 2, rep


def test_glossary_anchor_blocks_synonym_polishing_and_allows_proper_nouns():
    glossary = rs.load_glossary(rs.DEFAULT_GLOSSARY)
    # 1. 非同音润色与意译缩写即使命中词库也必须拦截
    bad_pairs = [
        ("今天的重点是稳住", "今天的核心是稳住"),
        ("跑完觉得有点腿疼", "跑完觉得有点抽筋"),
        ("半程记得吃东西", "半程记得补给"),
        ("今天跑一个慢长跑", "今天跑一个轻松跑"),
        ("赛前休息很重要", "赛前减量很重要"),
        ("普通鞋穿起来还行", "碳板鞋穿起来还行"),
        ("测一下最小心率", "测一下最大心率"),
        ("这周打算减跑量", "这周打算堆跑量"),
        ("打破了个人最好成绩", "打破了PB"),
        ("周日跑一个长距离慢跑", "周日跑一个LSD"),
        ("我买了个佳明表", "我买了个Garmin表"),
        ("测一下最大摄氧量", "测一下VO2max"),
        ("今天状态很好", "今天状态PB"),
        ("这双鞋随便穿", "这双鞋Nike穿"),
        ("这块表不错", "这块表COROS"),
    ]
    for a, b in bad_pairs:
        edits = rs.check_pinyin_lock([C(0.0, 2.0, a)], [C(0.0, 2.0, b)], glossary=glossary)
        assert any(e.severity == "block" for e in edits), (a, b, edits)

    # 局部同音（紧=筋）不静默放行，降级到 warn 供人工确认
    warn_edits = rs.check_pinyin_lock([C(0.0, 2.0, "跑完觉得有点腿紧")], [C(0.0, 2.0, "跑完觉得有点抽筋")], glossary=glossary)
    assert len(warn_edits) == 1 and warn_edits[0].severity == "warn", warn_edits

    # 2. 生僻多字专名纠错与音译/拼写英文专名放行
    good_pairs = [
        ("感觉有点卡进树不适", "感觉有点髂胫束不适"),
        ("穿了一双亚克士", "穿了一双亚瑟士"),
        ("今天练法特拉克", "今天练法特莱克"),
        ("手表用的阔罗斯", "手表用的COROS"),
        ("手表用的嘎敏", "手表用的Garmin"),
        ("穿了一双奈克", "穿了一双Nike"),
        ("今天刷了皮比", "今天刷了PB"),
        ("手表用的garman", "手表用的Garmin"),
    ]
    for a, b in good_pairs:
        edits = rs.check_pinyin_lock([C(0.0, 2.0, a)], [C(0.0, 2.0, b)], glossary=glossary)
        assert edits and all(e.severity == "allow" for e in edits), (a, b, edits)


def test_no_episode_md_avoids_false_blocks_and_filters_particle_noise():
    # 不依赖 episode.md（空词库）时，真实语音近音与低置信听错均不硬拦截（降级为 warn 或 allow）
    words = [
        W(0.0, 0.5, "用的配速是", p=0.95),
        W(0.5, 1.0, "八分多倍", p=0.50),
        W(1.0, 1.5, "老婆", p=0.39),
        W(1.5, 2.0, "太难受了", p=0.95),
        W(2.0, 2.5, "啊", p=0.45),
        W(2.5, 3.0, "我家", p=0.52),
        W(3.0, 3.3, "是", p=0.20),
        W(3.3, 4.0, "运动员", p=0.95),
    ]
    draft = [
        C(0.0, 1.0, "用的配速是八分多倍"),
        C(1.0, 2.5, "老婆太难受了啊"),
        C(2.5, 4.0, "我家是运动员"),
        C(4.0, 6.0, "生活中也调整过来"),
        C(6.0, 8.0, "身体分泌多么安"),
        C(8.0, 10.0, "我最近开始疏光了"),
        C(10.0, 12.0, "半长的有氧期对亲手和运动技术有要求"),
        C(12.0, 14.0, "大马冠塞尸平均经历178干离分布"),
    ]
    edited = [
        C(0.0, 1.0, "用的配速是八分多配"),
        C(1.0, 2.5, "跑步太难受了啊"),
        C(2.5, 4.0, "国家二级运动员"),
        C(4.0, 6.0, "生物钟也调整过来"),
        C(6.0, 8.0, "身体分泌多巴胺"),
        C(8.0, 10.0, "我最近开始书荒了"),
        C(10.0, 12.0, "漫长的有氧期对新手和运动基础有要求"),
        C(12.0, 14.0, "大满贯赛事平均心率178概率分布"),
    ]
    edits = rs.check_pinyin_lock(draft, edited, glossary=set(), words=words)
    blocked = [e for e in edits if e.severity == "block"]
    assert not blocked, blocked
    # 仅含单字语气词「啊(0.45)」的低置信噪声应被过滤，不刷屏占第 4 节
    low_rows = rs.find_low_prob_cues([C(1.0, 2.5, "跑步太难受了啊")], words, low_prob=0.60)
    assert not low_rows, low_rows


def test_load_glossary_merges_episode_terms():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)
        (p / "episode.md").write_text("专名：吞噬星空、邪气凛然\n", encoding="utf-8")
        g = rs.load_glossary(rs.DEFAULT_GLOSSARY, near_txt=p / "subtitles.txt")
        assert "配速" in g and "吞噬星空" in g and "邪气凛然" in g


def test_cli_missing_explicit_words_fails():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)
        draft = p / "draft-demo.srt"
        txt = p / "subtitles.txt"
        sc.write_srt(draft, [C(0.0, 2.0, "今天跑了三公里")])
        sc.write_txt(txt, [], [C(0.0, 2.0, "今天跑了3公里")])
        res = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent / "refine_subs.py"),
                "--draft", str(draft),
                "--txt", str(txt),
                "--words", str(p / "nonexistent.words.json"),
            ],
            capture_output=True,
            text=True,
        )
        assert res.returncode != 0 and "找不到 --words" in res.stderr, (res.returncode, res.stdout, res.stderr)


def main() -> int:
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
