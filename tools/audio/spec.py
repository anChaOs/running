"""Declarative audio pipeline configuration loaded from tools/export-spec.json."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent.parent
SPEC_PATH = TOOLS_DIR / "export-spec.json"

DEFAULT_AUDIO_SECTION: dict[str, Any] = {
    "default_profile": "outdoor-run",
    "profiles": {
        "outdoor-run": {
            "description": "日常马路边跑边说：温和压大车(-12dB) + 不抬静音动态压缩 + 词级保护高频柔化吸鼻",
            "stages": [
                {"name": "denoise", "enabled": True, "engine": "deepfilternet3", "atten_lim_db": 12.0},
                {
                    "name": "dynamics",
                    "enabled": True,
                    "highpass_hz": 90,
                    "compressor": {
                        "threshold_db": -22.0,
                        "ratio": 2.5,
                        "attack_ms": 10.0,
                        "release_ms": 150.0,
                        "makeup_db": 2.0,
                    },
                },
                {
                    "name": "de_event",
                    "enabled": True,
                    "targets": ["sniffle"],
                    "crossover_hz": 1300,
                    "atten_db": -15.0,
                    "fade_ms": 40.0,
                    "word_gap_s": 0.08,
                    "word_pad_left_s": 0.045,
                    "word_pad_right_s": 0.070,
                    "min_dur_s": 0.10,
                    "max_dur_s": 0.75,
                    "hf_low_hz": 1500,
                    "hf_high_hz": 7000,
                    "lf_low_hz": 120,
                    "lf_high_hz": 800,
                    "local_bg_mult": 1.9,
                    "min_hi_rms": 0.0018,
                    "min_hf_ratio": 0.60,
                    "warn_ratio": 0.20,
                },
                {
                    "name": "sfx",
                    "enabled": True,
                    "whoosh_volume": 0.95,
                    "card_sfx_enabled": True,
                    "card_sfx_volume": 0.22,
                    "card_sfx_speech_duck_db": -3.5,
                },
                {
                    "name": "bgm",
                    "enabled": False,
                    "path": None,
                    "target_lufs": -33.0,
                    "highpass_hz": 80,
                    "lowpass_hz": 9000,
                    "voice_scoop_hz": 1600,
                    "voice_scoop_db": -4.0,
                    "fade_in_s": 1.2,
                    "fade_out_s": 1.5,
                },
                {"name": "loudnorm", "enabled": True, "integrated_lufs": -16.0, "true_peak_db": -1.5, "lra": 7.0},
            ],
        },
        "outdoor-gentle": {
            "description": "更克制户外降噪(-8dB) + 轻度吸鼻柔化(-12dB)",
            "inherits": "outdoor-run",
            "overrides": {
                "denoise": {"atten_lim_db": 8.0},
                "de_event": {"atten_db": -12.0},
            },
        },
        "indoor-talk": {
            "description": "室内或极安静环境：轻降噪(-10dB)，关闭吸鼻检测",
            "inherits": "outdoor-run",
            "overrides": {
                "denoise": {"atten_lim_db": 10.0},
                "de_event": {"enabled": False},
            },
        },
        "raw-bypass": {
            "description": "关闭 AI 降噪与去吸鼻，仅保留无静音抬升压缩、转场音效与两遍响度",
            "inherits": "outdoor-run",
            "overrides": {
                "denoise": {"enabled": False},
                "de_event": {"enabled": False},
            },
        },
    },
}


@dataclass(frozen=True)
class StageSpec:
    name: str
    enabled: bool
    params: dict[str, Any]

    def config_hash(self) -> str:
        payload = {"name": self.name, "enabled": self.enabled, "params": self.params}
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class AudioPipelineSpec:
    profile: str
    description: str
    stages: tuple[StageSpec, ...]
    sample_rate: int = 48000
    abitrate: str = "192k"

    def stage(self, name: str) -> StageSpec | None:
        for item in self.stages:
            if item.name == name:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "description": self.description,
            "sample_rate": self.sample_rate,
            "abitrate": self.abitrate,
            "stages": [
                {"name": s.name, "enabled": s.enabled, **s.params}
                for s in self.stages
            ],
        }

    def config_hash(self) -> str:
        raw = json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AudioPipelineSpec:
        raw_stages = data.get("stages")
        if not isinstance(raw_stages, list):
            raise ValueError("Invalid audio spec dict: missing stages list")
        stages: list[StageSpec] = []
        for item in raw_stages:
            if not isinstance(item, dict) or "name" not in item:
                raise ValueError("Invalid stage entry in audio spec dict")
            s = copy.deepcopy(item)
            name = str(s.pop("name"))
            enabled = bool(s.pop("enabled", True))
            stages.append(StageSpec(name=name, enabled=enabled, params=s))
        return cls(
            profile=str(data.get("profile") or "outdoor-run"),
            description=str(data.get("description") or ""),
            stages=tuple(stages),
            sample_rate=int(data.get("sample_rate", 48000)),
            abitrate=str(data.get("abitrate", "192k")),
        )


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _read_root(spec_path: Path = SPEC_PATH) -> dict[str, Any]:
    if not spec_path.is_file():
        return {"audio": copy.deepcopy(DEFAULT_AUDIO_SECTION)}
    return json.loads(spec_path.read_text(encoding="utf-8"))


def _audio_section(root: dict[str, Any]) -> dict[str, Any]:
    section = root.get("audio")
    if isinstance(section, dict) and isinstance(section.get("profiles"), dict):
        return section
    return copy.deepcopy(DEFAULT_AUDIO_SECTION)


def _resolve_profile_dict(profiles: dict[str, Any], name: str, seen: set[str] | None = None) -> dict[str, Any]:
    seen = seen or set()
    if name in seen:
        raise ValueError(f"Circular audio profile inheritance: {name}")
    if name not in profiles:
        avail = ", ".join(sorted(profiles))
        raise ValueError(f"Unknown audio profile {name!r}; available: {avail}")
    seen.add(name)
    raw = copy.deepcopy(profiles[name])
    parent_name = raw.get("inherits")
    if parent_name:
        parent = _resolve_profile_dict(profiles, str(parent_name), seen)
        stages = copy.deepcopy(parent["stages"])
        overrides = raw.get("overrides") or {}
        if isinstance(overrides, dict):
            by_name = {s["name"]: i for i, s in enumerate(stages)}
            for stage_name, patch in overrides.items():
                if stage_name not in by_name:
                    raise ValueError(f"Profile {name!r} overrides unknown stage {stage_name!r}")
                idx = by_name[stage_name]
                stages[idx] = _deep_merge(stages[idx], patch)
        if "stages" in raw and isinstance(raw["stages"], list):
            stages = copy.deepcopy(raw["stages"])
        return {
            "description": str(raw.get("description") or parent.get("description") or ""),
            "stages": stages,
        }
    if not isinstance(raw.get("stages"), list):
        raise ValueError(f"Audio profile {name!r} must define a stages list")
    return {
        "description": str(raw.get("description") or ""),
        "stages": raw["stages"],
    }


def list_profiles(spec_path: Path = SPEC_PATH) -> list[tuple[str, str]]:
    section = _audio_section(_read_root(spec_path))
    profiles = section["profiles"]
    out: list[tuple[str, str]] = []
    for name in sorted(profiles):
        resolved = _resolve_profile_dict(profiles, name)
        out.append((name, resolved["description"]))
    return out


def load_audio_spec(
    profile: str | None = None,
    *,
    spec_path: Path = SPEC_PATH,
    no_denoise: bool = False,
    no_de_sniffle: bool = False,
    atten_lim_db: float | None = None,
    no_card_sfx: bool = False,
    no_bgm: bool = False,
    bgm_path: str | Path | None = None,
    bgm_lufs: float | None = None,
    bgm_start_s: float | None = None,
    bgm_duck_db: float | None = None,
    bgm_segments: list[dict[str, Any]] | None = None,
) -> AudioPipelineSpec:
    root = _read_root(spec_path)
    section = _audio_section(root)
    chosen = profile or str(section.get("default_profile") or "outdoor-run")
    resolved = _resolve_profile_dict(section["profiles"], chosen)

    timeline = root.get("timeline") or {}
    loudness = root.get("loudness") or {}
    final_cfg = root.get("final") or {}
    sample_rate = int(timeline.get("sample_rate", 48000))
    abitrate = str(final_cfg.get("abitrate", "192k"))

    stages: list[StageSpec] = []
    for item in resolved["stages"]:
        s = copy.deepcopy(item)
        name = str(s.pop("name"))
        enabled = bool(s.pop("enabled", True))
        if name == "loudnorm":
            s.setdefault("integrated_lufs", float(loudness.get("integrated_lufs", -16.0)))
            s.setdefault("true_peak_db", float(loudness.get("true_peak_db", -1.5)))
            s.setdefault("lra", float(loudness.get("lra", 7.0)))
        if name == "denoise":
            if no_denoise:
                enabled = False
            if atten_lim_db is not None:
                s["atten_lim_db"] = float(atten_lim_db)
        if name == "de_event" and no_de_sniffle:
            enabled = False
        if name == "sfx":
            s.setdefault("card_sfx_enabled", True)
            s.setdefault("card_sfx_volume", 0.22)
            s.setdefault("card_sfx_speech_duck_db", -3.5)
            if no_card_sfx:
                s["card_sfx_enabled"] = False
        if name == "bgm":
            if no_bgm:
                enabled = False
                s["path"] = None
                s.pop("segments", None)
            else:
                if bgm_segments is not None and len(bgm_segments) > 0:
                    if bgm_path is not None:
                        raise ValueError("Cannot combine --bgm with multi-segment --bgm-plan/--bgm-auto; choose one")
                    enabled = True
                    segs = copy.deepcopy(bgm_segments)
                    for seg in segs:
                        if bgm_lufs is not None:
                            seg["target_lufs"] = float(bgm_lufs)
                        if bgm_duck_db is not None:
                            seg["duck_db"] = float(bgm_duck_db)
                    s["segments"] = segs
                    s["path"] = None
                elif bgm_path is not None:
                    enabled = True
                    s["path"] = str(Path(bgm_path).expanduser().resolve())
                if bgm_start_s is not None:
                    s["start_s"] = float(bgm_start_s)
                    if bgm_lufs is None:
                        s["target_lufs"] = float(s.get("segment_target_lufs", -18.5))
                if bgm_lufs is not None:
                    s["target_lufs"] = float(bgm_lufs)
                if bgm_duck_db is not None:
                    s["duck_db"] = float(bgm_duck_db)
        stages.append(StageSpec(name=name, enabled=enabled, params=s))

    return AudioPipelineSpec(
        profile=chosen,
        description=resolved["description"],
        stages=tuple(stages),
        sample_rate=sample_rate,
        abitrate=abitrate,
    )
