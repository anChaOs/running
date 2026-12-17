"""Declarative, stage-cached audio post-processing pipeline for running vlogs."""

from __future__ import annotations

from .context import AudioContext, audio_renders_dir, find_words_json, program_audio_signature
from .pipeline import (
    DEFAULT_FINAL_AUDIO_NAME,
    PIPELINE_LOG_NAME,
    PipelineRun,
    final_audio_path,
    final_audio_reusable,
    run_ab,
    run_finalize,
    run_prep,
)
from .spec import AudioPipelineSpec, StageSpec, list_profiles, load_audio_spec

__all__ = [
    "AudioContext",
    "AudioPipelineSpec",
    "DEFAULT_FINAL_AUDIO_NAME",
    "PIPELINE_LOG_NAME",
    "PipelineRun",
    "StageSpec",
    "audio_renders_dir",
    "final_audio_path",
    "final_audio_reusable",
    "find_words_json",
    "list_profiles",
    "load_audio_spec",
    "program_audio_signature",
    "run_ab",
    "run_finalize",
    "run_prep",
]
