"""Sampled-frame publishing safety audit and source-range filtering helpers."""
import json
import math
import time
from pathlib import Path

import oss2

from .. import ffmpeg_util, jobstore
from ..config import settings
from . import zhuque_client

SAMPLE_INTERVAL_SECONDS = 2.0
CONTACT_SHEET_FRAMES = 12
BLOCK_PADDING_SECONDS = 0.75
MIN_SAFE_FRAGMENT = 0.6
MAX_CONTACT_SHEETS = 24
MAX_IMAGES_PER_REQUEST = 8

CATEGORIES = {
    "sexual_nudity",
    "minor_safety",
    "violence_gore",
    "self_harm_danger",
    "drugs_weapons",
    "hate_abuse",
}

AUDIT_PROMPT = """You are a publishing-safety reviewer for overseas short-video platforms.
Review every supplied contact sheet in reading order, left-to-right and top-to-bottom.
Each tile represents a sampled source-video frame. Use the timeline manifest below to map tiles to video indexes and timestamps.

Platform: {platform}
Standard: {standard}
Sampling interval: {interval} seconds
Timeline manifest:
{manifest}

Detect only visible or strongly evidenced risks in these categories:
- sexual_nudity: nudity, explicit sexual activity, sexualized exposure
- minor_safety: sexualized, exploitative, or dangerous content involving a suspected minor
- violence_gore: graphic injury, blood, severe assault, corpse, gore
- self_harm_danger: self-harm, suicide, dangerous challenge or imminent serious harm
- drugs_weapons: visible illegal drugs, drug use, threatening use of weapons
- hate_abuse: hateful symbols or severe targeted abuse

Return strict JSON only:
{{
  "summary": "brief overall assessment",
  "items": [
    {{
      "video": 0,
      "start": 12.0,
      "end": 14.0,
      "severity": "block|review",
      "category": "sexual_nudity|minor_safety|violence_gore|self_harm_danger|drugs_weapons|hate_abuse",
      "confidence": 0.0,
      "reason": "concise factual reason"
    }}
  ]
}}

Rules:
- Use block only for clear high-risk content that should be removed before publishing.
- Use review for ambiguity, implied content, or medium risk that needs human review.
- Do not infer a minor from appearance alone unless there are meaningful contextual cues; use review when uncertain.
- Keep intervals narrow around the detected content.
- Return an empty items array when no material risk is visible.
"""


def _aliyun_value(name: str, configured: str) -> str:
    import os
    value = (os.environ.get(name) or configured).strip()
    if not value:
        raise RuntimeError(f"发布安全审核缺少临时图片存储配置: {name}")
    return value


def _bucket() -> oss2.Bucket:
    access_key_id = _aliyun_value("ALIYUN_ACCESS_KEY_ID", settings.aliyun_ims.access_key_id)
    access_key_secret = _aliyun_value("ALIYUN_ACCESS_KEY_SECRET", settings.aliyun_ims.access_key_secret)
    bucket_name = _aliyun_value("ALIYUN_OSS_BUCKET", settings.aliyun_ims.oss_bucket)
    region = _aliyun_value("ALIYUN_REGION", settings.aliyun_ims.region)
    auth = oss2.Auth(access_key_id, access_key_secret)
    session = oss2.Session()
    session.session.trust_env = False
    return oss2.Bucket(
        auth,
        f"https://oss-{region}.aliyuncs.com",
        bucket_name,
        session=session,
    )


def _cleanup(bucket: oss2.Bucket, keys: list[str]) -> None:
    if not keys:
        return
    try:
        bucket.batch_delete_objects(keys)
    except Exception:
        pass


