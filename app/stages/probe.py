"""阶段 1:素材探测 —— ffprobe 读取每个视频与 BGM 的元信息。"""
from pathlib import Path

from .. import ffmpeg_util


def run(job: dict, jdir: Path) -> None:
    media = []
    for rel in job["inputs"]["videos"]:
        path = jdir / rel
        info = ffmpeg_util.probe(path)
        if info["duration"] <= 0 or not info["width"]:
            raise RuntimeError(f"无法识别的视频文件: {rel}")
        info["path"] = rel
        media.append(info)
    job["media"] = media

    bgm_rel = job["inputs"].get("bgm")
    if bgm_rel:
        bgm_info = ffmpeg_util.probe(jdir / bgm_rel)
        if bgm_info["duration"] <= 0:
            raise RuntimeError(f"无法识别的 BGM 文件: {bgm_rel}")
        job["artifacts"]["bgm_duration"] = bgm_info["duration"]

    outro_rel = job["inputs"].get("outro")
    if outro_rel:
        outro_info = ffmpeg_util.probe(jdir / outro_rel)
        if outro_info["duration"] <= 0 or not outro_info["width"]:
            raise RuntimeError(f"无法识别的片尾文件: {outro_rel}")
        job["artifacts"]["outro_info"] = outro_info
