#!/usr/bin/env python3
"""成片音频 → AGY 多模态原生听音频直出单行短字幕（默认 gemini-4-hydrogen-medium）。

相比 Whisper 文本转写：直接把静音分段后的 mp3 喂给 AGY 多模态模型（通过 `agy -p` 调 `read_file` 听音频），
一步到位完成忠于原句的听写、自然语义断行（≤15 字单行短条）并标注听不清/口误存疑项。
时间轴仍交阶段二 `force_align.py` + `check_subs.py` 确定性对齐与过门（不依赖 LLM 估时间）。

用法：
  .venv/bin/python tools/subs/multimodal_subs.py \
    --audio ~/Movies/running-content/YYYY-MM-DD-slug/asr/YYYY-MM-DD-run-final.wav \
    --txt episodes/YYYY-MM-DD-slug/subtitles.txt

支持自定义模型与思考级别：
  --model gemini-4-neon-high --effort high
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import log_timeline  # noqa: E402
import refine_subs as rs  # noqa: E402
import subs_core as sc  # noqa: E402
import todo_list  # noqa: E402

DEFAULT_MODEL = "gemini-4-hydrogen-medium"
DEFAULT_CHUNK_SEC = 150.0
MIN_CHUNK_SEC = 40.0
MAX_CHUNK_SEC = 180.0
DEFAULT_BITRATE = "48k"
DEFAULT_JOBS = 3
DEFAULT_TIMEOUT = 180
DEFAULT_MAX_CHARS = 16
CHUNK_SCHEMA_VER = "v2"
EFFORT_CHOICES = ("none", "low", "medium", "high", "xhigh", "max")

_CJK_SPACE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_FENCE_JSON = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)
_TIME_PREFIX = re.compile(r"^\s*\d+:\d{2}:\d{2}\.\d{2}[–-]\d+:\d{2}:\d{2}\.\d{2}\s+")


@dataclass
class AudioChunk:
    index: int
    start: float
    end: float
    path: Path
    hard_cut_end: bool = False

    @property
    def dur(self) -> float:
        return round(self.end - self.start, 2)


@dataclass
class ChunkResult:
    chunk: AudioChunk
    lines: list[str]
    uncertain: list[dict[str, str]]
    elapsed_s: float


def _media_dir_from_audio(audio: Path) -> Path:
    path = audio.expanduser()
    if path.parent.name in ("asr", "preview"):
        return path.parent.parent
    return path.parent


def compute_split_plan(
    dur: float,
    vad: list[tuple[float, float]],
    target_sec: float = DEFAULT_CHUNK_SEC,
    max_sec: float | None = None,
    window_sec: float = 30.0,
) -> list[tuple[float, float, bool]]:
    """在 Silero VAD 静音空隙里选切点，返回 [(start, end, hard_cut_end), ...]。

    保证切点严格递增不会死循环；窗口内找不到 ≥0.40s 静音时硬切并标记 hard_cut_end=True。
    """
    if target_sec < MIN_CHUNK_SEC:
        raise ValueError(f"--chunk-sec 不能小于 {MIN_CHUNK_SEC:g}s（收到 {target_sec:g}s）")
    if dur <= 0:
        return []
    eff_max = max_sec if max_sec is not None else max(target_sec + 30.0, MAX_CHUNK_SEC)
    eff_max = max(eff_max, target_sec)
    eff_win = min(window_sec, target_sec * 0.25)

    gaps: list[tuple[float, float]] = []
    for i in range(len(vad) - 1):
        g_start, g_end = vad[i][1], vad[i + 1][0]
        if g_end - g_start >= 0.40:
            gaps.append(((g_start + g_end) / 2.0, g_end - g_start))

    segments: list[tuple[float, float, bool]] = []
    t = 0.0
    while dur - t > eff_max:
        target = t + target_sec
        min_next = t + max(10.0, target_sec * 0.5)
        cands = [g for g in gaps if max(min_next, target - eff_win) <= g[0] <= min(dur - 5.0, target + eff_win)]
        if cands:
            best = round(max(cands, key=lambda x: x[1])[0], 2)
            hard = False
        else:
            best = round(min(target, dur - 5.0), 2)
            hard = True
        if best <= t:
            break
        segments.append((round(t, 2), best, hard))
        t = best
    segments.append((round(t, 2), round(dur, 2), False))
    return segments


def compute_split_points(
    dur: float,
    vad: list[tuple[float, float]],
    target_sec: float = DEFAULT_CHUNK_SEC,
    max_sec: float | None = None,
    window_sec: float = 30.0,
) -> list[float]:
    """返回切点时刻列表（兼容旧调用）。"""
    plan = compute_split_plan(dur, vad, target_sec=target_sec, max_sec=max_sec, window_sec=window_sec)
    if not plan:
        return [0.0]
    return [plan[0][0]] + [seg[1] for seg in plan]


def plan_audio_chunks(
    wav: Path,
    chunks_dir: Path,
    *,
    chunk_sec: float = DEFAULT_CHUNK_SEC,
) -> list[AudioChunk]:
    """仅计算切分计划，不写磁盘（供 --dry-run 使用）。"""
    audio = sc.load_audio(wav)
    dur = len(audio) / sc.SR
    vad = sc.vad_segments(audio, min_silence_ms=250)
    plan = compute_split_plan(dur, vad, target_sec=chunk_sec)
    return [
        AudioChunk(idx, a, b, chunks_dir / f"chunk_{idx:02d}.mp3", hard_cut_end=hard)
        for idx, (a, b, hard) in enumerate(plan, 1)
    ]


def slice_audio_chunks(
    wav: Path,
    chunks_dir: Path,
    *,
    chunk_sec: float = DEFAULT_CHUNK_SEC,
    bitrate: str = DEFAULT_BITRATE,
) -> list[AudioChunk]:
    """按静音切出 mp3 分段到 asr/chunks/；音频与参数未变时直接复用缓存。"""
    st = wav.stat()
    sig = f"{CHUNK_SCHEMA_VER}|{wav.resolve()}|{st.st_size}|{st.st_mtime_ns}|{chunk_sec:.3f}|{bitrate}"
    manifest_p = chunks_dir / "manifest.json"
    if manifest_p.is_file():
        try:
            cached = json.loads(manifest_p.read_text(encoding="utf-8"))
            if cached.get("sig") == sig:
                items = [
                    AudioChunk(
                        c["index"],
                        c["start"],
                        c["end"],
                        Path(c["path"]),
                        hard_cut_end=bool(c.get("hard_cut_end", False)),
                    )
                    for c in cached.get("chunks", [])
                ]
                if items and all(it.path.is_file() for it in items):
                    return items
        except Exception:  # noqa: BLE001
            pass

    planned = plan_audio_chunks(wav, chunks_dir, chunk_sec=chunk_sec)
    chunks_dir.mkdir(parents=True, exist_ok=True)
    for old in chunks_dir.glob("chunk_*.mp3"):
        old.unlink(missing_ok=True)

    for c in planned:
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-ss", f"{c.start:.2f}", "-to", f"{c.end:.2f}",
                "-i", str(wav),
                "-c:a", "libmp3lame", "-b:a", bitrate,
                str(c.path),
            ],
            check=True,
        )

    manifest_p.write_text(
        json.dumps(
            {
                "sig": sig,
                "chunks": [
                    {
                        "index": c.index,
                        "start": c.start,
                        "end": c.end,
                        "dur": c.dur,
                        "hard_cut_end": c.hard_cut_end,
                        "path": str(c.path),
                    }
                    for c in planned
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return planned


def _load_glossary_words(glossary_path: Path | None) -> list[str]:
    if not glossary_path or not glossary_path.is_file():
        return []
    words: list[str] = []
    for raw in glossary_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            words.append(line)
    return words


def build_chunk_prompt(
    chunk: AudioChunk,
    total_chunks: int,
    *,
    episode_prompt: str | None = None,
    glossary_words: list[str] | None = None,
) -> str:
    """构造单段音频的多模态听写提示词。"""
    parts = [
        f"请立刻调用 read_file 工具认真听取音频文件：{chunk.path}",
        f"（这是整期跑步口播视频的第 {chunk.index}/{total_chunks} 段，时间区间 {sc.fmt_clock(chunk.start)}–{sc.fmt_clock(chunk.end)}，时长约 {chunk.dur:.0f} 秒。）",
        "",
        "请严格遵守以下字幕听写规则：",
        "1. 100% 忠于原句：嘴里说什么就写什么，绝不润色、不改书面语、不删口头禅（「其实」「完全」「大概」「这个」「那个」「然后」「就是」「啊」「呢」「吧」等如实保留），不要漏听任何一句话（包括跑前跑后随口报的数据和寒暄）。不要自加括号注释。",
        "2. 单行短条断句：按说话停顿和自然短语边界切分，每条目标 7～14 字（尽量不超过 15 字，避开左下角 HUD；也不要把完整短句切得太碎成 2～3 字）；不要把数字和单位拆成两行（如 18/公里、80/分钟）；不要把「的/一个/一些/了/就/这个/那个/和/跟/在/很/非常」悬在行尾，不要把「的/了/里/们/着/过」放行首。",
        "3. 格式规范：全部简体中文；不留任何中文标点（，。！？、；：… 全去掉）；中文之间不要加多余空格；常见配速/心率/里程按自然易读写法（如 5分18、15.98公里、143、80到90分钟、80%）；保留英文专名原始大小写与单词间空格。",
        "4. 如遇到听不清、明显口误或同音存疑处，请在 uncertain 数组里如实记下对应字幕和简短说明；不要靠猜编造没听清的话。",
    ]
    if episode_prompt:
        parts.append(f"5. 本期可能出现的专名（仅防拼写听错，不要硬塞没说过的词）：{episode_prompt}")
    if glossary_words:
        parts.append("6. 常用跑步术语参考：" + "、".join(glossary_words))
    parts += [
        "",
        "请只输出一个合法 JSON 对象（不要输出任何解释或额外文字），格式严格如下：",
        '{"lines": ["第一条字幕", "第二条字幕"], "uncertain": [{"text": "存疑字幕原文", "note": "听不清/口误原因"}]}',
        "如果本段完全是静音/无说话内容，输出 {\"lines\": [], \"uncertain\": []}。",
    ]
    return "\n".join(parts)


def clean_subtitle_line(raw: str, episode_prompt: str | None = None) -> str:
    """清理单条字幕：去标点、去中文间多余空格、转简体、按专名表统一英文拼写。"""
    s = raw.strip()
    if not s:
        return ""
    s = _TIME_PREFIX.sub("", s)
    s = sc.to_simplified(s)
    # 去掉中文标点与常见英文句末标点，但保留数字小数点（15.98）、配速冒号（4:30）、百分比（80%）与连字符（18-19）
    s = re.sub(r"[，。！？、；：…“”‘’《》【】]+", "", s)
    s = re.sub(r"(?<!\d)[.,!?;:]+(?!\d)", " ", s)
    s = _CJK_SPACE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    if episode_prompt:
        s, _ = sc.fix_terms(s, episode_prompt)
    return s


def _extract_json_payload(text: str) -> dict | None:
    """稳健提取含 `lines` 列表的 JSON 对象，容忍前后杂讯与其他花括号。"""
    decoder = json.JSONDecoder()
    # 1. 优先扫描 ```json ... ``` 围栏
    for m in _FENCE_JSON.finditer(text):
        try:
            obj = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("lines"), list):
            return obj

    # 2. 扫描正文中每个 '{'，用 raw_decode 逐个尝试，避免首尾额外花括号破坏解析
    pos = 0
    while True:
        idx = text.find("{", pos)
        if idx == -1:
            return None
        try:
            obj, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            pos = idx + 1
            continue
        if isinstance(obj, dict) and isinstance(obj.get("lines"), list):
            return obj
        pos = max(end, idx + 1)


def parse_agy_response(
    raw_stdout: str,
    episode_prompt: str | None = None,
) -> tuple[list[str], list[dict[str, str]], bool]:
    """严格解析 agy -p 返回的 JSON。

    返回 (lines, uncertain, parsed_ok)。解析失败时返回 ([], [], False)，绝不把解释性废话误当字幕。
    """
    text = raw_stdout.strip()
    if not text:
        return [], [], False

    data = _extract_json_payload(text)
    if data is None:
        return [], [], False

    raw_lines = data["lines"]
    if not all(isinstance(x, (str, int, float)) for x in raw_lines):
        return [], [], False

    lines = [clean_subtitle_line(str(x), episode_prompt) for x in raw_lines]
    lines = [x for x in lines if x]
    uncertain: list[dict[str, str]] = []
    raw_unc = data.get("uncertain")
    if isinstance(raw_unc, list):
        for item in raw_unc:
            if isinstance(item, dict):
                t = clean_subtitle_line(str(item.get("text", "")), episode_prompt)
                note = str(item.get("note", "")).strip()
                if t or note:
                    uncertain.append({"text": t, "note": note})
            elif isinstance(item, str) and item.strip():
                uncertain.append({"text": "", "note": item.strip()})
    return lines, uncertain, True


def transcribe_chunk_with_agy(
    chunk: AudioChunk,
    total_chunks: int,
    *,
    model: str,
    effort: str | None,
    episode_prompt: str | None,
    glossary_words: list[str],
    agy_bin: str = "agy",
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = 1,
    backoff_base: float = 2.0,
) -> ChunkResult:
    """调用 agy -p 听单段音频并返回清洗后的字幕行和存疑列表。"""
    prompt = build_chunk_prompt(
        chunk,
        total_chunks,
        episode_prompt=episode_prompt,
        glossary_words=glossary_words,
    )
    cmd = [
        agy_bin,
        "--model", model,
        "--disable-slash-commands",
        "--add-dir", str(chunk.path.parent),
    ]
    if effort:
        cmd += ["--effort", effort]
    cmd += ["-p", prompt]

    last_err = ""
    t0 = time.time()
    for attempt in range(retries + 1):
        if attempt > 0 and backoff_base > 0:
            time.sleep(backoff_base * attempt)
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            last_err = f"chunk {chunk.index} 超时（>{timeout}s）"
            continue
        if proc.returncode != 0:
            last_err = f"chunk {chunk.index} agy 退出码 {proc.returncode}：{proc.stderr.strip()[:300]}"
            continue
        lines, uncertain, parsed_ok = parse_agy_response(proc.stdout, episode_prompt=episode_prompt)
        if parsed_ok:
            return ChunkResult(chunk, lines, uncertain, round(time.time() - t0, 1))
        last_err = f"chunk {chunk.index} 未解析出合法 JSON lines 数组：{proc.stdout.strip()[:240]}"
    raise RuntimeError(last_err or f"chunk {chunk.index} 转写失败")


def build_draft_cues(results: list[ChunkResult]) -> list[sc.Cue]:
    """把各分段字幕按字数比例铺在各自 [chunk.start, chunk.end] 内，严格单调且绝不挤推后续分段。"""
    cues: list[sc.Cue] = []
    for res in sorted(results, key=lambda r: r.chunk.index):
        if not res.lines:
            continue
        a = res.chunk.start
        b = max(res.chunk.end, a + 0.10)
        if cues and a < cues[-1].end:
            a = cues[-1].end
            b = max(b, a + 0.10)
        span = b - a
        weights = [max(len(sc.norm(ln)), 1) for ln in res.lines]
        tot = sum(weights)
        acc = 0
        seg_cues: list[sc.Cue] = []
        for idx, (ln, w) in enumerate(zip(res.lines, weights)):
            s = a + span * (acc / tot)
            acc += w
            e = b if idx == len(res.lines) - 1 else a + span * (acc / tot)
            seg_cues.append(sc.Cue(round(s, 2), round(e, 2), ln))
        # 段内修补四舍五入导致的零长度或倒挂，但尾端严守 <= b
        for i, c in enumerate(seg_cues):
            if i > 0 and c.start < seg_cues[i - 1].end:
                c.start = seg_cues[i - 1].end
            if c.end <= c.start:
                c.end = round(c.start + 0.01, 2)
        cues.extend(seg_cues)
    return cues


def _esc(s: str) -> str:
    return s.replace("|", "\\|")


def render_multimodal_report(
    txt_name: str,
    model: str,
    effort: str | None,
    cues: list[sc.Cue],
    results: list[ChunkResult],
    hygiene_rows: list[dict],
    total_elapsed: float,
) -> str:
    lens = [len(sc.norm(c.text)) for c in cues]
    avg_len = (sum(lens) / len(lens)) if lens else 0.0
    max_len = max(lens) if lens else 0
    ordered = sorted(results, key=lambda r: r.chunk.index)
    unc_rows: list[tuple[str, str, str]] = []
    hard_cuts: list[AudioChunk] = []
    for res in ordered:
        window = f"{sc.fmt_clock(res.chunk.start)}–{sc.fmt_clock(res.chunk.end)}"
        for u in res.uncertain:
            unc_rows.append((window, u.get("text", ""), u.get("note", "")))
        if res.chunk.hard_cut_end:
            hard_cuts.append(res.chunk)

    model_label = f"{model} (effort={effort})" if effort else model
    lines = [
        f"# 多模态字幕听写报告：{txt_name}",
        (
            f"模型：`{model_label}`｜分段 {len(results)} 段（硬切 {len(hard_cuts)} 处）｜"
            f"共 {len(cues)} 条（均值 {avg_len:.1f} 字，最长 {max_len} 字）｜"
            f"模型自报存疑 **{len(unc_rows)}** 处｜切条/长度提醒 {len(hygiene_rows)} 条｜耗时 {total_elapsed:.1f}s"
        ),
    ]
    if unc_rows:
        lines.append(f"\n## 1. 模型自报听不清 / 口误存疑（{len(unc_rows)}，优先核对）")
        lines.append("| 时段 | 字幕原文 | 说明 |")
        lines.append("| --- | --- | --- |")
        for win, text, note in unc_rows:
            lines.append(f"| {win} | {_esc(text)} | {_esc(note)} |")
    if hard_cuts:
        lines.append(f"\n## 2. 硬切接缝提醒（{len(hard_cuts)}，窗口内无 ≥0.4s 静音，请核对接缝处是否缺半个字）")
        lines.append("| 接缝时间 | 分段 |")
        lines.append("| --- | --- |")
        for hc in hard_cuts:
            lines.append(f"| {sc.fmt_clock(hc.end)} | chunk {hc.index} → {hc.index + 1} |")
    if hygiene_rows:
        sec_n = 3 if hard_cuts else 2
        lines.append(f"\n## {sec_n}. 偏长行与切条提醒（{len(hygiene_rows)}）")
        lines.append("| 类型 | # | 时间 | 字幕 | 说明 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for r in hygiene_rows[:60]:
            lines.append(
                f"| {r['kind']} | {r['i']} | {sc.fmt_clock(r['start'])} | "
                f"{_esc(r['text'])} | {_esc(r['detail'])} |"
            )
        if len(hygiene_rows) > 60:
            lines.append(f"| … | | | 另有 {len(hygiene_rows) - 60} 条 | |")
    if not unc_rows and not hard_cuts and not hygiene_rows:
        lines.append("\n本轮无自报存疑、硬切接缝与切条提醒，可快速通览后回复「改好了」进入阶段二 `force_align.py` 对口型。")
    else:
        lines.append("\n建议优先核对上述存疑、硬切接缝与偏长/切条提醒；改好后回复「改好了」，由 `force_align.py` 统一重写精确口型时间。")
    return "\n".join(lines) + "\n"


def _run(args) -> int:
    if args.chunk_sec < MIN_CHUNK_SEC:
        raise SystemExit(f"--chunk-sec 不能小于 {MIN_CHUNK_SEC:g}s（收到 {args.chunk_sec:g}s）")

    txt = Path(args.txt).expanduser()
    if not args.dry_run:
        if txt.exists() and not args.force:
            raise SystemExit(f"{txt} 已存在。人手改过的字不要被初稿冲掉；确实要重来加 --force。")
        if not args.allow_any_model and args.model.lower().startswith("claude"):
            raise SystemExit(
                f"模型 {args.model!r} 不支持原生听音频，请改用 Gemini 多模态模型（默认 {DEFAULT_MODEL}，可用 `agy models` 查看），或加 --allow-any-model 强行尝试。"
            )
        if shutil.which(args.agy_bin) is None and not Path(args.agy_bin).is_file():
            raise SystemExit(f"找不到 AGY CLI（{args.agy_bin}）。请先安装 agy，或回退离线方案 tools/subs/draft_subs.py。")

    t0 = time.time()
    wav = sc.ensure_wav(Path(args.audio).expanduser())
    chunks_dir = wav.parent / "chunks"

    if args.dry_run:
        chunks = plan_audio_chunks(wav, chunks_dir, chunk_sec=args.chunk_sec)
        print(
            f"[multimodal dry-run] model={args.model}"
            + (f" effort={args.effort}" if args.effort else "")
            + f" chunks={len(chunks)} jobs={args.jobs}",
            file=sys.stderr,
        )
        for c in chunks:
            mark = " [HARD-CUT]" if c.hard_cut_end else ""
            print(f"  chunk_{c.index:02d}: {sc.fmt_clock(c.start)}–{sc.fmt_clock(c.end)} ({c.dur:.1f}s){mark} -> {c.path}")
        return 0

    episode_prompt = sc.resolve_prompt(args.prompt, txt)
    glossary_words = _load_glossary_words(Path(args.glossary).expanduser() if args.glossary else None)
    chunks = slice_audio_chunks(wav, chunks_dir, chunk_sec=args.chunk_sec, bitrate=args.bitrate)

    print(
        f"[multimodal] model={args.model}"
        + (f" effort={args.effort}" if args.effort else "")
        + f" chunks={len(chunks)} jobs={args.jobs}",
        file=sys.stderr,
    )

    results: list[ChunkResult] = []
    max_workers = max(1, min(args.jobs, len(chunks)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {
            pool.submit(
                transcribe_chunk_with_agy,
                c,
                len(chunks),
                model=args.model,
                effort=args.effort,
                episode_prompt=episode_prompt,
                glossary_words=glossary_words,
                agy_bin=args.agy_bin,
                timeout=args.timeout,
            ): c
            for c in chunks
        }
        for fut in concurrent.futures.as_completed(futs):
            c = futs[fut]
            res = fut.result()
            results.append(res)
            print(
                f"[multimodal] chunk {c.index}/{len(chunks)} ({sc.fmt_clock(c.start)}–{sc.fmt_clock(c.end)}) "
                f"完成：{len(res.lines)} 条，存疑 {len(res.uncertain)} 处，用时 {res.elapsed_s:.1f}s",
                file=sys.stderr,
            )

    cues = build_draft_cues(results)
    if not cues:
        raise SystemExit("多模态听写未产出任何字幕行，请检查音频或重试。")

    model_desc = f"{args.model} (effort={args.effort})" if args.effort else args.model
    header = [
        f"# 字幕初稿（AGY 多模态听音频，模型：{model_desc}；时间是分段草稿，未对口型）",
        "# 这一轮只改错字和换行。改好后跑 force_align.py 对时间。",
    ]
    txt.parent.mkdir(parents=True, exist_ok=True)
    sc.write_txt(txt, header, cues)

    backup = wav.with_name(f"multimodal-draft-{wav.stem}.txt")
    sc.write_txt(backup, header, cues)

    # 草稿时间戳是按字数比例紧挨排布的，不拿假间隔判「词组拆开」，只报硬结构问题 + 单字条
    hygiene_rows = [
        r for r in rs.check_split_hygiene(cues, max_chars=args.max_chars)
        if r["kind"] != "词组拆开"
    ]
    for i, c in enumerate(cues, 1):
        if len(sc.norm(c.text)) == 1:
            hygiene_rows.append({"kind": "单字条", "i": i, "start": c.start, "text": c.text, "detail": "建议并入相邻条"})
    hygiene_rows.sort(key=lambda r: (r["i"], r["kind"]))
    total_elapsed = time.time() - t0
    report_md = render_multimodal_report(txt.name, args.model, args.effort, cues, results, hygiene_rows, total_elapsed)

    report_path = Path(args.report).expanduser() if args.report else wav.parent / "multimodal-report.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report_md, encoding="utf-8")

    print(report_md, end="")
    print(f"\n写入 {txt}\n原始备份 {backup}\n报告 {report_path}")

    try:
        todo_list.mark(_media_dir_from_audio(Path(args.audio)), "subs", "waiting-review")
    except ValueError as exc:
        print(f"todo not updated: {exc}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--audio", required=True, help="asr/YYYY-MM-DD-run-final.wav（也可给 preview/*.edl 或成片 .mp4，自动抽到 asr/）")
    ap.add_argument("--txt", required=True, help="episodes/YYYY-MM-DD-slug/subtitles.txt")
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"AGY 多模态模型名（默认 {DEFAULT_MODEL}，支持通过提示词自定义）")
    ap.add_argument("--effort", choices=EFFORT_CHOICES, help="可选思考级别（none|low|medium|high|xhigh|max）；不传则用模型默认档位")
    ap.add_argument("--prompt", help="专名表；不传自动读 --txt 同目录 episode.md 的「专名：」；--prompt \"\" 不用提示")
    ap.add_argument("--glossary", default=str(rs.DEFAULT_GLOSSARY), help="跑步词库文件路径")
    ap.add_argument("--chunk-sec", type=float, default=DEFAULT_CHUNK_SEC, help=f"目标分段时长秒数（默认 {DEFAULT_CHUNK_SEC:g}s，最小 {MIN_CHUNK_SEC:g}s）")
    ap.add_argument("--bitrate", default=DEFAULT_BITRATE, help=f"分段 mp3 码率（默认 {DEFAULT_BITRATE}）")
    ap.add_argument("-j", "--jobs", type=int, default=DEFAULT_JOBS, help=f"并发 AGY 分段数（默认 {DEFAULT_JOBS}）")
    ap.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS, help=f"偏长行提醒阈值（默认 {DEFAULT_MAX_CHARS} 字）")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help=f"单段超时秒数（默认 {DEFAULT_TIMEOUT}s）")
    ap.add_argument("--report", help="多模态听写报告路径（默认 <wav 同目录>/multimodal-report.md）")
    ap.add_argument("--agy-bin", default="agy", help="agy 可执行文件路径（默认 agy）")
    ap.add_argument("--allow-any-model", action="store_true", help="跳过 Gemini 模型名检查")
    ap.add_argument("--force", action="store_true", help="txt 已存在也覆盖（默认拒绝，防止冲掉人手改的字）")
    ap.add_argument("--dry-run", action="store_true", help="只计算切分计划并打印（不写 chunks、不调用 agy）")
    args = ap.parse_args(argv)

    media_dir = _media_dir_from_audio(Path(args.audio))
    if args.dry_run:
        return _run(args)
    with log_timeline.span(media_dir, "multimodal-subs") as wall:
        wall.rc = _run(args)
        return wall.rc


if __name__ == "__main__":
    raise SystemExit(main())
