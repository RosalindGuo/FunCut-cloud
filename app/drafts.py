"""Read failed-job settings and reuse selected original inputs on a new submission."""

import json
import math
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException

from . import auth, ffmpeg_util, jobstore


ATTACHMENTS = ("bgm", "outro", "dedupe_overlay")


@dataclass(frozen=True)
class SavedInput:
    path: Path
    filename: str

    @property
    def size(self) -> int:
        return self.path.stat().st_size


def failed_source(job_id: str, user: auth.CurrentUser) -> dict:
    if not re.fullmatch(r"\d{8}-\d{6}-[a-f0-9]{6}", job_id):
        raise HTTPException(404, "任务不存在")
    if job_id not in auth.list_owned_job_ids(user):
        raise HTTPException(404, "任务不存在")
    job = jobstore.load(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    if job.get("status") != "failed":
        raise HTTPException(400, "只有失败任务可以恢复草稿")
    return job


def _relative_input(job: dict, kind: str, index: int) -> str:
    inputs = job.get("inputs") or {}
    if kind == "videos":
        videos = inputs.get("videos") or []
        return videos[index] if 0 <= index < len(videos) else ""
    if kind in ATTACHMENTS and index == 0:
        return inputs.get(kind) or ""
    return ""


def original_input(job: dict, kind: str, index: int = 0) -> SavedInput:
    relative = _relative_input(job, kind, index)
    directory = jobstore.job_dir(job["id"]).resolve()
    path = (directory / relative).resolve()
    if not relative or not path.is_relative_to(directory / "input") or not path.is_file():
        raise HTTPException(410, "原素材已不可用，请重新上传")
    prefixes = {"videos": r"v\d+_", "bgm": "bgm_", "outro": "outro_", "dedupe_overlay": "dedupe_"}
    filename = re.sub(r"^" + prefixes[kind], "", path.name) or path.name
    return SavedInput(path, filename)


def describe(job: dict) -> dict:
    options = dict(job.get("options") or {})
    options["task_name"] = jobstore.display_name(job)
    inputs = job.get("inputs") or {}
    bgm_info = (job.get("artifacts") or {}).get("bgm_source") or {}
    options.setdefault("bgm_source", bgm_info.get("type") or ("upload" if inputs.get("bgm") else "none"))
    if not options.get("bgm_library_id") and options["bgm_source"] == "library":
        options["bgm_library_id"] = bgm_info.get("id") or ""
    cached = {media.get("path"): media for media in (job.get("media") or [])}

    def describe_file(kind: str, index: int) -> dict:
        relative = _relative_input(job, kind, index)
        try:
            asset = original_input(job, kind, index)
            size = asset.size
        except (HTTPException, OSError):
            return {"index": index, "name": Path(relative).name, "available": False, "size": 0}
        info = {"index": index, "name": asset.filename, "available": True, "size": size}
        if kind == "videos":
            media = cached.get(relative, {})
            try:
                if not media.get("duration") or not media.get("width") or not media.get("height"):
                    media = ffmpeg_util.probe(asset.path)
                duration = float(media["duration"])
                if math.isfinite(duration) and duration > 0 and media["width"] and media["height"]:
                    info.update(duration=duration, width=media["width"], height=media["height"])
            except (OSError, ValueError, KeyError, ffmpeg_util.FFmpegError):
                pass
        return info

    return {
        "id": job["id"],
        "options": options,
        "videos": [describe_file("videos", index) for index in range(len(inputs.get("videos") or []))],
        "attachments": {kind: describe_file(kind, 0) for kind in ATTACHMENTS if inputs.get(kind)},
        "bgm_title": bgm_info.get("title") or bgm_info.get("name") or "",
    }


def selected_inputs(job: dict, manifest: str, uploads: list, max_videos: int) -> tuple[list, dict]:
    try:
        choices = json.loads(manifest)
        order = choices["videos"]
        if (not isinstance(order, list) or len(order) > max_videos
                or any(index is not None and (type(index) is not int or index < 0) for index in order)
                or order.count(None) != len(uploads) or set(choices) - {"videos", *ATTACHMENTS}
                or any(type(choices.get(kind, False)) is not bool for kind in ATTACHMENTS)):
            raise ValueError
        saved_indices = [index for index in order if index is not None]
        if len(saved_indices) != len(set(saved_indices)):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "草稿素材列表无效，请重新恢复草稿") from None

    uploaded = iter(uploads)
    videos = [next(uploaded) if index is None else original_input(job, "videos", index) for index in order]
    attachments = {kind: original_input(job, kind) for kind in ATTACHMENTS if choices.get(kind)}
    return videos, attachments


def copy_input(media, destination: Path) -> None:
    if isinstance(media, SavedInput):
        shutil.copyfile(media.path, destination)
    else:
        with destination.open("wb") as output:
            shutil.copyfileobj(media.file, output)
