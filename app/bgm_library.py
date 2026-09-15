"""Local BGM library backed by assets/bgm/manifest.json."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from .config import ROOT

BGM_ROOT = ROOT / "assets" / "bgm"
MANIFEST = BGM_ROOT / "manifest.json"
ALLOWED_AUDIO = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}


def _read_manifest() -> dict[str, Any]:
    if not MANIFEST.exists():
        return {"categories": [], "tracks": []}
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {"categories": [], "tracks": []}
    data.setdefault("categories", [])
    data.setdefault("tracks", [])
    return data


def _safe_track_path(rel_path: str) -> Path:
    path = (BGM_ROOT / rel_path).resolve()
    root = BGM_ROOT.resolve()
    if not str(path).startswith(str(root)) or path.suffix.lower() not in ALLOWED_AUDIO:
        raise ValueError("invalid bgm path")
    return path


def list_tracks() -> dict[str, Any]:
    data = _read_manifest()
    tracks = []
    seen_ids: set[str] = set()
    valid_categories = {
        str(category.get("id"))
        for category in data.get("categories", [])
        if isinstance(category, dict) and category.get("id")
    }
    for item in data.get("tracks", []):
        if not isinstance(item, dict):
            continue
        track_id = str(item.get("id") or "").strip()
        rel_path = str(item.get("file") or "").strip()
        category = str(item.get("category") or "").strip()
        if not track_id or track_id in seen_ids or category not in valid_categories or not rel_path:
            continue
        try:
            if not _safe_track_path(rel_path).is_file():
                continue
        except ValueError:
            continue
        seen_ids.add(track_id)
        track = dict(item)
        track["available"] = True
        track["audio_url"] = f"/api/bgm/{track_id}/audio"
        track["license_url"] = str(item.get("license_url") or data.get("license_url") or "")
        track["rights_status"] = "license_recorded"
        tracks.append(track)
    return {
        "categories": data.get("categories", []),
        "tracks": tracks,
        "license_notes": data.get("license_notes", {}),
        "last_verified": data.get("last_verified"),
    }


def get_track(track_id: str) -> dict[str, Any] | None:
    for track in list_tracks()["tracks"]:
        if str(track.get("id")) == track_id:
            return track
    return None


def track_file(track_id: str) -> Path:
    track = get_track(track_id)
    if not track or not track.get("available"):
        raise FileNotFoundError(track_id)
    return _safe_track_path(str(track["file"]))


def copy_track_to_job(track_id: str, dest_dir: Path) -> tuple[str, dict[str, Any]]:
    src = track_file(track_id)
    track = get_track(track_id) or {}
    safe_name = f"bgm_library_{track_id}{src.suffix.lower()}"
    dst = dest_dir / safe_name
    shutil.copyfile(src, dst)
    return f"input/{dst.name}", track
