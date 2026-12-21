"""Report all local FunCut runtime dependencies without calling paid APIs."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import bgm_library
from app.config import settings
from app.ffmpeg_util import ffmpeg_exe, ffprobe_exe
from app.stages import tts, zhuque_client


def executable_works(executable: str) -> bool:
    try:
        result = subprocess.run(
            [executable, "-version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def row(label: str, ok: bool, detail: str = "") -> bool:
    suffix = f" - {detail}" if detail else ""
    print(f"[{'OK' if ok else 'MISSING'}] {label}{suffix}")
    return ok


def main() -> int:
    ffmpeg_ok = executable_works(ffmpeg_exe())
    ffprobe_ok = executable_works(ffprobe_exe())
    python_ok = all(
        importlib.util.find_spec(name) is not None
        for name in ("fastapi", "uvicorn", "requests", "oss2", "librosa", "soundfile")
    )
    if settings.asr.provider == "zhuque":
        asr_ok = zhuque_client.configured(settings.zhuque.asr_task_code)
    elif settings.asr.provider == "funasr_server":
        asr_ok = bool(settings.asr.base_url)
    else:
        asr_ok = bool(settings.dashscope_api_key)
    zhuque_model_ok = zhuque_client.configured_tool()
    highlight_ready = zhuque_client.configured(settings.zhuque.highlight_task_code)
    narration_ready = zhuque_client.configured(settings.zhuque.narration_task_code)
    highlight_llm_ok = highlight_ready or bool(settings.llm.api_key)
    narration_llm_ok = narration_ready or bool(settings.llm.api_key)
    if settings.tts.provider.lower() == "zhuque":
        try:
            task_code, _ = tts.zhuque_tts_route("en-US")
            tts_ok = zhuque_client.configured(task_code)
        except RuntimeError:
            tts_ok = False
        tts_detail = "Zhuque MODEL / TOOL x-api-key"
    else:
        tts_ok = bool(settings.dashscope_api_key or settings.llm.api_key or settings.tts.api_key)
        tts_detail = settings.tts.provider
    oss_ok = bool(
        settings.aliyun_ims.access_key_id
        and settings.aliyun_ims.access_key_secret
        and settings.aliyun_ims.oss_bucket
        and settings.aliyun_ims.region
    )
    separation_ok = bool(settings.zhuque.audio_process_enabled and zhuque_client.configured_tool() and oss_ok)
    separation_detail = "Zhuque processAudio TOOL x-api-key + OSS"
    safety_ok = bool(zhuque_client.configured(settings.zhuque.safety_task_code) and oss_ok)
    tracks = bgm_library.list_tracks().get("tracks") or []
    available_tracks = sum(1 for track in tracks if track.get("available"))

    print("=== Local runtime ===")
    core = [
        row("FFmpeg", ffmpeg_ok, ffmpeg_exe()),
        row("FFprobe", ffprobe_ok, ffprobe_exe()),
        row("Python dependencies", python_ok),
        row("BGM library", available_tracks > 0, f"{available_tracks} tracks available"),
    ]
    print("\n=== Model services ===")
    services = [
        row("Zhuque gateway credentials", zhuque_model_ok, "MODEL / TOOL x-api-key; x-system-id=zhangshi"),
        row("Subtitle recognition / ASR", asr_ok, settings.asr.provider),
        row("Highlight LLM", highlight_llm_ok, "Zhuque" if highlight_ready else "fallback"),
        row("Narration LLM", narration_llm_ok, "Zhuque" if narration_ready else "fallback"),
        row("Narration TTS", tts_ok, tts_detail),
        row("Vocal separation", separation_ok, separation_detail),
        row("Sensitive-content audit", safety_ok, "Zhuque multimodal + OSS"),
    ]
    print("\n=== Mode readiness ===")
    modes = [
        row("Beat montage", ffmpeg_ok and ffprobe_ok and python_ok),
        row("Highlight plot edit", ffmpeg_ok and ffprobe_ok and asr_ok and highlight_llm_ok),
        row("Short-drama narration", ffmpeg_ok and ffprobe_ok and asr_ok and narration_llm_ok and tts_ok),
        row("Episode concatenation", ffmpeg_ok and ffprobe_ok and python_ok),
    ]

    ready = all(core + services + modes)
    print()
    print("All FunCut local runtime checks passed." if ready else "FunCut local runtime setup is incomplete.")
    print("This command does not call external APIs or validate remaining account balance.")
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
