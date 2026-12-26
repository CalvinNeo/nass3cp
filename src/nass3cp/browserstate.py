"""Stable per-queue-entry state for resumable browser transfers."""

from collections import deque
import shutil
import tempfile
import time
from pathlib import Path


RESUME_TTL_SECONDS = 24 * 3600


class RateTracker:
    """Current transfer rate computed from recent progress samples."""

    def __init__(self, window=2.0):
        self.window = window
        self.samples = deque(maxlen=256)

    def add(self, now, value):
        self.samples.append((now, value))

    def speed(self, now, value):
        """Bytes per second over the most recent window, not since the start."""
        if len(self.samples) < 2:
            return 0
        cutoff = now - self.window
        baseline = None
        for stamp, amount in self.samples:
            if stamp >= cutoff:
                baseline = (stamp, amount)
                break
        if baseline is None:
            baseline = self.samples[-1]
        elapsed = now - baseline[0]
        if elapsed <= 0:
            return 0
        return max(0, int((value - baseline[1]) / elapsed))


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
