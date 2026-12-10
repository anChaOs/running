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
MAX_CHUNK_SEC = 180.0
DEFAULT_BITRATE = "48k"
DEFAULT_JOBS = 3
DEFAULT_TIMEOUT = 180
DEFAULT_MAX_CHARS = 16
EFFORT_CHOICES = ("none", "low", "medium", "high", "xhigh", "max")

_CJK_SPACE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_FENCE_JSON = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)
_LEAD_NUM = re.compile(r"^\s*(?:\d+[\.\)、]\s*|[-*•]\s*)")
_TIME_PREFIX = re.compile(r"^\s*\d+:\d{2}:\d{2}\.\d{2}[–-]\d+:\d{2}:\d{2}\.\d{2}\s+")


@dataclass
class AudioChunk:
    index: int
    start: float
    end: float
    path: Path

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


def compute_split_points(
    dur: float,
    vad: list[tuple[float, float]],
    target_sec: float = DEFAULT_CHUNK_SEC,
    max_sec: float = MAX_CHUNK_SEC,
    window_sec: float = 30.0,
) -> list[float]:
    """在 Silero VAD 静音空隙里选切点，避免把字从中间劈开。"""
    if dur <= 0:
        return [0.0]
    gaps: list[tuple[float, float]] = []
    for i in range(len(vad) - 1):
        g_start, g_end = vad[i][1], vad[i + 1][0]
        if g_end - g_start >= 0.40:
            gaps.append(((g_start + g_end) / 2.0, g_end - g_start))

    cuts = [0.0]
    t = 0.0
    while dur - t > max_sec:
        target = t + target_sec
        cands = [g for g in gaps if target - window_sec <= g[0] <= target + window_sec]
        if cands:
            best = max(cands, key=lambda x: x[1])[0]
        else:
            best = target
        cuts.append(round(best, 2))
        t = best
    cuts.append(round(dur, 2))
    return cuts


