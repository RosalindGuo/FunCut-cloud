"""任务存储:storage/jobs/{id}/job.json,每个任务一个目录。

目录结构:
  storage/jobs/{id}/
    job.json      任务状态(阶段进度、产物索引)
    input/        用户上传的视频与 BGM
    work/         中间产物(wav、片段、脚本 JSON、SRT)
    output/       final.mp4
"""
import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

from .config import settings

_lock = threading.Lock()

STAGE_ORDER = ["probe", "tail_analysis", "audio_prep", "separate", "highlights", "beats",
               "subtitles", "safety_audit", "plot_analysis", "narration_script", "tts",
               "script", "render"]

STAGE_LABELS = {
    "probe": "素材探测",
    "tail_analysis": "片尾检测",
    "audio_prep": "音频提取",
    "separate": "人声分离",
    "highlights": "高光识别",
    "beats": "节拍检测",
    "subtitles": "字幕识别",
    "safety_audit": "发布安全审核",
    "plot_analysis": "剧情理解",
    "narration_script": "解说文案生成",
    "tts": "配音生成",
    "script": "剪辑脚本生成",
    "render": "渲染合成",
}


INTERRUPTED_MESSAGE = "服务重启导致任务中断，请重新提交任务"


def _stage_labels_for_options(options: dict) -> dict:
    labels = dict(STAGE_LABELS)
    if options.get("mode") == "narration":
        labels["plot_analysis"] = "剧情理解分析"
    return labels


def job_dir(job_id: str) -> Path:
    return settings.jobs_root / job_id


def _job_file(job_id: str) -> Path:
    return job_dir(job_id) / "job.json"


def create_job(options: dict) -> dict:
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    job_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    jdir = job_dir(job_id)
    for sub in ("input", "work", "output"):
        (jdir / sub).mkdir(parents=True, exist_ok=True)
    labels = _stage_labels_for_options(options)
    job = {
        "id": job_id,
        "created_at": now,
        "started_at": "",
        "finished_at": "",
        "duration_seconds": 0,
        "status": "queued",  # queued / running / done / failed
        "error": "",
        "user_error": "",
        "options": options,
        "stages": {
            name: {
                "label": labels[name],
                "status": "pending",
                "message": "",
                "progress": 0,
                "started_at": "",
                "finished_at": "",
                "duration_seconds": 0,
            }
            for name in STAGE_ORDER
        },
        "inputs": {"videos": [], "bgm": ""},
        "media": [],       # probe 结果
        "artifacts": {},   # 相对 job 目录的产物路径
        "usage": {},
    }
    save(job)
    return job


def clone_failed_job(source: dict) -> dict:
    """Create a clean retry job while reusing the failed job's uploaded inputs."""
    if source.get("status") != "failed":
        raise ValueError("只有失败任务可以从草稿重新生成")

    source_id = str(source.get("id") or "").strip()
    source_dir = job_dir(source_id)
    source_input = source_dir / "input"
    if not source_id or not source_input.is_dir():
        raise FileNotFoundError("原任务素材已被清理，请重新上传")

    input_files = [path for path in source_input.rglob("*") if path.is_file()]
    if not input_files:
        raise FileNotFoundError("原任务素材已被清理，请重新上传")

    cloned = create_job(dict(source.get("options") or {}))
    cloned_dir = job_dir(cloned["id"])
    try:
        for source_file in input_files:
            relative = source_file.relative_to(source_input)
            target = cloned_dir / "input" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(source_file, target)
            except OSError:
                shutil.copy2(source_file, target)

        cloned["inputs"] = json.loads(json.dumps(source.get("inputs") or {}))
        bgm_source = (source.get("artifacts") or {}).get("bgm_source")
        if bgm_source:
            cloned["artifacts"]["bgm_source"] = json.loads(json.dumps(bgm_source))
        reusable = {
            "probe": ("outro_info",),
            "audio_prep": ("analysis_audio", "bgm_wav", "bgm_duration"),
            "separate": ("vocals",),
            "subtitles": ("subtitles",),
            "safety_audit": ("safety_audit",),
        }
        cloned["reused_stages"] = []
        def copy_artifact(value):
            if isinstance(value, dict):
                return {k: copy_artifact(v) for k, v in value.items()}
            if isinstance(value, list):
                return [copy_artifact(v) for v in value]
            if isinstance(value, str) and value.startswith("work/"):
                src = (source_dir / value).resolve()
                if not src.is_relative_to((source_dir / "work").resolve()) or not src.is_file():
                    raise FileNotFoundError(value)
                dst = cloned_dir / value
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            return value
        for stage, keys in reusable.items():
            if (source.get("stages", {}).get(stage) or {}).get("status") != "done":
                continue
            if stage == "probe" and not source.get("media"):
                continue
            if stage in ("subtitles", "safety_audit", "separate") and not all(k in source.get("artifacts", {}) for k in keys):
                continue
            try:
                cached = {k: copy_artifact(source["artifacts"][k]) for k in keys if k in source.get("artifacts", {})}
            except (FileNotFoundError, OSError):
                continue
            cloned["artifacts"].update(cached)
            if stage == "probe":
                cloned["media"] = json.loads(json.dumps(source["media"]))
            cloned["reused_stages"].append(stage)
        cloned["draft_source_job_id"] = source_id
        save(cloned)
        return cloned
    except Exception:
        shutil.rmtree(cloned_dir, ignore_errors=True)
        raise


