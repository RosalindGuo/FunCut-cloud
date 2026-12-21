"""Conservative, locally probed video-copy eligibility for whole concat inputs.

This module never changes the edit or the job.  The caller must still run its
normal final audio mix/export, and must explicitly opt into preserving source
frame rate when the concat UI has no frame-rate control.
"""
from dataclasses import dataclass
from fractions import Fraction
import json
from pathlib import Path
import re
import subprocess

from .. import ffmpeg_util
from ..audio_options import source_audio_mode


@dataclass(frozen=True)
class ConcatCopyPlan:
    sources: tuple[Path, ...]
    durations: tuple[Fraction, ...]
    source_fps: Fraction
    with_audio: bool


_VIDEO_SIGNATURE = (
    "codec_name", "codec_tag_string", "profile", "level", "width", "height",
    "pix_fmt", "sample_aspect_ratio", "r_frame_rate", "avg_frame_rate",
    "time_base", "extradata_size", "extradata_hash", "has_b_frames",
    "field_order", "color_range", "color_space", "color_transfer",
    "color_primaries", "chroma_location", "disposition",
)
_AUDIO_SIGNATURE = (
    "codec_name", "codec_tag_string", "profile", "sample_fmt", "sample_rate",
    "channels", "channel_layout", "time_base", "extradata_size",
    "extradata_hash", "disposition",
)
_MILLISECOND = Fraction(1, 1000)


def _fraction(value) -> Fraction:
    return Fraction(str(value).replace(":", "/"))


def _near(left, right, tolerance=_MILLISECOND) -> bool:
    return abs(_fraction(left) - _fraction(right)) <= tolerance


def _probe(path: Path, *, packets: bool = False) -> dict:
    args = [ffmpeg_util.ffprobe_exe(), "-v", "error"]
    if packets:
        args += ["-select_streams", "v:0", "-show_packets", "-show_entries",
                 "packet=pts,dts,duration,flags"]
    else:
        args += ["-show_streams", "-show_format", "-show_data_hash", "sha256"]
    result = subprocess.run(
        [*args, "-of", "json", str(path)], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )
    if result.returncode:
        raise ValueError("Media is not eligible for concat copy")
    return json.loads(result.stdout)


def _has_rotation(stream: dict) -> bool:
    rotation = (stream.get("tags") or {}).get("rotate", "0")
    if _fraction(rotation) != 0:
        return True
    # A display matrix may also encode a flip, so reject it even at zero rotation.
    return any("displaymatrix" in item or "rotation" in item
               for item in stream.get("side_data_list", []))


def _video_shape(stream: dict, target: dict) -> tuple[Fraction, Fraction]:
    required = ("profile", "level", "width", "height", "pix_fmt", "time_base",
                "extradata_size", "extradata_hash", "field_order", "duration_ts")
    if any(stream.get(key) is None for key in required):
        raise ValueError("Missing video compatibility metadata")
    if (stream.get("codec_name") != "h264" or stream.get("codec_tag_string") != "avc1"
            or stream["pix_fmt"] != "yuv420p" or stream["field_order"] != "progressive"
            or _fraction(stream["width"]) != _fraction(target["w"])
            or _fraction(stream["height"]) != _fraction(target["h"])
            or _fraction(stream.get("sample_aspect_ratio")) != 1
            or _has_rotation(stream)
            or (stream.get("disposition") or {}).get("attached_pic")
            or int(stream["extradata_size"]) <= 0
            or not re.fullmatch(r"SHA256:[0-9a-fA-F]{64}", str(stream["extradata_hash"]))):
        raise ValueError("Incompatible video shape")
    fps = _fraction(stream.get("avg_frame_rate"))
    time_base = _fraction(stream["time_base"])
    if fps <= 0 or time_base <= 0 or fps != _fraction(stream.get("r_frame_rate")):
        raise ValueError("Unsupported frame rate")
    if not _near(stream.get("start_time"), 0):
        raise ValueError("Nonzero video start")
    return fps, time_base


def _packet_signature(path: Path, stream: dict, fps: Fraction, time_base: Fraction) -> int:
    """Prove a complete CFR sequence, allowing ordinary B-frame reordering."""
    packets = _probe(path, packets=True).get("packets") or []
    step = 1 / fps / time_base
    if step.denominator != 1 or not packets or "K" not in packets[0].get("flags", ""):
        raise ValueError("Unsupported packet boundaries")
    step = int(step)
    first_dts = int(packets[0]["dts"])
    pts = []
    for index, packet in enumerate(packets):
        if (int(packet["duration"]) != step
                or int(packet["dts"]) != first_dts + index * step):
            raise ValueError("Variable or discontinuous video timestamps")
        pts.append(int(packet["pts"]))
    if sorted(pts) != [index * step for index in range(len(packets))]:
        raise ValueError("Incomplete video presentation timestamps")
    if int(stream["duration_ts"]) != len(packets) * step:
        raise ValueError("Ambiguous video duration")
    return first_dts


