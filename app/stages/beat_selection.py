"""Local, bounded visual checks for beat-mode candidate selection."""
import subprocess
import time
from pathlib import Path

import numpy as np

from .. import ffmpeg_util


def sample_frames(path: Path, start: float, duration: float) -> np.ndarray:
    proc = subprocess.run(
        [ffmpeg_util.ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
         "-threads", "1", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}",
         "-i", str(path), "-an", "-sn", "-filter_threads", "1",
         "-vf", f"fps={3 / duration:.8f},scale=32:32,format=gray",
         "-frames:v", "3", "-f", "rawvideo", "pipe:1"],
        capture_output=True, timeout=8,
    )
    if proc.returncode or not proc.stdout or len(proc.stdout) % 1024:
        raise RuntimeError("Cannot decode candidate frames")
    return np.frombuffer(proc.stdout, dtype=np.uint8).reshape(-1, 1024).astype(np.float32)


def is_blank(frames: np.ndarray) -> bool:
    # Reject only near-empty black/white images, not ordinary dark drama scenes.
    black = np.mean(frames < 16, axis=1) > 0.985
    white = np.mean(frames > 240, axis=1) > 0.985
    return bool(np.all(black | white))


def visually_similar(first: np.ndarray, second: np.ndarray) -> bool:
    a = first - first.mean(axis=1, keepdims=True)
    b = second - second.mean(axis=1, keepdims=True)
    norms = np.linalg.norm(a, axis=1)[:, None] * np.linalg.norm(b, axis=1)[None, :]
    correlation = (a @ b.T) / np.maximum(norms, 1e-6)
    difference = np.mean(np.abs(first[:, None, :] - second[None, :, :]), axis=2)
    matches = (correlation > 0.97) & (difference < 12)
    return bool(np.count_nonzero(matches.any(axis=1)) >= min(2, len(first)))


class VisualGuard:
    def __init__(self, clip_count: int):
        self.accepted: list[np.ndarray] = []
        self.checked = 0
        self.limit = min(256, max(24, clip_count * 4))
        self.started = time.monotonic()

    def check(self, path: Path, start: float, duration: float) -> tuple[str, np.ndarray | None]:
        if self.checked >= self.limit or time.monotonic() - self.started > 60:
            raise RuntimeError("卡点画面筛选达到处理上限，请缩短目标时长或更换素材")
        self.checked += 1
        try:
            frames = sample_frames(path, start, duration)
        except (OSError, subprocess.TimeoutExpired, RuntimeError):
            return "decode_failed", None
        if is_blank(frames):
            return "blank", None
        if any(visually_similar(frames, old) for old in self.accepted):
            return "similar", None
        return "accepted", frames
