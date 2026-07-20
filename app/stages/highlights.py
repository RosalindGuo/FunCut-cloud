"""阶段 3:高光识别 —— 场景切换检测 + 音频能量打分。

方法(v0,零模型依赖):
1. ffmpeg select='gt(scene,阈值)' 找场景切换点,把视频分成镜头段
2. 对每段计算音轨 RMS 能量(响的段落通常是高潮/动作/对话密集处)
3. 输出各视频按能量分排序的候选片段表 highlights.json

后续版本可在此接入视觉 LLM 对候选段打分,识别剧情层面的高光。
"""
import json
import re
from pathlib import Path

import numpy as np
import soundfile as sf

from .. import ffmpeg_util

SCENE_THRESHOLD = 0.30   # 场景切换灵敏度
MIN_SEG = 1.0            # 合并短于 1s 的碎段
_PTS_RE = re.compile(r"pts_time:([0-9]+\.?[0-9]*)")


def _scene_boundaries(video: Path, duration: float) -> list[float]:
    stderr = ffmpeg_util.run(
        ["-i", str(video), "-vf", f"select='gt(scene,{SCENE_THRESHOLD})',showinfo",
         "-an", "-f", "null", "NUL"],
        desc=f"场景检测 {video.name}",
    )
    times = sorted({float(m) for m in _PTS_RE.findall(stderr) if 0 < float(m) < duration})
    bounds = [0.0, *times, duration]
    # 合并过短的段
    merged = [bounds[0]]
    for t in bounds[1:]:
        if t - merged[-1] >= MIN_SEG or t == duration:
            merged.append(t)
    if merged[-1] != duration:
        merged.append(duration)
    return merged


def _energy_scores(wav_path: Path | None, bounds: list[float]) -> list[float]:
    """每个 [bounds[i], bounds[i+1]) 段的 RMS 能量;无音轨时返回等分。"""
    n = len(bounds) - 1
    if wav_path is None or not wav_path.exists():
        return [0.5] * n
    samples, sr = sf.read(wav_path, dtype="float32", always_2d=False)
    if samples.ndim > 1:
        samples = samples.mean(axis=1)
    scores = []
    for i in range(n):
        lo = int(bounds[i] * sr)
        hi = max(lo + 1, int(bounds[i + 1] * sr))
        seg = samples[lo:hi]
        scores.append(float(np.sqrt(np.mean(seg**2))) if seg.size else 0.0)
    peak = max(scores) or 1.0
    return [s / peak for s in scores]


def run(job: dict, jdir: Path) -> None:
    audio_map = job["artifacts"].get("analysis_audio", {})
    result = []
    for i, media in enumerate(job["media"]):
        bounds = _scene_boundaries(jdir / media["path"], media["duration"])
        wav_rel = audio_map.get(str(i))
        scores = _energy_scores(jdir / wav_rel if wav_rel else None, bounds)
        segments = [
            {"start": round(bounds[k], 3),
             "end": round(bounds[k + 1], 3),
             "score": round(scores[k], 4)}
            for k in range(len(bounds) - 1)
            if bounds[k + 1] - bounds[k] >= MIN_SEG
        ]
        segments.sort(key=lambda s: s["score"], reverse=True)
        result.append({"video_index": i, "segments": segments})

    out = jdir / "work" / "highlights.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    job["artifacts"]["highlights"] = "work/highlights.json"
