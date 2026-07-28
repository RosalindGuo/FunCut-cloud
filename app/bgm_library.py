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
    for item in data.get("tracks", []):
        if not isinstance(item, dict):
            continue
        rel_path = str(item.get("file") or "").strip()
        available = False
        if rel_path:
            try:
                available = _safe_track_path(rel_path).is_file()
            except ValueError:
                available = False
        track = dict(item)
        track["available"] = available
        if available:
            track["audio_url"] = f"/api/bgm/{track.get('id')}/audio"
        tracks.append(track)
    return {
        "categories": data.get("categories", []),
        "tracks": tracks,
        "license_notes": data.get("license_notes", {}),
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
