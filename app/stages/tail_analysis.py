"""Detect removable episode endings before ordered concatenation."""
import json
import os
import re
import time
from pathlib import Path

import oss2

from .. import ffmpeg_util, jobstore
from ..config import settings
from . import zhuque_client

TAIL_WINDOW_SECONDS = 12.0
MIN_TRIM_SECONDS = 0.8
MIN_KEEP_SECONDS = 3.0
MODEL_CONFIDENCE = 0.82

_FREEZE_START = re.compile(r"freeze_start:\s*([0-9.]+)")
_FREEZE_END = re.compile(r"freeze_end:\s*([0-9.]+)")
_BLACK = re.compile(r"black_start:([0-9.]+)\s+black_end:([0-9.]+)")

TAIL_PROMPT = """You review only the final seconds of one short-drama episode.
The image is a contact sheet in chronological order, left to right and top to bottom.
Decide whether the ending contains removable non-story footage such as prolonged slow motion,
replay, freeze frame, decorative end effects, credits, logo animation, or black frames.

Video duration: {duration} seconds
Window start: {window_start} seconds
Frame timestamps: {timestamps}

Return strict JSON only:
{{
  "has_invalid_tail": true,
  "cut_at": 118.4,
  "confidence": 0.92,
  "type": "slow_motion|replay|freeze|end_effect|credits|black|normal",
  "reason": "brief visible evidence"
}}

Rules:
- cut_at is an absolute source-video timestamp.
- Preserve normal dialogue, reactions, cliffhangers and meaningful story action.
- If uncertain, return has_invalid_tail=false, type=normal and cut_at={duration}.
- Never remove more than the reviewed final window.
"""


def _signal_decision(path: Path, duration: float) -> dict:
    window_start = max(0.0, duration - TAIL_WINDOW_SECONDS)
    reviewed = duration - window_start
    log = ffmpeg_util.run([
        "-ss", f"{window_start:.3f}", "-i", str(path),
        "-vf", "freezedetect=n=-45dB:d=1.5,blackdetect=d=0.6:pix_th=0.10",
        "-an", "-f", "null", os.devnull,
    ], desc="检测片尾黑场与冻结画面", timeout=180)
    candidates: list[tuple[float, str]] = []
    freeze_starts = [float(value) for value in _FREEZE_START.findall(log)]
    freeze_ends = [float(value) for value in _FREEZE_END.findall(log)]
    for index, start in enumerate(freeze_starts):
        end = freeze_ends[index] if index < len(freeze_ends) else reviewed
        if end >= reviewed - 0.35:
            candidates.append((window_start + start, "freeze"))
    for start_text, end_text in _BLACK.findall(log):
        start, end = float(start_text), float(end_text)
        if end >= reviewed - 0.35:
            candidates.append((window_start + start, "black"))
    if not candidates:
        return {"cut_at": duration, "trimmed": False, "type": "normal", "confidence": 1.0,
                "reason": "未检测到明确黑场或长冻结片尾"}
    cut_at, kind = min(candidates, key=lambda item: item[0])
    if duration - cut_at < MIN_TRIM_SECONDS or cut_at < MIN_KEEP_SECONDS:
        return {"cut_at": duration, "trimmed": False, "type": "normal", "confidence": 1.0,
                "reason": "疑似片尾过短，保守保留"}
    return {"cut_at": round(cut_at, 3), "trimmed": True, "type": kind, "confidence": 0.99,
            "reason": "检测到持续至视频结束的黑场或冻结画面"}


def _contact_sheet(path: Path, out: Path, duration: float) -> tuple[float, list[float]]:
    start = max(0.0, duration - TAIL_WINDOW_SECONDS)
    reviewed = max(0.1, duration - start)
    interval = reviewed / 12.0
    timestamps = [round(min(duration, start + interval * index), 2) for index in range(12)]
    ffmpeg_util.run([
        "-ss", f"{start:.3f}", "-t", f"{reviewed:.3f}", "-i", str(path),
        "-vf", f"fps=1/{interval},scale=320:180:force_original_aspect_ratio=decrease,"
               "pad=320:180:(ow-iw)/2:(oh-ih)/2:black,tile=4x3:nb_frames=12:padding=4:margin=4",
        "-frames:v", "1", "-q:v", "4", str(out),
    ], desc="生成片尾识别联系表", timeout=180)
    return start, timestamps


