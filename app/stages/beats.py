"""阶段 4:节拍检测 —— librosa 分析 BGM 得到节拍时间序列(卡点依据)。

无 BGM 或检测不到节拍时,回退为固定 2 秒间隔的合成节拍。
"""
import json
from pathlib import Path

FALLBACK_INTERVAL = 2.0
FALLBACK_TOTAL = 120.0


def run(job: dict, jdir: Path) -> None:
    bgm_wav = job["artifacts"].get("bgm_wav")
    tempo = 0.0
    beat_times: list[float] = []

    if bgm_wav:
        import librosa  # 导入较慢,放在函数内

        import numpy as np

        y, sr = librosa.load(str(jdir / bgm_wav), sr=22050, mono=True)
        tempo_val, beat_frames = librosa.beat.beat_track(y=y, sr=sr)
        # librosa 0.11 起 tempo 返回 ndarray
        tempo_arr = np.atleast_1d(tempo_val)
        tempo = float(tempo_arr[0]) if tempo_arr.size else 0.0
        beat_times = [round(float(t), 4) for t in librosa.frames_to_time(beat_frames, sr=sr)]

    if len(beat_times) < 4:
        total = job["artifacts"].get("bgm_duration") or FALLBACK_TOTAL
        beat_times = [round(t * FALLBACK_INTERVAL, 4)
                      for t in range(int(total / FALLBACK_INTERVAL) + 1)]
        tempo = 60.0 / FALLBACK_INTERVAL
        note = "未检测到有效节拍,使用固定间隔"
    else:
        note = f"tempo={tempo:.1f} BPM, {len(beat_times)} 个节拍点"

    out = jdir / "work" / "beats.json"
    out.write_text(json.dumps({"tempo": tempo, "beats": beat_times, "note": note},
                              ensure_ascii=False), encoding="utf-8")
    job["artifacts"]["beats"] = "work/beats.json"
    job["stages"]["beats"]["message"] = note