def plan(job: dict, jdir: Path, script: dict, *, allow_source_fps: bool = False) -> ConcatCopyPlan | None:
    """Return a fresh, full-input copy plan, or None without changing the job.

    None also covers malformed metadata, failed probes and all unsupported cases;
    no media metadata or file names are exposed through exception messages.
    """
    try:
        opts = job["options"]
        media = job["media"]
        segments = script["segments"]
        target = script["target"]
        if (opts.get("mode") != "concat" or script.get("mode") != "concat"
                or not media or len(media) != len(segments)
                or any(opts.get(flag) for flag in (
                    "concat_trim_enabled", "mask_enabled", "dedupe_enabled",
                    "overlay_enabled", "text_overlay_enabled"))
                or job.get("inputs", {}).get("outro")
                or script.get("narration_audio") or script.get("narration_subtitles")):
            return None
        audio_mode = source_audio_mode(opts)
        if audio_mode not in {"original", "none"}:
            return None
        root = jdir.resolve(strict=True)
        paths = []
        durations = []
        video_signature = audio_signature = first_dts = source_fps = None
        for item, segment in zip(media, segments):
            if (segment["src"] != item["path"] or segment.get("outro")
                    or "_safe_start" in segment or "_safe_end" in segment
                    or not _near(segment["start"], 0, Fraction(1, 1000000))):
                return None
            path = (root / item["path"]).resolve(strict=True)
            if not path.is_relative_to(root) or not path.is_file() or path in paths:
                return None
            info = _probe(path)
            streams = info["streams"]
            videos = [stream for stream in streams if stream.get("codec_type") == "video"]
            audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
            if len(videos) != 1 or len(audios) > 1 or len(streams) != 1 + len(audios):
                return None
            video = videos[0]
            fmt = info["format"]
            if fmt.get("format_name") != "mov,mp4,m4a,3gp,3g2,mj2" or not _near(fmt.get("start_time"), 0):
                return None
            fps, time_base = _video_shape(video, target)
            duration = _fraction(video["duration_ts"]) * time_base
            if (duration <= 0 or not _near(fmt["duration"], duration)
                    or not _near(segment["duration"], duration)
                    or not _near(item["duration"], duration)
                    or (not allow_source_fps and fps != _fraction(target["fps"]))):
                return None
            signature = tuple(video.get(key) for key in _VIDEO_SIGNATURE)
            dts = _packet_signature(path, video, fps, time_base)
            if paths and (signature != video_signature or dts != first_dts):
                return None
            current_audio = None
            if audios:
                audio = audios[0]
                if (audio.get("codec_name") != "aac"
                        or any(audio.get(key) is None for key in _AUDIO_SIGNATURE)
                        or not _near(audio.get("start_time"), 0)
                        or not _near(audio.get("duration"), duration)
                        or int(audio["extradata_size"]) <= 0
                        or not re.fullmatch(r"SHA256:[0-9a-fA-F]{64}", str(audio["extradata_hash"]))):
                    return None
                current_audio = tuple(audio.get(key) for key in _AUDIO_SIGNATURE)
            if audio_mode == "original" and not audios:
                return None
            if paths and current_audio != audio_signature:
                return None
            paths.append(path)
            durations.append(duration)
            video_signature, audio_signature = signature, current_audio
            source_fps, first_dts = fps, dts
        if not _near(script["total_duration"], sum(_fraction(row["duration"]) for row in segments)):
            return None
        return ConcatCopyPlan(tuple(paths), tuple(durations), source_fps, audio_mode == "original")
    except (KeyError, TypeError, AttributeError, ValueError, ZeroDivisionError, OverflowError, OSError,
            subprocess.SubprocessError, json.JSONDecodeError):
        return None


def render_timeline(copy_plan: ConcatCopyPlan, jdir: Path) -> Path:
    """Copy video into the usual timeline, keeping normal intermediate audio.

    Audio is decoded independently for each source, as on the regular path, so
    each AAC priming boundary is handled before the ALAC intermediates are joined.
    Final user volume/BGM/limiting remains the caller's responsibility.
    """
    work = jdir / "work"
    work.mkdir(exist_ok=True)
    files = []
    for index, (path, duration) in enumerate(zip(copy_plan.sources, copy_plan.durations, strict=True)):
        out = work / f"copy_seg_{index:03d}.mov"
        args = ["-i", str(path), "-map", "0:v:0", "-c:v", "copy"]
        if copy_plan.with_audio:
            # Some FFmpeg releases decode AAC padding beyond the MP4 edit;
            # fit the decoded audio to the verified video duration before joining.
            samples = round(duration * 44100)
            args += ["-map", "0:a:0", "-af",
                     f"aresample=44100,apad=whole_len={samples},atrim=end_sample={samples}",
                     "-c:a", "alac", "-ar", "44100", "-ac", "2"]
        else:
            args += ["-an"]
        ffmpeg_util.run([*args, str(out)], desc="拼接片段视频直拷")
        files.append(out)
    manifest = work / "concat_copy.txt"
    manifest.write_text("".join(f"file '{path.name}'\nduration {float(duration):.6f}\n"
                                for path, duration in zip(files, copy_plan.durations, strict=True)), encoding="utf-8")
    timeline = work / "timeline.mov"
    ffmpeg_util.run(["-f", "concat", "-safe", "0", "-i", str(manifest),
                     "-c", "copy", str(timeline)], desc="视频直拷拼接")
    return timeline