def _bucket() -> oss2.Bucket:
    key_id = settings.aliyun_ims.access_key_id
    key_secret = settings.aliyun_ims.access_key_secret
    bucket_name = settings.aliyun_ims.oss_bucket
    region = settings.aliyun_ims.region
    if not all((key_id, key_secret, bucket_name, region)):
        raise RuntimeError("片尾语义识别缺少 OSS 临时存储配置")
    session = oss2.Session()
    session.session.trust_env = False
    return oss2.Bucket(oss2.Auth(key_id, key_secret), f"https://oss-{region}.aliyuncs.com",
                       bucket_name, session=session)


def _model_decision(job: dict, jdir: Path, video_index: int, media: dict) -> dict | None:
    task_code = settings.zhuque.tail_task_code
    if not zhuque_client.configured(task_code):
        return None
    duration = float(media["duration"])
    sheet = jdir / "work" / f"tail_{video_index:03d}.jpg"
    start, timestamps = _contact_sheet(jdir / media["path"], sheet, duration)
    bucket = _bucket()
    key = f"funcut-tail/{job['id']}/{int(time.time())}-{video_index}.jpg"
    try:
        bucket.put_object_from_file(key, str(sheet))
        url = bucket.sign_url("GET", key, settings.zhuque.timeout + 600)
        prompt = TAIL_PROMPT.format(duration=round(duration, 3), window_start=round(start, 3),
                                    timestamps=json.dumps(timestamps))
        result = zhuque_client.call_text_task(
            task_code,
            {"duration": round(duration, 3), "window_start": round(start, 3),
             "timeline_manifest": json.dumps(timestamps)},
            prompt=prompt, images=[url], thinking="disabled", temperature=0.1, max_tokens=500,
        )
    finally:
        try:
            bucket.delete_object(key)
        except Exception:
            pass
    try:
        confidence = max(0.0, min(float(result.get("confidence") or 0), 1.0))
        cut_at = max(start, min(float(result.get("cut_at") or duration), duration))
    except (TypeError, ValueError):
        return None
    trimmed = bool(result.get("has_invalid_tail")) and confidence >= MODEL_CONFIDENCE
    if not trimmed or duration - cut_at < MIN_TRIM_SECONDS or cut_at < MIN_KEEP_SECONDS:
        return {"cut_at": duration, "trimmed": False, "type": "normal", "confidence": confidence,
                "reason": str(result.get("reason") or "模型未确认无效片尾")[:240]}
    return {"cut_at": round(cut_at, 3), "trimmed": True,
            "type": str(result.get("type") or "end_effect")[:40], "confidence": confidence,
            "reason": str(result.get("reason") or "模型确认无效片尾")[:240]}


def run(job: dict, jdir: Path) -> None:
    items = []
    model_requests = 0
    notes = []
    total = len(job.get("media") or [])
    for index, media in enumerate(job.get("media") or []):
        job["stages"]["tail_analysis"]["message"] = f"检查第 {index + 1}/{total} 集片尾"
        job["stages"]["tail_analysis"]["progress"] = int(index / max(1, total) * 100)
        jobstore.save(job)
        duration = float(media.get("duration") or 0)
        signal = _signal_decision(jdir / media["path"], duration)
        model = None
        try:
            model = _model_decision(job, jdir, index, media)
            if model is not None:
                model_requests += 1
        except Exception as exc:
            notes.append(f"第{index + 1}集语义识别不可用，已使用保守检测: {exc}")
        decision = signal if signal.get("trimmed") else (model or signal)
        decision.update({"video": index, "duration": round(duration, 3)})
        items.append(decision)
    result = {"version": 1, "review_window_seconds": TAIL_WINDOW_SECONDS,
              "model_enabled": bool(settings.zhuque.tail_task_code), "items": items, "notes": notes}
    out = jdir / "work" / "tail_analysis.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    job["artifacts"]["tail_analysis"] = "work/tail_analysis.json"
    if model_requests:
        jobstore.add_usage(job, "zhuque_tail_requests", model_requests)
    trimmed = sum(1 for item in items if item.get("trimmed"))
    suffix = "；语义模型待配置" if not settings.zhuque.tail_task_code else ""
    job["stages"]["tail_analysis"]["message"] = f"检查 {len(items)} 集，裁去 {trimmed} 个无效片尾{suffix}"
