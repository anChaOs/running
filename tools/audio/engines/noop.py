"""Pass-through denoise engine for testing and raw-bypass profiles."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from . import EngineResult


class NoopEngine:
    name = "noop"

    def is_available(self) -> bool:
        return True

    def enhance(self, input_wav: Path, output_wav: Path, params: dict[str, Any]) -> EngineResult:
        output_wav.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(input_wav, output_wav)
        return EngineResult(output_wav=output_wav, metrics={"engine": self.name, "bypass": True})
