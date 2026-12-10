#!/usr/bin/env python3
"""字幕对时 / 质检共用：读写 subtitles.txt / SRT、词级时间、Silero VAD、按字对齐。

只读音频和字幕文字，不改字。默认识别引擎是 faster-whisper large-v3-turbo，
只从 ModelScope 拉这一份，不连 huggingface.co。换引擎时词级缓存按引擎和模型文件失效。
talk.md 只能贡献词表，不能改字幕正文，也不能用来估时间。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

ENGINE_ID = "faster-whisper"
MODELSCOPE_REPO = "pengzhendong/faster-whisper-large-v3-turbo"
MODELSCOPE_URL = "https://www.modelscope.cn/models/{repo}/resolve/master/{name}"
MODEL_FILES = [
    "config.json",
    "preprocessor_config.json",
    "tokenizer.json",
    "vocabulary.json",
    "model.bin",
]
DEFAULT_MODEL_DIR = Path.home() / "Movies/running-content/.models/faster-whisper-large-v3-turbo"
SR = 16000

CUE_RE = re.compile(r"^(\d+:\d{2}:\d{2}\.\d{2})[–-](\d+:\d{2}:\d{2}\.\d{2})\s+(.*)$")
SRT_TIME = re.compile(r"(\d+):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d+):(\d{2}):(\d{2})[,.](\d{3})")
PUNCT = re.compile(r"[\s,，。.!！？?、；;：:·…—_\-（）()【】\[\]{}《》<>“”\"'‘’/\\~～]+")
# 语气词：识别稿里有、定稿里常删，不当成「漏字幕」
FILLERS = set("呃嗯额啊哦噢唉诶欸哎嘛呀")


# ---------- 读写 ----------

@dataclass
class Cue:
    start: float
    end: float
    text: str


def parse_txt_time(t: str) -> float:
    h, m, rest = t.split(":")
    s, cs = rest.split(".")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(cs) / 100.0


def fmt_txt_time(t: float) -> str:
    cs = int(round(max(t, 0.0) * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def fmt_srt_time(t: float) -> str:
    ms = int(round(max(t, 0.0) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(path: Path, cues: list[Cue]) -> None:
    path.write_text(
        "\n".join(f"{i}\n{fmt_srt_time(c.start)} --> {fmt_srt_time(c.end)}\n{c.text}\n" for i, c in enumerate(cues, 1)),
        encoding="utf-8",
    )


def fmt_clock(t: float) -> str:
    m, s = divmod(max(t, 0.0), 60)
    return f"{int(m):02d}:{s:05.2f}"


def load_txt(path: Path) -> tuple[list[str], list[Cue]]:
    header: list[str] = []
    cues: list[Cue] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            if not cues:
                header.append(line)
            continue
        m = CUE_RE.match(line)
        if not m:
            raise SystemExit(f"unparsed line in {path}: {raw!r}")
        cues.append(Cue(parse_txt_time(m.group(1)), parse_txt_time(m.group(2)), m.group(3).strip()))
    return header, cues


def write_txt(path: Path, header: list[str], cues: list[Cue]) -> None:
    lines = list(header)
    if lines:
        lines.append("")
    for c in cues:
        lines.append(f"{fmt_txt_time(c.start)}–{fmt_txt_time(c.end)}  {c.text}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_srt(path: Path) -> list[Cue]:
    cues: list[Cue] = []
    for blk in re.split(r"\n\s*\n", path.read_text(encoding="utf-8-sig").strip()):
        lines = [x for x in blk.strip().splitlines() if x.strip()]
        for i, ln in enumerate(lines):
            m = SRT_TIME.search(ln)
            if m:
                g = [int(x) for x in m.groups()]
                a = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
                b = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
                cues.append(Cue(a, b, "\\N".join(lines[i + 1:])))
                break
    return cues


def load_any(path: Path) -> list[Cue]:
    if path.suffix.lower() == ".srt":
        return load_srt(path)
    return load_txt(path)[1]


# ---------- 文字归一 ----------

_cc = None


def to_simplified(text: str) -> str:
    global _cc
    if _cc is None:
        try:
            import opencc  # opencc-python-reimplemented

            _cc = opencc.OpenCC("t2s")
        except Exception:  # noqa: BLE001
            _cc = False
    return _cc.convert(text) if _cc else text


def norm(text: str) -> str:
    return PUNCT.sub("", to_simplified(text)).lower()


# ---------- 专名表 / 音频 ----------

TERMS_LINE = re.compile(r"^\s*[-*]?\s*专名[：:]\s*(.+?)\s*$", re.M)


def episode_terms(near: Path) -> str | None:
    """从 near（subtitles.txt 或 episode 目录）同目录的 episode.md 读「专名：」一行。

    三个脚本不传 --prompt 时都用它，保证同一份提示 → 同一个词级缓存 key，不会因为手抄差一个顿号而整条重转。
    """
    d = near if near.is_dir() else near.parent
    ep = d / "episode.md"
    if not ep.is_file():
        return None
    m = TERMS_LINE.search(ep.read_text(encoding="utf-8"))
    if not m or m.group(1).startswith(("（", "(")):  # 模板占位「专名：（…）」没填
        return None
    terms = [t.strip() for t in re.split(r"[、,，;；]", m.group(1)) if t.strip()]
    return "、".join(terms) or None


_LATIN_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9.+]*")
_MIXED_TOKEN = re.compile(r"\d+[A-Za-z][A-Za-z0-9]*")
_RACE_TIME = re.compile(r"\d{1,2}:\d{2}:\d{2}")
_PACE = re.compile(r"\d{1,2}[:'’′]\d{2}")
_PACE_CN = re.compile(r"\d{1,2}分\d{2}")
_RATIO = re.compile(r"\d+\s*/\s*\d+")
_NUM_UNIT = re.compile(r"\d+(?:\.\d+)?\s*(?:公里|千米|km|bpm|％|%)", re.I)
_QUOTE = re.compile(r"[「『“\"]([^」』”\"\n]{1,12})[」』”\"]")
_LEXICON_STOP = {
    "the", "and", "for", "with", "this", "that", "you", "your", "from",
    "are", "was", "not", "but", "have", "has", "http", "https", "www", "com",
}
# 拍摄分段名，不是念出来的词。run-a / run-1 会被拉丁扫描拆成 run。
_SEGMENT_LABEL = re.compile(
    r"^(?:open|close|run|broll|lead|hud)(?:[-_][a-z0-9]+)?$",
    re.IGNORECASE,
)
# 「不要把 A 说成 B」「不要说成 X」整行都是拍摄提示，引号里的词不能进提示。
_NEG_INSTRUCTION = re.compile(
    r"不要(?:把|说|讲)|别说|别讲|don't\s+say|do\s+not\s+say",
    re.IGNORECASE,
)


def talk_lexicon(text: str) -> list[str]:
    """从口播稿里抽识别词，不抽句子。

    只留英文名、型号、配速、完赛时间、公里/心率/百分比、引号里的短名。
    整句中文不进来，避免 whisper 把没说出口的稿子写进字幕。
    拍摄分段名（open / run / close）和「不要说」那一行也不进来。
    """
    found: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        term = re.sub(r"\s+", "", raw.strip()).strip(".,;:，。")
        if not term or term.casefold() in _LEXICON_STOP or _SEGMENT_LABEL.fullmatch(term):
            return
        key = term.casefold()
        if key in seen:
            return
        seen.add(key)
        found.append(term)

    text = "\n".join(line for line in text.splitlines() if not _NEG_INSTRUCTION.search(line))
    for match in _QUOTE.finditer(text):
        inner = match.group(1).strip()
        if re.search(r"[。！？!?，,、；;：:]", inner):
            continue
        if 1 <= len(inner) <= 8:
            add(inner)
    stripped = _QUOTE.sub(" ", text)
    stripped = re.sub(r"https?://\S+", " ", stripped)
    for match in _RACE_TIME.finditer(stripped):
        add(match.group(0))
    stripped = _RACE_TIME.sub(" ", stripped)
    for pattern in (_PACE, _PACE_CN, _RATIO, _NUM_UNIT, _MIXED_TOKEN):
        for match in pattern.finditer(stripped):
            add(match.group(0))
    for match in _LATIN_TOKEN.finditer(stripped):
        token = match.group(0)
        letters = re.sub(r"[^A-Za-z]", "", token)
        if token.casefold() in _LEXICON_STOP or len(letters) < 2:
            continue
        if len(token) < 3 and not token.isupper():
            continue
        add(token)
    return found


def merge_terms(*parts: str | None) -> str | None:
    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        for term in re.split(r"[、,，;；]", part):
            term = term.strip()
            if not term:
                continue
            key = term.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(term)
    return "、".join(out) or None


def talk_terms(near: Path) -> str | None:
    """同目录 talk.md 的词表。没有稿、或抽不出词，就返回 None。"""
    folder = near if near.is_dir() else near.parent
    talk = folder / "talk.md"
    if not talk.is_file():
        return None
    terms = talk_lexicon(talk.read_text(encoding="utf-8"))
    return "、".join(terms) or None


def resolve_prompt(arg: str | None, near: Path) -> str | None:
    """三个字幕脚本共用。显式 --prompt 原样用，不再并 talk.md，避免缓存键对不上。

    不传时：episode.md 专名在前，talk.md 词表在后。只作识别提示和英文拼写统一。
    """
    if arg is not None:
        return arg or None  # --prompt "" 显式不用提示
    episode = episode_terms(near)
    talk = talk_terms(near)
    merged = merge_terms(episode, talk)
    if merged:
        src = []
        if episode:
            src.append("episode.md 专名")
        if talk:
            src.append("talk.md 词表")
        print(f"[asr] 识别提示取自 {' + '.join(src)}（只作提示，不改字幕正文）：{merged}", file=sys.stderr)
    return merged


PROMPT_MAX_CHARS = 120  # whisper 提示预算约 224 token，超了从前面截掉；按顿号整词截，前面的词留住


def cap_prompt(prompt: str | None, limit: int = PROMPT_MAX_CHARS, *, quiet: bool = False) -> str | None:
    """长专名表只喂前面一段给识别；拼写统一 fix_terms 仍用全表。"""
    if not prompt or len(prompt) <= limit:
        return prompt
    out = ""
    for t in prompt.split("、"):
        nxt = f"{out}、{t}" if out else t
        if len(nxt) > limit:
            break
        out = nxt
    if not quiet:
        print(f"[asr] 专名表 {len(prompt)} 字，识别提示只取前 {len(out)} 字（拼写统一仍用全表）", file=sys.stderr)
    return out or prompt[:limit]


def _term_pattern(term: str) -> re.Pattern | None:
    """只给含英文字母的专名建模式：大小写不敏感、字符间允许空格/连字符，前后不能贴着英文字母数字。"""
    if not re.search(r"[A-Za-z]", term):
        return None
    chars = [c for c in term if not c.isspace() and c not in "-_·"]
    if len(chars) < 2:
        return None
    body = r"[\s\-_·]?".join(re.escape(c) for c in chars)
    return re.compile(rf"(?<![A-Za-z0-9]){body}(?![A-Za-z0-9])", re.I)


def fix_terms(text: str, prompt: str | None) -> tuple[str, list[tuple[str, str]]]:
    """按专名表统一英文专名的大小写和空格（coros→COROS、personal agent→Personal Agent）。

    只动拼写形态，不改用词；中文专名不做模糊替换（同音字仍按 SKILL 人工扫）。返回 (新文本, [(原, 改)])。
    """
    if not prompt:
        return text, []
    fixes: list[tuple[str, str]] = []
    terms = sorted({t.strip() for t in re.split(r"[、,，;；]", prompt) if t.strip()}, key=len, reverse=True)
    for term in terms:
        pat = _term_pattern(term)
        if not pat:
            continue

        def sub(m, term=term):
            if m.group(0) != term:
                fixes.append((m.group(0), term))
            return term
        text = pat.sub(sub, text)
    return text, fixes


def ensure_wav(src: Path) -> Path:
    """传成片 mp4 或审片 .edl 时自动抽 16k 单声道 wav 到 <media>/asr/<stem>.wav（已有且更新就复用）。"""
    if src.suffix.lower() == ".wav":
        return src
    import subprocess
    if src.suffix.lower() == ".edl":
        media_dir = src.parent.parent if src.parent.name == "preview" else src.parent
        stem = src.stem[:-len("-review-preview")] + "-run-final" if src.stem.endswith("-review-preview") else src.stem
        wav = media_dir / "asr" / (stem + ".wav")
        rows: list[tuple[Path, float, float]] = []
        for raw_line in src.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(",")
            if len(parts) < 3:
                continue
            clip_path = (src.parent / parts[0]).resolve()
            if not clip_path.is_file():
                raise FileNotFoundError(f"EDL 引用的原片不存在: {clip_path}")
            rows.append((clip_path, float(parts[1]), float(parts[2])))
        if not rows:
            raise ValueError(f"EDL 中没有有效片段: {src}")
        latest_mtime = max(src.stat().st_mtime, *(p.stat().st_mtime for p, _, _ in rows))
        if wav.is_file() and wav.stat().st_mtime >= latest_mtime:
            return wav
        import tempfile
        wav.parent.mkdir(parents=True, exist_ok=True)
        print(f"[asr] 按 EDL 抽音频 {src.name} ({len(rows)} 段) → asr/{wav.name}", file=sys.stderr)
        tmp_wav = wav.with_suffix(".wav.part")
        try:
            with tempfile.TemporaryDirectory(prefix="edl-wav-") as tmp:
                tmp_dir = Path(tmp)
                concat_lines: list[str] = []
                for idx, (clip_path, start_s, length_s) in enumerate(rows):
                    seg = tmp_dir / f"{idx:04d}.wav"
                    samples = max(1, int(round(length_s * SR)))
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-loglevel", "error",
                            "-i", str(clip_path),
                            "-vn",
                            "-af", (
                                f"atrim=start={start_s:.6f}:end={start_s + length_s:.6f},"
                                f"asetpts=PTS-STARTPTS,"
                                f"aresample={SR}:async=1:first_pts=0,"
                                f"aformat=sample_rates={SR}:channel_layouts=mono,"
                                f"apad=whole_len={samples},atrim=end_sample={samples}"
                            ),
                            "-c:a", "pcm_s16le",
                            str(seg),
                        ],
                        check=True,
                    )
                    escaped = str(seg).replace("'", "'\\''")
                    concat_lines.append(f"file '{escaped}'")
                concat_txt = tmp_dir / "concat.txt"
                concat_txt.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-loglevel", "error",
                        "-f", "concat", "-safe", "0", "-i", str(concat_txt),
                        "-c", "copy", "-f", "wav", str(tmp_wav),
                    ],
                    check=True,
                )
            tmp_wav.replace(wav)
        except BaseException:
            tmp_wav.unlink(missing_ok=True)
            raise
        return wav
    wav = src.parent / "asr" / (src.stem + ".wav")
    if wav.is_file() and wav.stat().st_mtime >= src.stat().st_mtime:
        return wav
    wav.parent.mkdir(parents=True, exist_ok=True)
    print(f"[asr] 抽音频 {src.name} → asr/{wav.name}", file=sys.stderr)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", str(SR), str(wav)],
                   check=True)
    return wav


# ---------- 模型 ----------

WEAK_MODEL_RE = re.compile(r"(?:^|[._-])(?:tiny|base|small|medium)(?:[._-]|$)", re.I)


def assert_model_allowed(model_dir: Path) -> None:
    """弱模型直接拒绝。默认仍是 large-v3-turbo。三个脚本走同一道门。"""
    if os.environ.get("P3_ASR_ALLOW_WEAK") == "1":
        return
    if WEAK_MODEL_RE.search(Path(model_dir).name):
        raise SystemExit(
            f"拒绝弱识别模型 {Path(model_dir).name}。默认 faster-whisper large-v3-turbo。"
            "要换引擎，给一份不小于 large 的 CTranslate2 目录，"
            "draft_subs、force_align、check_subs 用同一个 --model-dir。"
        )


def _is_default_turbo(model_dir: Path) -> bool:
    model_dir = Path(model_dir).expanduser()
    if model_dir.name != DEFAULT_MODEL_DIR.name:
        return False
    try:
        return model_dir.resolve() == DEFAULT_MODEL_DIR.expanduser().resolve()
    except OSError:
        return False


def ensure_model(model_dir: Path) -> Path:
    """默认目录缺文件才从 ModelScope 拉 large-v3-turbo。不往别的目录里灌这份模型。"""
    model_dir = Path(model_dir).expanduser()
    assert_model_allowed(model_dir)
    if not _is_default_turbo(model_dir):
        missing = [name for name in ("model.bin", "tokenizer.json") if not (model_dir / name).is_file()]
        if missing or not model_dir.is_dir():
            raise SystemExit(
                f"识别模型目录不完整：{model_dir}（缺 {', '.join(missing) or '目录'}）。"
                "默认仍是 faster-whisper large-v3-turbo。"
                "换引擎时 draft_subs、force_align、check_subs 要用同一个 --model-dir。"
            )
        return model_dir
    model_dir.mkdir(parents=True, exist_ok=True)
    for name in MODEL_FILES:
        dst = model_dir / name
        if dst.is_file() and dst.stat().st_size > 0:
            continue
        url = MODELSCOPE_URL.format(repo=MODELSCOPE_REPO, name=name)
        print(f"[model] 下载 {url}", file=sys.stderr)
        tmp = dst.with_suffix(dst.suffix + ".part")
        with urllib.request.urlopen(url) as r, open(tmp, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
        tmp.rename(dst)
    return model_dir


def model_identity(model_dir: Path) -> str:
    """缓存键的模型半段。换目录名或换 model.bin / config.json 的大小就失效。"""
    model_dir = Path(model_dir).expanduser()
    parts = [ENGINE_ID, model_dir.name]
    for name in ("config.json", "model.bin"):
        path = model_dir / name
        if path.is_file():
            parts.append(f"{name}:{path.stat().st_size}")
    return "|".join(parts)


_model = None
_model_ident: str | None = None


def get_model(model_dir: Path, compute_type: str = "int8"):
    global _model, _model_ident
    model_dir = Path(model_dir).expanduser()
    ident = model_identity(model_dir)
    if _model is None or _model_ident != ident:
        from faster_whisper import WhisperModel

        ensure_model(model_dir)
        _model = WhisperModel(str(model_dir), device="cpu", compute_type=compute_type)
        _model_ident = ident
    return _model


def load_audio(wav: Path):
    """读 16k 单声道 16-bit wav（成片抽出来的那条），返回 float32 numpy。"""
    import wave

    import numpy as np

    with wave.open(str(wav), "rb") as w:
        if w.getframerate() != SR or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise SystemExit(
                f"{wav} 不是 16k 单声道 16-bit wav。先：ffmpeg -y -i run-final.mp4 -vn -ac 1 -ar 16000 {wav}"
            )
        data = w.readframes(w.getnframes())
    return np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0


# ---------- VAD ----------

def vad_segments(audio, min_silence_ms: int = 150) -> list[tuple[float, float]]:
    """faster-whisper 自带的 Silero VAD（onnx 随包，不用下载）。"""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    ts = get_speech_timestamps(
        audio,
        VadOptions(threshold=0.5, min_silence_duration_ms=min_silence_ms, speech_pad_ms=30, min_speech_duration_ms=100),
    )
    return [(t["start"] / SR, t["end"] / SR) for t in ts]


# ---------- 识别（词级时间） ----------

@dataclass
class Word:
    s: float
    e: float
    w: str
    p: float


def transcribe_words(model, audio, *, prompt: str | None = None, offset: float = 0.0, vad_filter: bool = True,
                     beam_size: int = 5) -> list[Word]:
    segs, _info = model.transcribe(
        audio,
        language="zh",
        beam_size=beam_size,
        word_timestamps=True,
        vad_filter=vad_filter,
        vad_parameters={"min_silence_duration_ms": 700, "speech_pad_ms": 300} if vad_filter else None,
        condition_on_previous_text=False,
        initial_prompt=cap_prompt(prompt),
    )
    out: list[Word] = []
    for s in segs:
        for w in s.words or []:
            out.append(Word(w.start + offset, w.end + offset, w.word, w.probability))
    return out


def words_cache_key(wav: Path, model_dir: Path, prompt: str | None) -> str:
    """三个脚本共用。键里是引擎标识和截断后的提示，不是口头上的模型名。"""
    st = wav.stat()
    hinted = cap_prompt(prompt, quiet=True) or ""
    raw = f"{wav.resolve()}|{st.st_size}|{int(st.st_mtime)}|{model_identity(model_dir)}|{hinted}"
    return hashlib.sha1(raw.encode()).hexdigest()


def read_cached_words(cache: Path, key: str) -> list[Word] | None:
    """对不上 key，或不是这份引擎写出的缓存，就当没有。旧缓存没有 engine 字段，同样作废。"""
    if not cache.is_file():
        return None
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if data.get("key") != key or data.get("engine") != ENGINE_ID:
        return None
    return [Word(**w) for w in data["words"]]


def cached_words(wav: Path, model_dir: Path, cache: Path | None, prompt: str | None) -> list[Word]:
    model_dir = Path(model_dir).expanduser()
    assert_model_allowed(model_dir)
    key = words_cache_key(wav, model_dir, prompt)
    if cache:
        hit = read_cached_words(cache, key)
        if hit is not None:
            return hit
    t0 = time.time()
    print(f"[asr] 整条转写（词级时间）：{wav.name}，30 分钟音频在 M 系列 CPU 上约几分钟…", file=sys.stderr)
    words = transcribe_words(get_model(model_dir), load_audio(wav), prompt=prompt)
    print(f"[asr] 完成，用时 {time.time() - t0:.0f}s，{len(words)} 个词", file=sys.stderr)
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(
            json.dumps(
                {
                    "key": key,
                    "engine": ENGINE_ID,
                    "model": model_identity(model_dir),
                    "words": [w.__dict__ for w in words],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    return words


def default_cache(wav: Path) -> Path:
    return wav.with_suffix(".words.json")


def default_report(wav: Path) -> Path:
    return wav.with_suffix(".align.json")


# ---------- 按字对齐 ----------

@dataclass
class AsrChar:
    s: float
    e: float
    ch: str
    p: float


def words_to_chars(words: list[Word]) -> list[AsrChar]:
    out: list[AsrChar] = []
    for w in words:
        t = norm(w.w)
        if not t:
            continue
        n = len(t)
        # 一个词内部按字均分：中文词通常 1～3 字，误差在百毫秒内
        for i, ch in enumerate(t):
            a = w.s + (w.e - w.s) * i / n
            b = w.s + (w.e - w.s) * (i + 1) / n
            out.append(AsrChar(a, b, ch, w.p))
    return out


@dataclass
class Span:
    """一条字幕在音频里的人声范围。"""

    ss: float | None = None
    se: float | None = None
    ratio: float = 0.0
    n: int = 0
    source: str = "none"  # global / guided / interp / none
    m0: float | None = None  # 第一个对上的字的起点（未外推）
    m1: float | None = None  # 最后一个对上的字的终点（未外推）
    asr_idx: list[int] = field(default_factory=list)


def align_chars(cue_texts: list[str], asr: list[AsrChar]) -> list[Span]:
    """定稿文字 → 识别字序列。只用完全相同的字做锚点，不猜。"""
    cue_chars: list[str] = []
    owner: list[int] = []
    for i, t in enumerate(cue_texts):
        for ch in norm(t):
            cue_chars.append(ch)
            owner.append(i)
    a = "".join(cue_chars)
    b = "".join(c.ch for c in asr)
    mp: list[int | None] = [None] * len(a)
    if a and b:
        sm = SequenceMatcher(a=a, b=b, autojunk=False)
        for blk in sm.get_matching_blocks():
            # 单个孤字匹配容易是巧合（的、了），至少两字连着对上才算锚点；英文字母要求更长
            if blk.size < 2:
                continue
            for k in range(blk.size):
                mp[blk.a + k] = blk.b + k
    spans = [Span(n=len(norm(t))) for t in cue_texts]
    pos = 0
    for i, t in enumerate(cue_texts):
        n = len(norm(t))
        idx = list(range(pos, pos + n))
        pos += n
        hits = [(k - idx[0], mp[k]) for k in idx if mp[k] is not None]
        sp = spans[i]
        if not hits or n == 0:
            continue
        sp.ratio = len(hits) / n
        sp.asr_idx = [h[1] for h in hits]
        first_k, first_j = hits[0]
        last_k, last_j = hits[-1]
        per_char = 0.2
        ss = asr[first_j].s - first_k * per_char
        se = asr[last_j].e + (n - 1 - last_k) * per_char
        sp.ss, sp.se = ss, se
        sp.m0, sp.m1 = asr[first_j].s, asr[last_j].e
    # 首尾没对上的字是按每字 0.2s 外推的，不能推进相邻条已经对上的字里
    prev = None
    for sp in spans:
        if sp.ss is None:
            continue
        if prev is not None and prev.se > sp.ss:
            prev.se = max(prev.m1, min(prev.se, sp.m0))
            sp.ss = min(sp.m0, max(sp.ss, prev.se))
        prev = sp
    return spans


def anchored(sp: Span, *, min_ratio: float = 0.5) -> bool:
    if sp.ss is None or sp.se is None or sp.n == 0:
        return False
    if sp.ratio < min_ratio:
        return False
    # 跨度离谱（字被对到很远的地方）也不算
    if sp.se - sp.ss > sp.n * 0.45 + 1.5:
        return False
    return sp.se > sp.ss


def merge_intervals(iv: list[tuple[float, float]], gap: float = 0.0) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for a, b in sorted(iv):
        if out and a <= out[-1][1] + gap:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def island_at(t: float, vad: list[tuple[float, float]], tol: float = 0.05) -> tuple[float, float] | None:
    for a, b in vad:
        if a - tol <= t <= b + tol:
            return a, b
    return None
