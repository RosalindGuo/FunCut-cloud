"""Join prepared concat clips and encode their complete visual timeline once."""
import math
import os
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

from .. import ffmpeg_util, jobstore
from ..audio_options import source_audio_mode

MAX_CONCAT_SEGMENTS = 32


class ConcatRenderUnsupported(ValueError):
    pass


def fallback_reason(job: dict, script: dict) -> str | None:
    options = job["options"]
    if (script.get("mode") or options.get("mode")) != "concat":
        return "仅拼接模式使用单次视频编码"
    if len(script.get("segments") or []) > MAX_CONCAT_SEGMENTS:
        return f"拼接片段超过 {MAX_CONCAT_SEGMENTS} 路，使用串行渲染以控制解码内存"
    if script.get("narration_subtitles"):
        return "全片字幕使用通用渲染以保持时间轴位置"
    if options.get("text_overlay_enabled"):
        return "全片文字叠加使用通用渲染以保持时间轴位置"
    if options.get("overlay_enabled") and job.get("inputs", {}).get("dedupe_overlay"):
        return "全片图片或视频叠加使用通用渲染以保持连续播放"
    if options.get("mask_enabled") and not options.get("dedupe_enabled"):
        return "仅字幕遮罩使用通用逐段渲染，减少多路滤镜开销"
    return None


def can_render(job: dict, script: dict) -> bool:
    return fallback_reason(job, script) is None


def run_timeline(
    job: dict,
    jdir: Path,
    script: dict,
    *,
    x264_args: Callable[[], list[str]],
    mask_filter: Callable[[dict, str], str],
    dedupe_filters: Callable[[dict, dict], list[str]],
    intermediate_audio: Sequence[str],
) -> Path:
    reason = fallback_reason(job, script)
    if reason:
        raise ConcatRenderUnsupported(reason)
    segments = script["segments"]
    if not segments:
        raise ValueError("拼接时间轴没有可用片段")
    for segment in segments:
        start = float(segment["start"])
        duration = float(segment["duration"])
        if not math.isfinite(start) or start < 0 or not math.isfinite(duration) or duration <= 0:
            raise ValueError("拼接片段的起点和时长无效")

    options = job["options"]
    target = script["target"]
    width, height, fps = target["w"], target["h"], target["fps"]
    scale = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,fps={fps},setsar=1"
    )
    vocals = job["artifacts"].get("vocals") or {}
    source_vocals = {
        media["path"]: vocals[str(index)]
        for index, media in enumerate(job["media"])
        if vocals.get(str(index))
    }
    source_has_audio = {media["path"]: media["has_audio"] for media in job["media"]}
    audio_mode = source_audio_mode({**options, "mode": script.get("mode")})
    if audio_mode == "vocals" and any(
        has_audio and not source_vocals.get(source)
        for source, has_audio in source_has_audio.items()
    ):
        raise RuntimeError("仅保留人声需要先完成人声分离，请重新生成任务")
    with_audio = audio_mode != "none"
    work = jdir / "work"
    work.mkdir(parents=True, exist_ok=True)
    encoder_args = x264_args()
    limited_threads = any(
        value == "-threads" and index + 1 < len(encoder_args) and encoder_args[index + 1] == "1"
        for index, value in enumerate(encoder_args)
    )
    filter_threads = 1 if limited_threads else min(4, os.cpu_count() or 1)
    args = ["-filter_complex_threads", str(filter_threads)]
    graph = []
    video_inputs = []
    audio_inputs = []
    next_input = 0
    total = len(segments)
    elapsed = 0.0
    previous_frame = 0

    for index, segment in enumerate(segments):
        is_outro = bool(segment.get("outro"))
        start, duration = str(segment["start"]), str(segment["duration"])
        elapsed += float(segment["duration"])
        end_frame = round(elapsed * float(fps))
        frames = end_frame - previous_frame
        previous_frame = end_frame
        if frames <= 0:
            raise ConcatRenderUnsupported("拼接片段短于目标帧间隔，使用通用渲染保留片段")
        video_input = next_input
        args.extend(["-threads", "1", "-ss", start, "-t", duration, "-i", str(jdir / segment["src"])])
        next_input += 1
        clip_audio = "original" if is_outro else audio_mode
        has_audio = source_has_audio.get(segment["src"], False)
        if is_outro:
            has_audio = bool((job["artifacts"].get("outro_info") or {}).get("has_audio"))
        audio_input = None
        if with_audio:
            if clip_audio == "vocals" and source_vocals.get(segment["src"]):
                args.extend(["-threads", "1", "-ss", start, "-t", duration,
                             "-i", str(jdir / source_vocals[segment["src"]])])
                audio_input = next_input
                next_input += 1
            elif clip_audio == "original" and has_audio:
                audio_input = video_input
            else:
                args.extend(["-f", "lavfi", "-t", duration, "-i", "anullsrc=r=44100:cl=stereo"])
                audio_input = next_input
                next_input += 1

        # Concat requires each input to start at zero. Keep every source trim
        # from the prepared script, including safety fragments and the outro.
        clip_filter = (
            f"{scale},tpad=stop_mode=clone:stop_duration={1 / float(fps):.9f},"
            f"trim=end_frame={frames},setpts=N/({fps}*TB)"
        )
        if options.get("mask_enabled") and not is_outro:
            masked = mask_filter(options, clip_filter).replace("[0:v]", f"[{video_input}:v]")
            for label in ("a", "b", "m", "masked"):
                masked = masked.replace(f"[{label}]", f"[clip{index}_{label}]")
            graph.append(masked.replace("[out]", f"[v{index}]"))
        else:
            graph.append(f"[{video_input}:v]{clip_filter}[v{index}]")
        video_inputs.append(f"[v{index}]")
        if with_audio:
            graph.append(
                f"[{audio_input}:a]aresample=44100,"
                f"aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
                f"apad,atrim=duration={duration},asetpts=N/SR/TB[a{index}]"
            )
            audio_inputs.append(f"[a{index}]")

    graph.append(f"{''.join(video_inputs)}concat=n={total}:v=1:a=0[joined_v]")
    if with_audio:
        graph.append(f"{''.join(audio_inputs)}concat=n={total}:v=0:a=1[joined_a]")
    visual_filters = dedupe_filters(options, target) if options.get("dedupe_enabled") else []
    graph.append(f"[joined_v]{','.join(visual_filters) if visual_filters else 'null'}[outv]")
    args.extend(["-filter_complex", ";".join(graph), "-map", "[outv]"])
    if with_audio:
        args.extend(["-map", "[joined_a]", *intermediate_audio])
    else:
        args.append("-an")
    timeline = work / "timeline_concat.mov"
    args.extend([*encoder_args, "-t", f"{float(script['total_duration']):.3f}", str(timeline)])
    command = [ffmpeg_util.ffmpeg_exe(), "-y", "-hide_banner", *args]
    if os.name == "nt" and len(subprocess.list2cmdline(command)) > 30_000:
        raise ConcatRenderUnsupported("拼接滤镜命令超过 Windows 长度限制，使用串行渲染")
    job["stages"]["render"]["message"] = "合并处理拼接规格、片段裁剪与去重"
    job["stages"]["render"]["progress"] = 10
    jobstore.save(job)
    ffmpeg_util.run(args, desc="拼接时间轴单次视频编码")
    job["stages"]["render"]["progress"] = 85
    jobstore.save(job)
    return timeline