def slice_audio_chunks(
    wav: Path,
    chunks_dir: Path,
    *,
    chunk_sec: float = DEFAULT_CHUNK_SEC,
    bitrate: str = DEFAULT_BITRATE,
) -> list[AudioChunk]:
    """按静音切出 mp3 分段到 asr/chunks/；音频与参数未变时直接复用缓存。"""
    st = wav.stat()
    sig = f"{wav.resolve()}|{st.st_size}|{int(st.st_mtime)}|{chunk_sec:.1f}|{bitrate}"
    manifest_p = chunks_dir / "manifest.json"
    if manifest_p.is_file():
        try:
            cached = json.loads(manifest_p.read_text(encoding="utf-8"))
            if cached.get("sig") == sig:
                items = [
                    AudioChunk(c["index"], c["start"], c["end"], Path(c["path"]))
                    for c in cached.get("chunks", [])
                ]
                if items and all(it.path.is_file() for it in items):
                    return items
        except Exception:  # noqa: BLE001
            pass

    audio = sc.load_audio(wav)
    dur = len(audio) / sc.SR
    vad = sc.vad_segments(audio, min_silence_ms=250)
    cuts = compute_split_points(dur, vad, target_sec=chunk_sec, max_sec=max(chunk_sec + 30.0, MAX_CHUNK_SEC))

    chunks_dir.mkdir(parents=True, exist_ok=True)
    # 清理旧的多余分片
    for old in chunks_dir.glob("chunk_*.mp3"):
        old.unlink(missing_ok=True)

    chunks: list[AudioChunk] = []
    for idx in range(len(cuts) - 1):
        a, b = cuts[idx], cuts[idx + 1]
        mp3 = chunks_dir / f"chunk_{idx + 1:02d}.mp3"
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-ss", f"{a:.2f}", "-to", f"{b:.2f}",
                "-i", str(wav),
                "-c:a", "libmp3lame", "-b:a", bitrate,
                str(mp3),
            ],
            check=True,
        )
        chunks.append(AudioChunk(idx + 1, a, b, mp3))

    manifest_p.write_text(
        json.dumps(
            {
                "sig": sig,
                "chunks": [
                    {"index": c.index, "start": c.start, "end": c.end, "dur": c.dur, "path": str(c.path)}
                    for c in chunks
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return chunks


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
        "2. 单行短条断句：按说话停顿和自然短语边界切分，每条目标 7～14 字（尽量不超过 16 字，也不要把完整短句切得太碎成 2～3 字）；不要把数字和单位拆成两行（如 18/公里、80/分钟）；不要把「的/一个/一些/了/就/这个/那个/和/跟/在/很/非常」悬在行尾，不要把「的/了/里/们/着/过」放行首。",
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


def parse_agy_response(raw_stdout: str, episode_prompt: str | None = None) -> tuple[list[str], list[dict[str, str]]]:
    """解析 agy -p 返回的 JSON（带围栏/前后杂讯容错及纯文本回退）。"""
    text = raw_stdout.strip()
    if not text:
        return [], []

    data = None
    # 1. 优先提取 ```json ... ``` 围栏
    m = _FENCE_JSON.search(text)
    if m:
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            data = None
    # 2. 尝试整段或首尾大括号切片解析 JSON
    if data is None:
        lo, hi = text.find("{"), text.rfind("}")
        if lo != -1 and hi > lo:
            try:
                data = json.loads(text[lo:hi + 1])
            except json.JSONDecodeError:
                data = None

    if isinstance(data, dict) and isinstance(data.get("lines"), list):
        lines = [clean_subtitle_line(str(x), episode_prompt) for x in data["lines"]]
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
        return lines, uncertain

    # 3. 兜底：按行解析纯文本输出
    lines = []
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith(("```", "#", "{", "}")):
            continue
        ln = _LEAD_NUM.sub("", ln)
        cleaned = clean_subtitle_line(ln, episode_prompt)
        if cleaned:
            lines.append(cleaned)
    return lines, []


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
        lines, uncertain = parse_agy_response(proc.stdout, episode_prompt=episode_prompt)
        if lines or (attempt == retries and '"lines"' in proc.stdout):
            return ChunkResult(chunk, lines, uncertain, round(time.time() - t0, 1))
        last_err = f"chunk {chunk.index} 未解析出有效字幕：{proc.stdout.strip()[:200]}"
    raise RuntimeError(last_err or f"chunk {chunk.index} 转写失败")


def build_draft_cues(results: list[ChunkResult]) -> list[sc.Cue]:
    """把各分段字幕按字数比例分配草稿占位时间戳（保证单调不重叠；真实口型时间交阶段二 force_align.py）。"""
    cues: list[sc.Cue] = []
    for res in sorted(results, key=lambda r: r.chunk.index):
        if not res.lines:
            continue
        a, b = res.chunk.start, res.chunk.end
        span = max(b - a, len(res.lines) * 0.25)
        weights = [max(len(sc.norm(ln)), 1) for ln in res.lines]
        tot = sum(weights)
        acc = 0
        for ln, w in zip(res.lines, weights):
            s = a + span * (acc / tot)
            acc += w
            e = a + span * (acc / tot)
            if e <= s + 0.05:
                e = s + 0.20
            cues.append(sc.Cue(round(s, 2), round(e, 2), ln))
    # 确保严格单调不重叠
    for i in range(len(cues) - 1):
        if cues[i].end > cues[i + 1].start:
            cues[i].end = max(round(cues[i].start + 0.10, 2), round(cues[i + 1].start - 0.02, 2))
        if cues[i + 1].start < cues[i].end:
            cues[i + 1].start = cues[i].end
            if cues[i + 1].end <= cues[i + 1].start:
                cues[i + 1].end = round(cues[i + 1].start + 0.20, 2)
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
    unc_rows: list[tuple[str, str, str]] = []
    for res in sorted(results, key=lambda r: r.chunk.index):
        window = f"{sc.fmt_clock(res.chunk.start)}–{sc.fmt_clock(res.chunk.end)}"
        for u in res.uncertain:
            unc_rows.append((window, u.get("text", ""), u.get("note", "")))

    model_label = f"{model} (effort={effort})" if effort else model
    lines = [
        f"# 多模态字幕听写报告：{txt_name}",
        (
            f"模型：`{model_label}`｜分段 {len(results)} 段｜共 {len(cues)} 条（均值 {avg_len:.1f} 字，最长 {max_len} 字）｜"
            f"模型自报存疑 **{len(unc_rows)}** 处｜切条/长度提醒 {len(hygiene_rows)} 条｜耗时 {total_elapsed:.1f}s"
        ),
    ]
    if unc_rows:
        lines.append(f"\n## 1. 模型自报听不清 / 口误存疑（{len(unc_rows)}，优先核对）")
        lines.append("| 时段 | 字幕原文 | 说明 |")
        lines.append("| --- | --- | --- |")
        for win, text, note in unc_rows:
            lines.append(f"| {win} | {_esc(text)} | {_esc(note)} |")
    if hygiene_rows:
        lines.append(f"\n## 2. 偏长行与切条提醒（{len(hygiene_rows)}）")
        lines.append("| 类型 | # | 时间 | 字幕 | 说明 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for r in hygiene_rows[:60]:
            lines.append(
                f"| {r['kind']} | {r['i']} | {sc.fmt_clock(r['start'])} | "
                f"{_esc(r['text'])} | {_esc(r['detail'])} |"
            )
        if len(hygiene_rows) > 60:
            lines.append(f"| … | | | 另有 {len(hygiene_rows) - 60} 条 | |")
    if not unc_rows and not hygiene_rows:
        lines.append("\n本轮无自报存疑与切条提醒，可快速通览后回复「改好了」进入阶段二 `force_align.py` 对口型。")
    else:
        lines.append("\n建议优先核对上述存疑与切条提醒；改好后回复「改好了」，由 `force_align.py` 统一重写精确口型时间。")
    return "\n".join(lines) + "\n"


def _run(args) -> int:
    txt = Path(args.txt).expanduser()
    if txt.exists() and not args.force:
        raise SystemExit(f"{txt} 已存在。人手改过的字不要被初稿冲掉；确实要重来加 --force。")

    if not args.dry_run:
        if not args.allow_any_model and args.model.lower().startswith("claude"):
            raise SystemExit(
                f"模型 {args.model!r} 不支持原生听音频，请改用 Gemini 多模态模型（默认 {DEFAULT_MODEL}，可用 `agy models` 查看），或加 --allow-any-model 强行尝试。"
            )
        if shutil.which(args.agy_bin) is None and not Path(args.agy_bin).is_file():
            raise SystemExit(f"找不到 AGY CLI（{args.agy_bin}）。请先安装 agy，或回退离线方案 tools/subs/draft_subs.py。")

    t0 = time.time()
    wav = sc.ensure_wav(Path(args.audio).expanduser())
    episode_prompt = sc.resolve_prompt(args.prompt, txt)
    glossary_words = _load_glossary_words(Path(args.glossary).expanduser() if args.glossary else None)
    chunks_dir = wav.parent / "chunks"
    chunks = slice_audio_chunks(wav, chunks_dir, chunk_sec=args.chunk_sec, bitrate=args.bitrate)

    print(
        f"[multimodal] model={args.model}"
        + (f" effort={args.effort}" if args.effort else "")
        + f" chunks={len(chunks)} jobs={args.jobs}",
        file=sys.stderr,
    )
    if args.dry_run:
        for c in chunks:
            print(f"  chunk_{c.index:02d}: {sc.fmt_clock(c.start)}–{sc.fmt_clock(c.end)} ({c.dur:.1f}s) -> {c.path}")
        return 0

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
    ap.add_argument("--chunk-sec", type=float, default=DEFAULT_CHUNK_SEC, help=f"目标分段时长秒数（默认 {DEFAULT_CHUNK_SEC:g}s）")
    ap.add_argument("--bitrate", default=DEFAULT_BITRATE, help=f"分段 mp3 码率（默认 {DEFAULT_BITRATE}）")
    ap.add_argument("-j", "--jobs", type=int, default=DEFAULT_JOBS, help=f"并发 AGY 分段数（默认 {DEFAULT_JOBS}）")
    ap.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS, help=f"偏长行提醒阈值（默认 {DEFAULT_MAX_CHARS} 字）")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help=f"单段超时秒数（默认 {DEFAULT_TIMEOUT}s）")
    ap.add_argument("--report", help="多模态听写报告路径（默认 <wav 同目录>/multimodal-report.md）")
    ap.add_argument("--agy-bin", default="agy", help="agy 可执行文件路径（默认 agy）")
    ap.add_argument("--allow-any-model", action="store_true", help="跳过 Gemini 模型名检查")
    ap.add_argument("--force", action="store_true", help="txt 已存在也覆盖（默认拒绝，防止冲掉人手改的字）")
    ap.add_argument("--dry-run", action="store_true", help="只切音频分片并打印计划，不调用 agy")
    args = ap.parse_args(argv)

    media_dir = _media_dir_from_audio(Path(args.audio))
    if args.dry_run:
        return _run(args)
    with log_timeline.span(media_dir, "multimodal-subs") as wall:
        wall.rc = _run(args)
        return wall.rc


if __name__ == "__main__":
    raise SystemExit(main())
