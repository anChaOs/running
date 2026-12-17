"""DeepFilterNet3 native CLI adapter (48 kHz real-time speech enhancement)."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from . import EngineResult

DEFAULT_BIN_CANDIDATES: tuple[Path, ...] = (
    Path.home() / "Movies" / "running-content" / ".models" / "bin" / "deep-filter",
    Path.home() / ".local" / "bin" / "deep-filter",
)


def find_deep_filter_bin(explicit: str | None = None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_file() and os.access(p, os.X_OK) else None
    env_bin = os.environ.get("DEEP_FILTER_BIN")
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return p
    for cand in DEFAULT_BIN_CANDIDATES:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    found = shutil.which("deep-filter")
    return Path(found) if found else None


class DeepFilterNet3Engine:
    name = "deepfilternet3"

    def is_available(self) -> bool:
        return find_deep_filter_bin() is not None

    def enhance(self, input_wav: Path, output_wav: Path, params: dict[str, Any]) -> EngineResult:
        bin_path = find_deep_filter_bin(params.get("binary"))
        if bin_path is None:
            raise FileNotFoundError(
                "deep-filter binary not found. Install the DeepFilterNet3 CLI binary for your platform to "
                "~/Movies/running-content/.models/bin/deep-filter (or set DEEP_FILTER_BIN), "
                "or run with --no-denoise / --audio-profile raw-bypass."
            )
        atten_lim_db = float(params.get("atten_lim_db", 12.0))
        post_filter = bool(params.get("post_filter", False))

        output_wav.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="df3-stage-") as tmp:
            tmp_out = Path(tmp)
            cmd = [
                str(bin_path),
                "-D",
                "-a",
                f"{atten_lim_db:g}",
                "-o",
                str(tmp_out),
            ]
            if post_filter:
                cmd.append("--pf")
            cmd.append(str(input_wav))
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            if proc.returncode != 0:
                err_tail = (proc.stderr or "").strip()[-600:]
                raise RuntimeError(f"deep-filter failed (rc={proc.returncode}): {err_tail}")
            produced = tmp_out / input_wav.name
            if not produced.is_file():
                raise RuntimeError(f"deep-filter did not produce expected output: {produced}")
            tmp_dst = output_wav.with_name(f"{output_wav.name}.part.{os.getpid()}")
            shutil.move(str(produced), str(tmp_dst))
            tmp_dst.replace(output_wav)

        elapsed = round(time.monotonic() - t0, 2)
        return EngineResult(
            output_wav=output_wav,
            metrics={
                "engine": self.name,
                "binary": str(bin_path),
                "atten_lim_db": atten_lim_db,
                "post_filter": post_filter,
                "elapsed_s": elapsed,
            },
        )
