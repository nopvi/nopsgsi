"""Resolve local helper binaries before using the host PATH."""

from __future__ import annotations

import os
import platform
import shutil
from pathlib import Path


TOOLS_DIR = Path(__file__).resolve().parent


def _platform_directory() -> str | None:
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        return "linux-x86_64"
    if machine in {"aarch64", "arm64"}:
        return "linux-arm64"
    return None


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def get_tool(name: str) -> str | None:
    """Return a local helper path, an architecture build, or a PATH command."""
    name = Path(name).name
    candidates = [TOOLS_DIR / name]
    platform_directory = _platform_directory()
    if platform_directory:
        candidates.append(TOOLS_DIR / platform_directory / name)
    for candidate in candidates:
        if _executable(candidate):
            return str(candidate)
    path_tool = shutil.which(name)
    if path_tool:
        return path_tool
    fallbacks = {
        "pacextractor": TOOLS_DIR / "pacextractor.py",
        "payload-dumper-go": TOOLS_DIR / "payload_dumper.py",
    }
    fallback = fallbacks.get(name)
    if fallback and _executable(fallback):
        return str(fallback)
    return None
