#!/usr/bin/env python3
"""字幕初稿护栏校验 + 审校聚焦报告（Agent 原生模式，零外部 API）。

职责：
  1. 拼音锁校验：对比原始初稿（draft-*.srt）与 Agent 断行纠错后的 subtitles.txt，
     放行同音/近音纠错、专名/跑步词库修正、数字格式统一；拦截疑似润色、非同音改写与增删字。
  2. 审校聚焦报告：汇总「已放行修改（原→改）」「Whisper 低置信词」「偏长行与切条提醒」，
     把人工审校从通读全篇压缩到只核对高亮条目。
  3. 可选 `--export-pause`：直接从已有 `*.words.json` 生成带停顿/置信度标记的 `*.pause.txt`。

退出码：0 = 护栏通过（无疑似润色/增删字）；1 = 护栏拦截，需先回滚或复核再交人工。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import draft_subs as ds  # noqa: E402
import subs_core as sc  # noqa: E402

DEFAULT_GLOSSARY = Path(__file__).resolve().parent / "running_glossary.txt"
DEFAULT_MAX_CHARS = 16
DEFAULT_LOW_PROB = sc.LOW_PROB_DEFAULT
BRACKETS = sc.BRACKETS
HANG_END = sc.HANG_END
HANG_HEAD = sc.HANG_HEAD

_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}
_CN_NUM_RUN = re.compile(r"[零〇一二两三四五六七八九十百千万点]+")
_PCT_CN = re.compile(r"百分之([零〇一二两三四五六七八九十百千万点\d.]+)")
_PACE_COLON_FMT = re.compile(r"(\d+):(\d{2})(?!\d)")

_KEEP_DOT = "\x00"
_KEEP_COLON = "\x01"
_DEC_DOT = re.compile(r"(?<=\d)\.(?=\d)")
_PACE_COLON = re.compile(r"(?<=\d)[:：](?=\d)")
_INITIALS = ("zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n", "l", "g", "k", "h", "j", "q", "x", "r", "z", "c", "s", "y", "w")


def _lock_norm(text: str) -> str:
    """拼音锁专用归一：去标点空格转简体小写，但保留数字间小数点与配速冒号，并统一全角％→%。"""
    t = sc.to_simplified(text).replace("％", "%")
    t = _DEC_DOT.sub(_KEEP_DOT, t)
    t = _PACE_COLON.sub(_KEEP_COLON, t)
    t = sc.PUNCT.sub("", t).lower()
    return t.replace(_KEEP_DOT, ".").replace(_KEEP_COLON, ":")


def load_glossary(glossary_path: Path | None, near_txt: Path | None = None, extra_prompt: str | None = None) -> set[str]:
    """合并固定跑步词库与该期 episode.md 的专名表，返回归一化后的词集合。"""
    terms: set[str] = set()
    if glossary_path and glossary_path.is_file():
        for raw in glossary_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            n = _lock_norm(line)
            if n:
                terms.add(n)
    prompt = sc.resolve_prompt(extra_prompt, near_txt) if near_txt else (extra_prompt or None)
    if prompt:
        for t in re.split(r"[、,，;；]", prompt):
            n = _lock_norm(t.strip())
            if n:
                terms.add(n)
    return terms


def _parse_under_wan(run: str) -> int | None:
    """解析 10000 以内带十/百/千单位的中文整数，兼容口语省尾单位（一百五→150、一千二→1200）。"""
    total = 0
    num = 0
    has_num = False
    last_unit = 0
    saw_zero = False
    for ch in run:
        if ch in _CN_DIGIT:
            d = _CN_DIGIT[ch]
            if d == 0:
                saw_zero = True
                num = 0
                has_num = False
            else:
                num = d
                has_num = True
        elif ch in _CN_UNIT:
            unit = _CN_UNIT[ch]
            if not has_num and unit == 10 and total == 0:
                num = 1
            elif not has_num:
                return None
            total += num * unit
            last_unit = unit
            num = 0
            has_num = False
            saw_zero = False
        else:
            return None
    if has_num:
        if last_unit >= 100 and not saw_zero:
            total += num * (last_unit // 10)
        else:
            total += num
    return total


def _cn_int_to_digits(run: str) -> str:
    if not run:
        return run
    if not any(c in "十百千万" for c in run):
        # 逐位报数（如「一四三」「二零二六」「三四」「零五」）
        return "".join(str(_CN_DIGIT[c]) for c in run) if all(c in _CN_DIGIT for c in run) else run
    if "万" in run:
        parts = run.split("万", 1)
        if not parts[0] or "万" in parts[1]:
            return run
        left_s = _cn_int_to_digits(parts[0])
        if not left_s.isdigit():
            return run
        left_val = int(left_s)
        right = parts[1]
        if not right:
            return str(left_val * 10000)
        if len(right) == 1 and right in _CN_DIGIT and _CN_DIGIT[right] != 0:
            # 「三万五」= 35000
            return str(left_val * 10000 + _CN_DIGIT[right] * 1000)
        if not any(c in _CN_UNIT for c in right):
            # 「一万零五」→ 10005
            if right[0] in ("零", "〇") and len(right) == 2 and right[1] in _CN_DIGIT:
                return str(left_val * 10000 + _CN_DIGIT[right[1]])
            return run
        right_val = _parse_under_wan(right)
        return str(left_val * 10000 + right_val) if right_val is not None else run
    val = _parse_under_wan(run)
    return str(val) if val is not None else run


def _cn_run_to_digits(run: str) -> str:
    """把常见口语中文数字转成阿拉伯数字串，用于判断「三公里↔3公里」「十五点九八↔15.98」「一百五↔150」等价。"""
    if "点" in run:
        parts = run.split("点", 1)
        if not parts[0] or not parts[1] or not all(c in _CN_DIGIT for c in parts[1]):
            return run
        left = _cn_int_to_digits(parts[0])
        right = "".join(str(_CN_DIGIT[c]) for c in parts[1])
        return f"{left}.{right}" if left.isdigit() else run
    return _cn_int_to_digits(run)


def _normalize_numbers(text: str) -> str:
    t = _lock_norm(text)
    t = _PCT_CN.sub(r"\1%", t)
    t = _CN_NUM_RUN.sub(lambda m: _cn_run_to_digits(m.group(0)), t)
    t = _PACE_COLON_FMT.sub(r"\1分\2", t)
    return t


def is_number_equiv(old: str, new: str) -> bool:
    if not old or not new:
        return False
    a, b = _normalize_numbers(old), _normalize_numbers(new)
    if a != b:
        return False
    # 必须确实涉及数字或中文数词
    return bool(re.search(r"\d", a))


def _get_pinyin_sets():
    try:
        from pypinyin import Style, pinyin  # noqa: PLC0415
    except ModuleNotFoundError as exc:
        raise SystemExit("缺少 pypinyin，请先安装：.venv/bin/pip install pypinyin") from exc
    return lambda s: [set(alters) for alters in pinyin(s, style=Style.NORMAL, heteronym=True, errors="default")]


def _fuzzy_pinyin(py: str) -> str:
    """常见普通话 ASR 近音归一：平翘舌、前鼻/后鼻、n/l 声母。"""
    s = py.lower()
    for a, b in (("zh", "z"), ("ch", "c"), ("sh", "s")):
        if s.startswith(a):
            s = b + s[len(a):]
            break
    if s.startswith("n") and len(s) > 1:
        s = "l" + s[1:]
    for a, b in (("ang", "an"), ("eng", "en"), ("ing", "in")):
        if s.endswith(a):
            s = s[:-len(a)] + b
            break
    return s


def _split_initial_final(py: str) -> tuple[str, str]:
    s = _fuzzy_pinyin(py)
    for ini in _INITIALS:
        if s.startswith(ini):
            return ini, s[len(ini):]
    return "", s


def _loose_pinyin_near(a_set: set[str], b_set: set[str]) -> bool:
    """宽松单字音近：归一后声母相同或韵母相同（仅用于 ≥3 字词库词内部单字修正）。"""
    for a in a_set:
        ia, fa = _split_initial_final(a)
        for b in b_set:
            ib, fb = _split_initial_final(b)
            if (ia and ia == ib) or (fa and fa == fb):
                return True
    return False


def _has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text))


def _matched_glossary_terms(new_seg: str, edited_norm: str, j1: int, j2: int, glossary: set[str]) -> list[str]:
    if not glossary:
        return []
    hits: list[str] = []
    if new_seg in glossary:
        hits.append(new_seg)
    # 检查修改片段是否落在一个命中的词库词内部（如「亚克士→亚瑟士」的 diff 只有单字「克→瑟」）
    win_lo = max(0, j1 - 6)
    win_hi = min(len(edited_norm), j2 + 6)
    window = edited_norm[win_lo:win_hi]
    rel_lo, rel_hi = j1 - win_lo, j2 - win_lo
    for term in glossary:
        if len(term) < 2 or term in hits:
            continue
        start = 0
        while True:
            pos = window.find(term, start)
            if pos == -1:
                break
            if pos <= rel_lo and pos + len(term) >= rel_hi:
                hits.append(term)
                break
            start = pos + 1
    return hits


def _allow_cjk_glossary_fix(
    old_seg: str,
    new_seg: str,
    py_old: list[set[str]],
    py_new: list[set[str]],
    edited_norm: str,
    j1: int,
    j2: int,
    glossary: set[str],
) -> bool:
    """方案 A 词库兜底：防止借普通词（核心/轻松跑/碳板鞋）润色逃逸，同时放行生僻专名纠错。"""
    if abs(len(old_seg) - len(new_seg)) > 1:
        return False
    terms = _matched_glossary_terms(new_seg, edited_norm, j1, j2, glossary)
    if not terms:
        return False
    # 1. 命中含英文/数字的专名（如混合改写里的 COROS/VO2max），仍需避免中文词库词被直接意译
    if any(re.search(r"[A-Za-z0-9]", t) for t in terms) and old_seg not in glossary:
        return True
    # 2. ≥3 字多字词库词内部仅改动 1 个字（其余 ≥2 字原样对上），且该字宽松音近（如「亚克士→亚瑟士」「法特拉克→法特莱克」）
    #    拦截「慢长跑→轻松跑」「赛前休息→赛前减量」「最小心率→最大心率」「减跑量→堆跑量」
    if (
        len(old_seg) == 1
        and len(new_seg) == 1
        and len(py_old) == 1
        and len(py_new) == 1
        and any(len(t) >= 3 for t in terms)
        and _loose_pinyin_near(py_old[0], py_new[0])
    ):
        return True
    # 3. 整体替换的纯中文专名：至少有 ≥2 个字且过半位置近音命中（如「卡进树→髂胫束」2/3 命中，拦截「重点→核心」「腿紧→抽筋」）
    n_pair = min(len(py_old), len(py_new))
    fuzzy_hits = sum(
        1 for a, b in zip(py_old, py_new)
        if {_fuzzy_pinyin(x) for x in a} & {_fuzzy_pinyin(y) for y in b}
    )
    return fuzzy_hits >= max(2, (n_pair + 1) // 2)


def _allow_non_cjk_glossary_fix(
    old_seg: str,
    new_seg: str,
    edited_norm: str,
    j1: int,
    j2: int,
    glossary: set[str],
) -> bool:
    """非全中文替换的词库兜底：放行音译→英文专名（阔罗斯→COROS）和英文拼写修复，拦截意译缩写（个人最好成绩→PB、佳明→Garmin）。"""
    terms = _matched_glossary_terms(new_seg, edited_norm, j1, j2, glossary)
    ascii_terms = [t for t in terms if re.search(r"[A-Za-z0-9]", t)]
    if not ascii_terms:
        return False
    if _has_cjk(old_seg):
        if old_seg in glossary:
            return False
        term_len = max(len(t) for t in ascii_terms)
        if term_len <= 3:
            return len(old_seg) <= term_len + 1
        return len(old_seg) <= min(term_len, 5)
    return abs(len(old_seg) - len(new_seg)) <= 3 and len(old_seg) <= max(len(new_seg) * 2, 4)


@dataclass
class EditItem:
    tag: str
    old: str
    new: str
    cue_i: int          # 1-based
    start: float
    cue_text: str
    reason: str
    severity: str       # "block" | "warn" | "allow"


def check_pinyin_lock(
    draft_cues: list[sc.Cue],
    edited_cues: list[sc.Cue],
    glossary: set[str] | None = None,
) -> list[EditItem]:
    """对比初稿与改稿的去空格文本，用拼音锁分类每一处改动。"""
    glossary = glossary or set()
    draft_norm = "".join(_lock_norm(c.text) for c in draft_cues)
    edited_chars: list[str] = []
    owner: list[int] = []
    for idx, c in enumerate(edited_cues):
        for ch in _lock_norm(c.text):
            edited_chars.append(ch)
            owner.append(idx)
    edited_norm = "".join(edited_chars)

    to_pinyin_sets = _get_pinyin_sets()
    sm = SequenceMatcher(a=draft_norm, b=edited_norm, autojunk=False)
    items: list[EditItem] = []

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        old_seg = draft_norm[i1:i2]
        new_seg = edited_norm[j1:j2]
        if owner:
            cue_idx = owner[min(j1, len(owner) - 1)]
            cue = edited_cues[cue_idx]
            cue_i, start, cue_text = cue_idx + 1, cue.start, cue.text
        else:
            cue_i, start, cue_text = 0, 0.0, ""

        if tag == "delete":
            if old_seg and set(old_seg) <= sc.FILLERS:
                reason, sev = "删语气词（需确认）", "warn"
            else:
                reason, sev = "疑似删字", "block"
        elif tag == "insert":
            reason, sev = "疑似增字", "block"
        else:  # replace
            if is_number_equiv(old_seg, new_seg):
                reason, sev = "数字格式", "allow"
            elif _has_cjk(old_seg) and _has_cjk(new_seg):
                py_old = to_pinyin_sets(old_seg)
                py_new = to_pinyin_sets(new_seg)
                if len(py_old) == len(py_new) and all(a & b for a, b in zip(py_old, py_new)):
                    reason, sev = "同音纠错", "allow"
                elif len(py_old) == len(py_new) and all(
                    {_fuzzy_pinyin(x) for x in a} & {_fuzzy_pinyin(y) for y in b}
                    for a, b in zip(py_old, py_new)
                ):
                    reason, sev = "近音纠错", "allow"
                elif _allow_cjk_glossary_fix(old_seg, new_seg, py_old, py_new, edited_norm, j1, j2, glossary):
                    reason, sev = "专名/词库纠错", "allow"
                else:
                    reason, sev = "疑似润色/非同音改写", "block"
            elif _allow_non_cjk_glossary_fix(old_seg, new_seg, edited_norm, j1, j2, glossary):
                reason, sev = "专名/词库纠错", "allow"
            else:
                reason, sev = "疑似润色/非同音改写", "block"

        items.append(EditItem(tag, old_seg, new_seg, cue_i, start, cue_text, reason, sev))
    return items


def find_low_prob_cues(
    edited_cues: list[sc.Cue],
    words: list[sc.Word],
    low_prob: float = DEFAULT_LOW_PROB,
    *,
    _asr: list[sc.AsrChar] | None = None,
    _spans: list[sc.Span] | None = None,
) -> list[dict]:
    """把 words.json 里的低置信度词映射回改后的每一条字幕。"""
    if not words or not edited_cues:
        return []
    asr = _asr if _asr is not None else sc.words_to_chars(words)
    spans = _spans if _spans is not None else sc.align_chars([c.text for c in edited_cues], asr)
    rows: list[dict] = []
    for i, (c, sp) in enumerate(zip(edited_cues, spans), 1):
        if not sp.asr_idx:
            continue
        # 锚定区间紧凑时补扫首尾锚点间的孤立单字，避免单字低置信词夹在改字中间被跳过
        lo_k, hi_k = sp.asr_idx[0], sp.asr_idx[-1]
        if hi_k - lo_k <= len(sc.norm(c.text)) + 4:
            scan_idx = range(lo_k, hi_k + 1)
        else:
            scan_idx = sp.asr_idx
        low_runs: list[str] = []
        run_chars: list[str] = []
        run_min = 1.0
        first_low_s: float | None = None
        prev_k = -2
        for k in scan_idx:
            ch = asr[k]
            if ch.p < low_prob:
                if first_low_s is None:
                    first_low_s = ch.s
                if k == prev_k + 1:
                    run_chars.append(ch.ch)
                    run_min = min(run_min, ch.p)
                else:
                    if run_chars:
                        low_runs.append(f"{''.join(run_chars)}({run_min:.2f})")
                    run_chars = [ch.ch]
                    run_min = ch.p
                prev_k = k
            else:
                if run_chars:
                    low_runs.append(f"{''.join(run_chars)}({run_min:.2f})")
                    run_chars = []
                    run_min = 1.0
                prev_k = -2
        if run_chars:
            low_runs.append(f"{''.join(run_chars)}({run_min:.2f})")
        if low_runs:
            rows.append({
                "i": i,
                "start": round(first_low_s, 2) if first_low_s is not None else c.start,
                "text": c.text,
                "detail": "、".join(low_runs),
            })
    return rows


def check_split_hygiene(
    edited_cues: list[sc.Cue],
    max_chars: int = DEFAULT_MAX_CHARS,
    *,
    words: list[sc.Word] | None = None,
    _spans: list[sc.Span] | None = None,
) -> list[dict]:
    """检查单行长度上限、残留标点与切条易错点。有 words.json 时用真实词间停顿判断词组拆开。"""
    spans = _spans
    if spans is None and words:
        spans = sc.align_chars([c.text for c in edited_cues], sc.words_to_chars(words))
    rows: list[dict] = []
    for i, c in enumerate(edited_cues):
        n = len(sc.norm(c.text))
        if "\\N" in c.text or "\n" in c.text:
            rows.append({"kind": "多行", "i": i + 1, "start": c.start, "text": c.text, "detail": "横屏 HUD 严禁两行"})
        if BRACKETS.search(c.text):
            rows.append({"kind": "括号注释", "i": i + 1, "start": c.start, "text": c.text, "detail": "Agent 不得自加，用户手加则保留"})
        if sc.CN_PUNCT.search(c.text):
            rows.append({"kind": "残留标点", "i": i + 1, "start": c.start, "text": c.text, "detail": "subtitles.txt 不留中文标点"})
        if n > max_chars:
            rows.append({"kind": "偏长行", "i": i + 1, "start": c.start, "text": c.text, "detail": f"{n} 字（建议 ≤{max_chars}）"})
        if i + 1 < len(edited_cues):
            nx = edited_cues[i + 1]
            if sc.ends_with_number(c.text) and sc.starts_with_unit_tail(nx.text):
                rows.append({"kind": "数字单位拆开", "i": i + 1, "start": c.start, "text": c.text, "detail": f"→ {nx.text}"})
            else:
                t = sc.norm(c.text)
                if spans is not None and spans[i].se is not None and spans[i + 1].ss is not None:
                    gap = spans[i + 1].ss - spans[i].se
                else:
                    gap = nx.start - c.end
                if gap < 0.35 and (t.endswith(HANG_END) or sc.norm(nx.text).startswith(HANG_HEAD)):
                    rows.append({"kind": "词组拆开", "i": i + 1, "start": c.start, "text": c.text, "detail": f"→ {nx.text}"})
    return rows


def _infer_words_path(draft_path: Path) -> Path | None:
    stem = draft_path.stem
    if stem.startswith("draft-"):
        cand = draft_path.with_name(f"{stem[len('draft-'):]}.words.json")
        if cand.is_file():
            return cand
    return None


def load_words_json(path: Path) -> list[sc.Word]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [sc.Word(**w) for w in data["words"]]


def _esc(s: str) -> str:
    return s.replace("|", "\\|")


def render_report(
    txt_name: str,
    n_cues: int,
    edits: list[EditItem],
    low_prob_rows: list[dict],
    hygiene_rows: list[dict],
    max_rows: int = 80,
) -> str:
    blocked = [e for e in edits if e.severity == "block"]
    warned = [e for e in edits if e.severity == "warn"]
    allowed = [e for e in edits if e.severity == "allow"]

    lines: list[str] = [
        f"# 字幕审校聚焦报告：{txt_name}",
        (
            f"共 {n_cues} 条｜护栏拦截 **{len(blocked)}** 处｜语气词提醒 {len(warned)} 处｜"
            f"已放行纠错 {len(allowed)} 处｜低置信行 {len(low_prob_rows)} 条｜切条/长度提醒 {len(hygiene_rows)} 条"
        ),
    ]

    if blocked:
        lines.append(f"\n## 1. 护栏拦截：疑似润色或增删字（{len(blocked)}，需回滚或人工确认）")
        lines.append("| # | 时间 | 原文 → 改后 | 原因 | 当前字幕 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for e in blocked[:max_rows]:
            lines.append(f"| {e.cue_i} | {sc.fmt_clock(e.start)} | `{_esc(e.old or '∅')}` → `{_esc(e.new or '∅')}` | {e.reason} | {_esc(e.cue_text)} |")
        if len(blocked) > max_rows:
            lines.append(f"| … | | 另有 {len(blocked) - max_rows} 处 | | |")

    if warned:
        lines.append(f"\n## 2. 语气词删减提醒（{len(warned)}）")
        lines.append("| # | 时间 | 删去 | 当前字幕 |")
        lines.append("| --- | --- | --- | --- |")
        for e in warned[:max_rows]:
            lines.append(f"| {e.cue_i} | {sc.fmt_clock(e.start)} | `{_esc(e.old)}` | {_esc(e.cue_text)} |")
        if len(warned) > max_rows:
            lines.append(f"| … | | 另有 {len(warned) - max_rows} 处 | |")

    if allowed:
        lines.append(f"\n## 3. 已放行的自动纠错（{len(allowed)}，快速扫一眼即可）")
        lines.append("| # | 时间 | 原文 → 改后 | 类型 | 当前字幕 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for e in allowed[:max_rows]:
            lines.append(f"| {e.cue_i} | {sc.fmt_clock(e.start)} | `{_esc(e.old)}` → `{_esc(e.new)}` | {e.reason} | {_esc(e.cue_text)} |")
        if len(allowed) > max_rows:
            lines.append(f"| … | | 另有 {len(allowed) - max_rows} 处 | | |")

    if low_prob_rows:
        lines.append(f"\n## 4. Whisper 低置信词所在行（{len(low_prob_rows)}，重点防听错）")
        lines.append("| # | 时间 | 低置信词 | 字幕 |")
        lines.append("| --- | --- | --- | --- |")
        for r in low_prob_rows[:max_rows]:
            lines.append(f"| {r['i']} | {sc.fmt_clock(r['start'])} | {_esc(r['detail'])} | {_esc(r['text'])} |")
        if len(low_prob_rows) > max_rows:
            lines.append(f"| … | | 另有 {len(low_prob_rows) - max_rows} 条 | |")

    if hygiene_rows:
        lines.append(f"\n## 5. 偏长行与切条提醒（{len(hygiene_rows)}）")
        lines.append("| 类型 | # | 时间 | 字幕 | 说明 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for r in hygiene_rows[:max_rows]:
            lines.append(f"| {r['kind']} | {r['i']} | {sc.fmt_clock(r['start'])} | {_esc(r['text'])} | {_esc(r['detail'])} |")
        if len(hygiene_rows) > max_rows:
            lines.append(f"| … | | | 另有 {len(hygiene_rows) - max_rows} 条 | |")

    if blocked:
        lines.append("\n结论：护栏未通过（存在非同音改写或增删字）。请先回滚润色/补回漏字，再重跑校验。")
    else:
        lines.append("\n结论：护栏通过（零疑似润色/增删字）。可交人工按上述高亮项快速复核。")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--draft", help="原始初稿 draft-*.srt（由 draft_subs.py 生成，未经人/Agent 修改）")
    ap.add_argument("--txt", help="断行纠错后的 episodes/YYYY-MM-DD-slug/subtitles.txt")
    ap.add_argument("--words", help="词级缓存 *.words.json（不传时尝试从 --draft 同目录自动推断）")
    ap.add_argument("--glossary", default=str(DEFAULT_GLOSSARY), help="跑步词库文件路径")
    ap.add_argument("--prompt", help="额外专名（不传自动读 --txt 同目录 episode.md 的「专名：」）")
    ap.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS, help="单行偏长提醒阈值（默认 16 字）")
    ap.add_argument("--low-prob", type=float, default=DEFAULT_LOW_PROB, help="低置信度词阈值（默认 0.60）")
    ap.add_argument("--report", help="可选：把审校聚焦报告另存为 Markdown 文件")
    ap.add_argument("--export-pause", help="可选：从 --words 导出带停顿/置信度标记的 *.pause.txt 后退出（不要求 --draft/--txt）")
    args = ap.parse_args()

    if args.export_pause:
        if not args.words:
            raise SystemExit("--export-pause 需要同时传 --words <wav>.words.json")
        words_p = Path(args.words).expanduser()
        if not words_p.is_file():
            raise SystemExit(f"找不到 --words 文件：{words_p}")
        words = load_words_json(words_p)
        out_pause = Path(args.export_pause).expanduser()
        ds.write_pause_stream(out_pause, ds.to_tokens(words))
        print(f"写入停顿流 {out_pause}")
        if not (args.draft and args.txt):
            return 0

    if not args.draft or not args.txt:
        raise SystemExit("校验模式需要 --draft <draft-*.srt> 和 --txt <subtitles.txt>")

    draft_path = Path(args.draft).expanduser()
    txt_path = Path(args.txt).expanduser()
    draft_cues = sc.load_any(draft_path)
    edited_cues = sc.load_any(txt_path)

    glossary_path = Path(args.glossary).expanduser() if args.glossary else None
    glossary = load_glossary(glossary_path, near_txt=txt_path, extra_prompt=args.prompt)
    edits = check_pinyin_lock(draft_cues, edited_cues, glossary=glossary)

    if args.words:
        words_path = Path(args.words).expanduser()
        if not words_path.is_file():
            raise SystemExit(f"找不到 --words 文件：{words_path}")
    else:
        words_path = _infer_words_path(draft_path)

    words = load_words_json(words_path) if words_path and words_path.is_file() else []
    asr = sc.words_to_chars(words) if words else None
    spans = sc.align_chars([c.text for c in edited_cues], asr) if asr else None
    low_prob_rows = find_low_prob_cues(edited_cues, words, low_prob=args.low_prob, _asr=asr, _spans=spans) if words else []
    hygiene_rows = check_split_hygiene(edited_cues, max_chars=args.max_chars, _spans=spans)

    report_md = render_report(txt_path.name, len(edited_cues), edits, low_prob_rows, hygiene_rows)
    print(report_md, end="")
    if args.report:
        rep = Path(args.report).expanduser()
        rep.parent.mkdir(parents=True, exist_ok=True)
        rep.write_text(report_md, encoding="utf-8")

    return 1 if any(e.severity == "block" for e in edits) else 0


if __name__ == "__main__":
    raise SystemExit(main())
