"""阶段 2:音频提取 —— 为分析准备 wav(视频音轨、BGM)。

分析用统一规格:单声道 22050Hz 16bit wav,librosa/numpy 直接可读。
"""
from pathlib import Path

from .. import ffmpeg_util


def _extract_wav(src: Path, dst: Path) -> None:
    ffmpeg_util.run(
        ["-i", str(src), "-vn", "-ac", "1", "-ar", "22050",
         "-c:a", "pcm_s16le", str(dst)],
        desc=f"提取音频 {src.name}",
    )


def run(job: dict, jdir: Path) -> None:
    work = jdir / "work"
    audio_map = {}
    for i, media in enumerate(job["media"]):
        if not media["has_audio"]:
            continue
        dst = work / f"audio_{i}.wav"
        _extract_wav(jdir / media["path"], dst)
        audio_map[str(i)] = f"work/{dst.name}"
    job["artifacts"]["analysis_audio"] = audio_map

    bgm_rel = job["inputs"].get("bgm")
    if bgm_rel:
        dst = work / "bgm.wav"
        _extract_wav(jdir / bgm_rel, dst)
        job["artifacts"]["bgm_wav"] = "work/bgm.wav"