def save(job: dict) -> None:
    with _lock:
        _job_file(job["id"]).write_text(
            json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def load(job_id: str) -> dict | None:
    f = _job_file(job_id)
    if not f.exists():
        return None
    with _lock:
        return json.loads(f.read_text(encoding="utf-8"))


def list_jobs(allowed_ids: set[str] | None = None) -> list[dict]:
    jobs = []
    if not settings.jobs_root.exists():
        return jobs
    for d in sorted(settings.jobs_root.iterdir(), reverse=True):
        if allowed_ids is not None and d.name not in allowed_ids:
            continue
        f = d / "job.json"
        if f.exists():
            try:
                job = json.loads(f.read_text(encoding="utf-8"))
                jobs.append({
                    "id": job["id"], "created_at": job["created_at"],
                    "status": job["status"], "error": job.get("error", ""),
                    "user_error": job.get("user_error", ""),
                    "duration_seconds": job.get("duration_seconds", 0),
                    "options": job.get("options", {}),
                    "billing": job.get("billing", {}),
                })
            except (json.JSONDecodeError, KeyError):
                continue
    return jobs


def list_admin_jobs(owner_map: dict[str, dict] | None = None) -> list[dict]:
    owner_map = owner_map or {}
    jobs = []
    if not settings.jobs_root.exists():
        return jobs
    for d in sorted(settings.jobs_root.iterdir(), reverse=True):
        f = d / "job.json"
        if not f.exists():
            continue
        try:
            job = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, KeyError):
            continue
        options = job.get("options", {})
        owner = owner_map.get(job.get("id", ""))
        jobs.append({
            "id": job.get("id", d.name),
            "created_at": job.get("created_at", ""),
            "status": job.get("status", ""),
            "error": job.get("error", ""),
            "user_error": job.get("user_error", ""),
            "duration_seconds": job.get("duration_seconds", 0),
            "usage": job.get("usage", {}),
            "mode": options.get("mode", ""),
            "target_duration": options.get("target_duration", ""),
            "orientation": options.get("orientation", ""),
            "owner_email": owner["email"] if owner else "",
            "owner_user_id": owner["user_id"] if owner else None,
            "has_output": bool(job.get("artifacts", {}).get("final")),
        })
    return jobs


def admin_summary(jobs: list[dict]) -> dict:
    total = len(jobs)
    done = sum(1 for job in jobs if job.get("status") == "done")
    failed = sum(1 for job in jobs if job.get("status") == "failed")
    running = sum(1 for job in jobs if job.get("status") in {"queued", "running"})
    return {"total_jobs": total, "done_jobs": done, "failed_jobs": failed, "active_jobs": running}


def mark_interrupted_jobs() -> int:
    if not settings.jobs_root.exists():
        return 0
    count = 0
    for d in settings.jobs_root.iterdir():
        f = d / "job.json"
        if not f.exists():
            continue
        try:
            job = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if job.get("status") != "running":
            continue
        job["status"] = "failed"
        job["error"] = INTERRUPTED_MESSAGE
        job["user_error"] = INTERRUPTED_MESSAGE
        job["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        for stage in job.get("stages", {}).values():
            if stage.get("status") == "running":
                stage["status"] = "failed"
                stage["message"] = INTERRUPTED_MESSAGE
                stage["finished_at"] = job["finished_at"]
        save(job)
        count += 1
    return count


def set_stage(job: dict, stage: str, status: str, message: str = "", progress: int | None = None) -> None:
    entry = job["stages"][stage]
    now_ts = time.time()
    now_text = time.strftime("%Y-%m-%d %H:%M:%S")
    entry["status"] = status
    entry["message"] = message
    if status == "running" and not entry.get("started_at"):
        entry["started_at"] = now_text
        entry["_started_ts"] = now_ts
    if status in {"done", "failed", "skipped"}:
        entry["finished_at"] = now_text
        started_ts = entry.get("_started_ts")
        if started_ts:
            entry["duration_seconds"] = round(max(0.0, now_ts - float(started_ts)), 2)
        elif status == "skipped":
            entry["duration_seconds"] = 0
    if progress is not None:
        entry["progress"] = progress
    if status == "done":
        entry["progress"] = 100
    save(job)


def finish_job(job: dict, status: str = "done") -> None:
    job["status"] = status
    job["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    started_at = job.get("started_at")
    if started_at:
        try:
            start = time.mktime(time.strptime(started_at, "%Y-%m-%d %H:%M:%S"))
            job["duration_seconds"] = round(max(0.0, time.time() - start), 2)
        except ValueError:
            pass
    save(job)


def add_usage(job: dict, key: str, amount: float | int) -> None:
    usage = job.setdefault("usage", {})
    usage[key] = round(float(usage.get(key, 0)) + float(amount), 3)
    save(job)