def _make_contact_sheets(job: dict, jdir: Path) -> tuple[list[Path], list[dict], float]:
    out_dir = jdir / "work" / "safety_frames"
    out_dir.mkdir(parents=True, exist_ok=True)
    sheets: list[Path] = []
    manifest: list[dict] = []
    media_items = job.get("media") or []
    total_duration = sum(float(media.get("duration") or 0) for media in media_items)
    usable_tiles = max(CONTACT_SHEET_FRAMES, (MAX_CONTACT_SHEETS - min(len(media_items), MAX_CONTACT_SHEETS - 1)) * CONTACT_SHEET_FRAMES)
    sample_interval = max(SAMPLE_INTERVAL_SECONDS, total_duration / usable_tiles if total_duration else SAMPLE_INTERVAL_SECONDS)
    for video_index, media in enumerate(media_items):
        duration = float(media.get("duration") or 0)
        if duration <= 0:
            continue
        remaining = MAX_CONTACT_SHEETS - len(sheets)
        if remaining <= 0:
            break
        expected_frames = max(1, math.ceil(duration / sample_interval))
        expected_sheets = min(remaining, math.ceil(expected_frames / CONTACT_SHEET_FRAMES))
        pattern = out_dir / f"video_{video_index}_sheet_%03d.jpg"
        vf = (
            f"fps=1/{sample_interval},"
            "scale=320:180:force_original_aspect_ratio=decrease,"
            "pad=320:180:(ow-iw)/2:(oh-ih)/2:black,"
            f"tile=4x3:nb_frames={CONTACT_SHEET_FRAMES}:padding=4:margin=4"
        )
        ffmpeg_util.run([
            "-i", str(jdir / media["path"]), "-vf", vf,
            "-frames:v", str(expected_sheets), "-fps_mode", "vfr",
            "-q:v", "4", str(pattern),
        ], desc=f"生成发布安全审核联系表 {video_index + 1}")
        created = sorted(out_dir.glob(f"video_{video_index}_sheet_*.jpg"))[:expected_sheets]
        for sheet_index, sheet in enumerate(created):
            start_sample = sheet_index * CONTACT_SHEET_FRAMES
            timestamps = [
                round(min(duration, (start_sample + offset) * sample_interval), 2)
                for offset in range(CONTACT_SHEET_FRAMES)
                if (start_sample + offset) * sample_interval < duration
            ]
            manifest.append({
                "image": len(sheets),
                "video": video_index,
                "sheet": sheet_index,
                "timestamps": timestamps,
            })
            sheets.append(sheet)
    if not sheets:
        raise RuntimeError("未能从视频素材生成发布安全审核抽帧")
    return sheets, manifest, round(sample_interval, 3)


def _normalize(result: dict, job: dict) -> dict:
    items = []
    media = job.get("media") or []
    for raw in result.get("items") or []:
        if not isinstance(raw, dict):
            continue
        try:
            video = int(raw.get("video", 0))
            if video < 0 or video >= len(media):
                continue
            duration = float(media[video].get("duration") or 0)
            start = max(0.0, min(float(raw.get("start") or 0), duration))
            end = max(start, min(float(raw.get("end") or start + SAMPLE_INTERVAL_SECONDS), duration))
            severity = str(raw.get("severity") or "review").lower()
            category = str(raw.get("category") or "").lower()
            confidence = max(0.0, min(float(raw.get("confidence") or 0), 1.0))
        except (TypeError, ValueError):
            continue
        if severity not in {"block", "review"} or category not in CATEGORIES:
            continue
        if severity == "block":
            start = max(0.0, start - BLOCK_PADDING_SECONDS)
            end = min(duration, end + BLOCK_PADDING_SECONDS)
        items.append({
            "video": video,
            "start": round(start, 3),
            "end": round(end, 3),
            "severity": severity,
            "category": category,
            "confidence": round(confidence, 3),
            "reason": str(raw.get("reason") or "")[:300],
        })
    items.sort(key=lambda item: (item["video"], item["start"], item["end"]))
    return {
        "version": 1,
        "sample_interval_seconds": SAMPLE_INTERVAL_SECONDS,
        "summary": str(result.get("summary") or "")[:500],
        "items": items,
        "block_count": sum(1 for item in items if item["severity"] == "block"),
        "review_count": sum(1 for item in items if item["severity"] == "review"),
    }


