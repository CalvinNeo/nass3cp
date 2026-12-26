"""Stable per-queue-entry state for resumable browser transfers."""

import shutil
import tempfile
import time
from pathlib import Path


RESUME_TTL_SECONDS = 24 * 3600


def resume_root() -> Path:
    return Path(tempfile.gettempdir()) / "nass3cp-browser-resume"


def resume_directory(identifier: str) -> Path:
    directory = resume_root() / identifier
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def remove_resume_directory(identifier: str) -> None:
    shutil.rmtree(str(resume_root() / identifier), ignore_errors=True)


def sweep_resume_root() -> None:
    """Drop resume state that no transfer has touched within the retention window."""
    cutoff = time.time() - RESUME_TTL_SECONDS
    try:
        entries = list(resume_root().iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(str(entry), ignore_errors=True)
        except OSError:
            continue
