"""ffmpeg/ffprobe 封装:路径解析、执行、探测。

约定:全程使用 libx264 软件编码(本机 QSV 硬件编码会导致 GPU 驱动崩溃)。
"""
import json
import subprocess
from pathlib import Path

from .config import settings


class FFmpegError(RuntimeError):
    pass


def ffmpeg_exe() -> str:
    return settings.ffmpeg_path or "ffmpeg"


def ffprobe_exe() -> str:
    if settings.ffmpeg_path:
        sibling = Path(settings.ffmpeg_path).parent / "ffprobe.exe"
        if sibling.exists():
            return str(sibling)
    return "ffprobe"


def run(args: list[str], desc: str = "", timeout: int = 1800) -> str:
    """运行 ffmpeg,返回 stderr 文本(ffmpeg 的日志都在 stderr)。失败抛 FFmpegError。"""
    cmd = [ffmpeg_exe(), "-y", "-hide_banner", *args]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise FFmpegError(f"{desc or 'ffmpeg'} 执行超时({timeout}s)") from exc
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-8:]
        raise FFmpegError(f"{desc or 'ffmpeg'} 失败(exit {proc.returncode}):\n" + "\n".join(tail))
    return proc.stderr or ""


def probe(path: str | Path) -> dict:
    """ffprobe 探测媒体文件,返回 {duration, width, height, fps, has_audio}。"""
    cmd = [
        ffprobe_exe(), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    if proc.returncode != 0:
        raise FFmpegError(f"ffprobe 失败: {path}\n{(proc.stderr or '').strip()[-500:]}")
    data = json.loads(proc.stdout or "{}")

    info = {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0, "has_audio": False}
    fmt = data.get("format") or {}
    try:
        info["duration"] = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        pass
    for stream in data.get("streams") or []:
        if stream.get("codec_type") == "video" and not info["width"]:
            info["width"] = int(stream.get("width") or 0)
            info["height"] = int(stream.get("height") or 0)
            rate = str(stream.get("avg_frame_rate") or "0/1")
            try:
                num, den = rate.split("/")
                info["fps"] = round(float(num) / float(den), 3) if float(den) else 0.0
            except (ValueError, ZeroDivisionError):
                info["fps"] = 0.0
            if not info["duration"]:
                try:
                    info["duration"] = float(stream.get("duration") or 0)
                except (TypeError, ValueError):
                    pass
        elif stream.get("codec_type") == "audio":
            info["has_audio"] = True
    return info