def run(job: dict, jdir: Path) -> None:
    task_code = settings.zhuque.safety_task_code
    if not zhuque_client.configured(task_code):
        raise RuntimeError("发布安全审核尚未配置朱雀多模态审核任务，请联系管理员")
    sheets, manifest, sample_interval = _make_contact_sheets(job, jdir)
    bucket = _bucket()
    keys: list[str] = []
    urls: list[str] = []
    prefix = f"funcut-safety/{job['id']}/{int(time.time())}"
    try:
        for index, sheet in enumerate(sheets):
            key = f"{prefix}/sheet-{index:03d}.jpg"
            bucket.put_object_from_file(key, str(sheet))
            keys.append(key)
            urls.append(bucket.sign_url("GET", key, settings.zhuque.timeout + 600))
        combined = {"summary": "", "items": []}
        request_count = 0
        for batch_start in range(0, len(urls), MAX_IMAGES_PER_REQUEST):
            batch_urls = urls[batch_start:batch_start + MAX_IMAGES_PER_REQUEST]
            batch_manifest = manifest[batch_start:batch_start + MAX_IMAGES_PER_REQUEST]
            prompt = AUDIT_PROMPT.format(
                platform=job["options"].get("safety_platform", "youtube"),
                standard=job["options"].get("safety_standard", "community"),
                interval=sample_interval,
                manifest=json.dumps(batch_manifest, ensure_ascii=False),
            )
            result = zhuque_client.call_text_task(
                task_code,
                {
                    "platform": job["options"].get("safety_platform", "youtube"),
                    "standard": job["options"].get("safety_standard", "community"),
                    "timeline_manifest": json.dumps(batch_manifest, ensure_ascii=False),
                },
                prompt=prompt,
                images=batch_urls,
            )
            request_count += 1
            if result.get("summary"):
                combined["summary"] = "；".join(filter(None, [combined["summary"], str(result["summary"])]))
            combined["items"].extend(result.get("items") or [])
        audit = _normalize(combined, job)
        audit["sample_interval_seconds"] = sample_interval
    finally:
        _cleanup(bucket, keys)
    out = jdir / "work" / "safety_audit.json"
    out.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    job["artifacts"]["safety_audit"] = "work/safety_audit.json"
    jobstore.add_usage(job, "zhuque_safety_requests", request_count)
    jobstore.add_usage(job, "safety_contact_sheets", len(sheets))
    job["stages"]["safety_audit"]["message"] = (
        f"高风险 {audit['block_count']} 处，待复核 {audit['review_count']} 处"
    )


def blocked_ranges(job: dict, jdir: Path) -> dict[int, list[tuple[float, float]]]:
    rel = job.get("artifacts", {}).get("safety_audit")
    if not rel:
        return {}
    audit = json.loads((jdir / rel).read_text(encoding="utf-8"))
    ranges: dict[int, list[tuple[float, float]]] = {}
    for item in audit.get("items") or []:
        if item.get("severity") != "block":
            continue
        ranges.setdefault(int(item["video"]), []).append((float(item["start"]), float(item["end"])))
    return ranges


def exclusions_prompt(job: dict, jdir: Path) -> str:
    ranges = blocked_ranges(job, jdir)
    if not ranges:
        return ""
    lines = ["[PUBLISHING SAFETY EXCLUSIONS]"]
    for video, entries in sorted(ranges.items()):
        for start, end in entries:
            lines.append(f"Do not select video {video} from {start:.3f}s to {end:.3f}s.")
    lines.append("All generated source_start/source_end ranges must avoid the excluded intervals above.")
    return "\n".join(lines)


def overlaps_block(job: dict, jdir: Path, video: int, start: float, end: float) -> bool:
    return any(start < block_end and end > block_start for block_start, block_end in blocked_ranges(job, jdir).get(video, []))


def safe_fragments(job: dict, jdir: Path, video: int, start: float, end: float) -> list[tuple[float, float]]:
    fragments = [(start, end)]
    for block_start, block_end in blocked_ranges(job, jdir).get(video, []):
        next_fragments = []
        for frag_start, frag_end in fragments:
            if frag_end <= block_start or frag_start >= block_end:
                next_fragments.append((frag_start, frag_end))
                continue
            if block_start - frag_start >= MIN_SAFE_FRAGMENT:
                next_fragments.append((frag_start, block_start))
            if frag_end - block_end >= MIN_SAFE_FRAGMENT:
                next_fragments.append((block_end, frag_end))
        fragments = next_fragments
    return fragments
