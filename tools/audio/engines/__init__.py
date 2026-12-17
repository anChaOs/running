"""Pluggable speech-enhancement engine registry."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class EngineResult:
    output_wav: Path
    metrics: dict[str, Any]


class DenoiseEngine(Protocol):
    name: str

    def is_available(self) -> bool: ...

    def enhance(self, input_wav: Path, output_wav: Path, params: dict[str, Any]) -> EngineResult: ...


from .deepfilternet import DeepFilterNet3Engine  # noqa: E402
from .noop import NoopEngine  # noqa: E402

_ENGINES: dict[str, DenoiseEngine] = {
    "deepfilternet3": DeepFilterNet3Engine(),
    "noop": NoopEngine(),
}


def register_engine(name: str, engine: DenoiseEngine) -> None:
    _ENGINES[name] = engine


def list_engines() -> list[str]:
    return sorted(_ENGINES)


def get_engine(name: str) -> DenoiseEngine:
    if name not in _ENGINES:
        avail = ", ".join(sorted(_ENGINES))
        raise ValueError(f"Unknown denoise engine {name!r}; available: {avail}")
    return _ENGINES[name]
