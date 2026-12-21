"""阶段 7:渲染合成 —— 按剪辑脚本 JSON 产出成品。

拼接模式优先直拷兼容原片，否则合并时间轴滤镜后单次编码。
其他模式:逐段裁剪编码(统一分辨率/帧率,可选字幕遮罩)→ concat 拼接
→ 混入 BGM(循环+淡出+音量)→ output/final.mp4

全程 libx264 软件编码(本机硬件编码会崩溃,见项目 README)。
"""
import json
import os
import re
from pathlib import Path

from .. import ffmpeg_util, jobstore
from ..audio_options import source_audio_mode

def _x264_args() -> list[str]:
    if os.environ.get("CLIPFLOW_RENDER_PROFILE", "").strip().lower() in {"railway", "cloud", "low_resource"} or os.environ.get("RAILWAY_ENVIRONMENT"):
        return [
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "26",
            "-threads", "1",
            "-x264-params", "threads=1",
            "-pix_fmt", "yuv420p",
        ]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"]


def _mask_filter(opts: dict, scale: str) -> str:
    """构造字幕遮罩滤镜链。

    遮罩百分比坐标作用在【源画面】坐标系(与前端框选预览一致),
    用 iw/ih 表达式自适应任意源分辨率,遮完再统一 scale/pad。
    """
    fx = max(0.0, min(float(opts.get("mask_x", 10)) / 100, 1.0))
    fy = max(0.0, min(float(opts.get("mask_y", 78)) / 100, 1.0))
    fw = max(0.005, min(float(opts.get("mask_w", 80)) / 100, 1.0 - fx))
    fh = max(0.005, min(float(opts.get("mask_h", 14)) / 100, 1.0 - fy))
    # 模糊半径自适应遮罩区尺寸(ffmpeg 要求半径 < 区域边长的一半)
    blur = ("boxblur=luma_radius='min(min(h,w)/5,20)':luma_power=2"
            ":chroma_radius='min(min(cw,ch)/5,10)':chroma_power=2")
    return (
        f"[0:v]split[a][b];"
        f"[b]crop=w=floor(iw*{fw}/2)*2:h=floor(ih*{fh}/2)*2"
        f":x=floor(iw*{fx}):y=floor(ih*{fy}),{blur}[m];"
        f"[a][m]overlay=x=floor(main_w*{fx}):y=floor(main_h*{fy})[masked];"
        f"[masked]{scale}[out]"
    )


AAC = ["-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2"]
INTERMEDIATE_AUDIO = ["-c:a", "alac", "-ar", "44100", "-ac", "2"]
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def _esc_filter_text(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
        .replace("\n", " ")
    )


def _ass_time(value: str) -> str:
    h, m, rest = value.replace(",", ".").split(":")
    sec, ms = rest.split(".")
    centis = int(round(int(ms[:3].ljust(3, "0")) / 10))
    return f"{int(h)}:{int(m):02d}:{int(sec):02d}.{centis:02d}"


def _srt_seconds(value: str) -> float:
    h, m, rest = value.replace(",", ".").split(":")
    sec, ms = rest.split(".")
    return int(h) * 3600 + int(m) * 60 + int(sec) + int(ms[:3].ljust(3, "0")) / 1000


def _ass_seconds(seconds: float) -> str:
    centis_total = max(0, int(round(seconds * 100)))
    h, rem = divmod(centis_total, 360_000)
    m, rem = divmod(rem, 6_000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1_000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _ass_text(text: str) -> str:
    escaped = text.replace("{", r"\{").replace("}", r"\}")
    return escaped.replace("\n", r"\N")


def _caption_profile(size: str, target: dict) -> dict:
    height_scale = float(target["h"]) / 1920
    profiles = {
        "small": {"font_base": 58, "max_chars": 28},
        "medium": {"font_base": 68, "max_chars": 22},
        "large": {"font_base": 78, "max_chars": 18},
    }
    profile = profiles.get(size, profiles["medium"]).copy()
    profile["font_size"] = max(26, int(round(profile["font_base"] * height_scale)))
    profile["max_lines"] = 3
    return profile


def _caption_lines(text: str, max_chars: int) -> list[str]:
    clean = re.sub(r"\s+", " ", text.strip())
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]

    words = clean.split(" ")
    if len(words) <= 1:
        return [clean[i:i + max_chars] for i in range(0, len(clean), max_chars)]

    lines = []
    current = ""
    for word in words:
        if len(word) > max_chars:
            if current:
                lines.append(current)
                current = ""
            lines.extend(word[i:i + max_chars] for i in range(0, len(word), max_chars))
            continue
        candidate = f"{current} {word}".strip()
        if current and len(candidate) > max_chars:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _caption_pages(text: str, max_chars: int, max_lines: int = 2) -> list[str]:
    lines = _caption_lines(text, max_chars)
    pages = []
    for index in range(0, len(lines), max_lines):
        page = "\n".join(lines[index:index + max_lines]).strip()
        if page:
            pages.append(page)
    return pages or [text.strip()]


def _caption_page_weights(pages: list[str]) -> list[float]:
    """Estimate spoken time without changing the caption text.

    Latin-language speech tracks word count more closely than character count,
    while CJK text is better approximated by visible characters. Add a small
    punctuation allowance so a page ending at a natural pause remains visible.
    """
    weights = []
    for page in pages:
        compact = re.sub(r"\s+", "", page)
        latin_words = re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ0-9]+(?:['’-][A-Za-zÀ-ÖØ-öø-ÿ0-9]+)*", page)
        cjk_chars = re.findall(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]", page)
        spoken_units = len(latin_words) + len(cjk_chars)
        if spoken_units == 0:
            spoken_units = max(1, len(compact))
        pause_units = len(re.findall(r"[,;:，；：]", page)) * 0.18
        pause_units += len(re.findall(r"[.!?。！？]", page)) * 0.35
        weights.append(max(1.0, spoken_units + pause_units))
    total = float(sum(weights)) or 1.0
    return [weight / total for weight in weights]


def _srt_to_ass(src: Path, dst: Path, position: str, target: dict, size: str) -> Path:
    raw = src.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\n\s*\n", raw.strip())
    align = {"top": 8, "middle": 2, "bottom": 2}.get(position, 2)
    base_margin = {"top": 360, "middle": 520, "bottom": 220}.get(position, 220)
    margin_v = max(80, int(round(base_margin * float(target["h"]) / 1920)))
    profile = _caption_profile(size, target)
    font_size = profile["font_size"]
    margin_lr = max(70, int(round(110 * float(target["w"]) / 1080)))
    style = (
        f"Style: Default,Arial,{font_size},&H00FFFFFF,&H000000FF,&H00000000,&H64000000,"
        "-1,0,0,0,100,100,0,0,1,3,0,"
        f"{align},{margin_lr},{margin_lr},{margin_v},1"
    )
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {target['w']}",
        f"PlayResY: {target['h']}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,"
        "Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,"
        "Alignment,MarginL,MarginR,MarginV,Encoding",
        style,
        "",
        "[Events]",
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
    ]
    for block in blocks:
        parts = [p.strip("\ufeff") for p in block.splitlines() if p.strip()]
        if len(parts) < 3 or "-->" not in parts[1]:
            continue
        start, end = [p.strip() for p in parts[1].split("-->")]
        pages = _caption_pages(" ".join(parts[2:]), max_chars=profile["max_chars"], max_lines=profile["max_lines"])
        start_seconds = _srt_seconds(start)
        end_seconds = _srt_seconds(end)
        duration = max(0.1, end_seconds - start_seconds)
        page_weights = _caption_page_weights(pages)
        cursor = start_seconds
        for page_index, page in enumerate(pages):
            page_start = cursor
            page_end = end_seconds if page_index == len(pages) - 1 else cursor + duration * page_weights[page_index]
            cursor = page_end
            text = _ass_text(page)
            lines.append(f"Dialogue: 0,{_ass_seconds(page_start)},{_ass_seconds(page_end)},Default,,0,0,0,,{text}")
    dst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dst


def _subtitles_filter(jdir: Path, rel_path: str, position: str, target: dict, size: str) -> str:
    """Build an ffmpeg subtitles filter for narration captions."""
    source = (jdir / rel_path).resolve()
    full = _srt_to_ass(
        source,
        source.with_name(f"{source.stem}_{position}_{size}.ass"),
        position,
        target,
        size,
    ).resolve()
    # ffmpeg filter paths need forward slashes and an escaped Windows drive colon.
    safe = str(full).replace("\\", "/").replace(":", "\\:")
    return f"subtitles='{safe}'"


def _dedupe_base_filters(opts: dict, target: dict) -> list[str]:
    filters = []
    fps = int(target.get("fps") or 30)
    sample_fps = {"light": 24, "medium": 20, "strong": 16}.get(opts.get("dedupe_frame_sample"))
    if sample_fps:
        filters.append(f"fps={sample_fps},fps={fps}")
    if opts.get("dedupe_mirror"):
        filters.append("hflip")
    zoom = float(opts.get("dedupe_zoom") or 0)
    if zoom > 0:
        factor = 1 + zoom / 100
        filters.append(
            f"scale=ceil(iw*{factor}/2)*2:ceil(ih*{factor}/2)*2,"
            f"crop=trunc(iw/{factor}/2)*2:trunc(ih/{factor}/2)*2"
        )
    brightness = float(opts.get("dedupe_brightness") or 0)
    contrast = float(opts.get("dedupe_contrast") or 1)
    saturation = float(opts.get("dedupe_saturation") or 1)
    if brightness or contrast != 1 or saturation != 1:
        filters.append(f"eq=brightness={brightness:.3f}:contrast={contrast:.3f}:saturation={saturation:.3f}")
    effect = opts.get("dedupe_effect")
    if effect == "grain":
        filters.append("noise=alls=7:allf=t+u")
    elif effect == "vignette":
        filters.append("vignette=PI/5")
    elif effect == "soft":
        filters.append("unsharp=3:3:-0.25:3:3:0")
    return filters


def _text_overlay_filter(jdir: Path, opts: dict, target: dict, duration: float) -> str | None:
    if not opts.get("text_overlay_enabled"):
        return None
    text = str(opts.get("text_overlay_content") or "").strip()
    if not text:
        return None
    x_pct = max(1.0, min(float(opts.get("text_overlay_x", 50.0)), 99.0))
    y_pct = max(1.0, min(float(opts.get("text_overlay_y", 87.0)), 99.0))
    x = int(target["w"] * x_pct / 100)
    y = int(target["h"] * y_pct / 100)
    size = int(opts.get("text_overlay_size") or 42)
    opacity = max(0.0, min(float(opts.get("text_overlay_opacity") or 0.75), 1.0))
    alpha = 255 - int(opacity * 255)
    ass = jdir / "work" / "dedupe_text_overlay.ass"
    style = (
        f"Style: Default,Arial,{size},&H{alpha:02X}FFFFFF,&H000000FF,&H00000000,&H64000000,"
        "0,0,0,0,100,100,0,0,1,3,0,"
        "7,40,40,0,1"
    )
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {target['w']}",
        f"PlayResY: {target['h']}",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,"
        "Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,"
        "Alignment,MarginL,MarginR,MarginV,Encoding",
        style,
        "",
        "[Events]",
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
        f"Dialogue: 0,0:00:00.00,{_ass_time(_srt_time(duration))},Default,,0,0,0,,{{\\pos({x},{y})}}{_ass_text(text)}",
    ]
    ass.write_text("\n".join(lines) + "\n", encoding="utf-8")
    safe = str(ass.resolve()).replace("\\", "/").replace(":", "\\:")
    return f"subtitles='{safe}'"


def _needs_visual_postprocess(job: dict, script: dict) -> bool:
    opts = job["options"]
    return bool(
        script.get("narration_subtitles")
        or opts.get("dedupe_enabled")
        or (opts.get("overlay_enabled") and job["inputs"].get("dedupe_overlay"))
        or opts.get("text_overlay_enabled")
    )


def _postprocess_timeline(job: dict, jdir: Path, timeline: Path, script: dict) -> Path:
    if not _needs_visual_postprocess(job, script):
        return timeline
    opts = job["options"]
    target = script["target"]
    # Keep lossless ALAC audio in a QuickTime container. Some FFmpeg builds
    # reject ALAC in the stricter MP4 container even though MOV supports it.
    out = jdir / "work" / "timeline_dedupe.mov"
    args = ["-i", str(timeline)]
    overlay_rel = job["inputs"].get("dedupe_overlay")
    use_overlay = bool(opts.get("overlay_enabled") and overlay_rel)
    if use_overlay:
        overlay_path = jdir / overlay_rel
        if overlay_path.suffix.lower() in IMAGE_EXTS:
            args += ["-loop", "1", "-t", f"{script['total_duration']:.3f}", "-i", str(overlay_path)]
        else:
            args += ["-stream_loop", "-1", "-i", str(overlay_path)]

    base_filters = _dedupe_base_filters(opts, target) if opts.get("dedupe_enabled") else []
    subtitle = script.get("narration_subtitles")
    if subtitle:
        base_filters.append(_subtitles_filter(
            jdir,
            subtitle,
            script.get("subtitle_position", "middle"),
            target,
            script.get("subtitle_size", "medium"),
        ))
    text_filter = _text_overlay_filter(jdir, opts, target, float(script["total_duration"]))
    if text_filter:
        base_filters.append(text_filter)

    if use_overlay:
        base = ",".join(base_filters) if base_filters else "null"
        ow = max(2.0, min(float(opts.get("overlay_w", 25)), 100.0))
        oh = max(2.0, min(float(opts.get("overlay_h", 25)), 100.0))
        ox = max(0.0, min(float(opts.get("overlay_x", 65)), 100.0))
        oy = max(0.0, min(float(opts.get("overlay_y", 8)), 100.0))
        opacity = max(0.0, min(float(opts.get("overlay_opacity", 0.65)), 1.0))
        graph = (
            f"[0:v]{base}[base];"
            f"[1:v]scale=trunc({target['w']}*{ow / 100}/2)*2:trunc({target['h']}*{oh / 100}/2)*2,"
            f"format=rgba,colorchannelmixer=aa={opacity:.3f}[ov];"
            f"[base][ov]overlay=x=main_w*{ox / 100}:y=main_h*{oy / 100}:shortest=1:eof_action=pass[outv]"
        )
        args += ["-filter_complex", graph, "-map", "[outv]", "-map", "0:a?"]
    else:
        vf = ",".join(base_filters) if base_filters else "null"
        args += ["-vf", vf, "-map", "0:v", "-map", "0:a?"]
    args += [*_x264_args(), *INTERMEDIATE_AUDIO, "-t", f"{script['total_duration']:.3f}", str(out)]
    ffmpeg_util.run(args, desc="去重视觉处理")
    return out


def _render_standard_timeline(job: dict, jdir: Path, script: dict) -> Path:
    opts = job["options"]
    work = jdir / "work"
    target = script["target"]
    w, h, fps = target["w"], target["h"], target["fps"]

    scale = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
             f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps},setsar=1")

    # 片段音频三态:vocals(分离人声)/ original(原声)/ none(无声)
    # plot 模式默认保留原声对白;beat 模式默认无声;勾选人声分离则优先分离轨
    vocals_map = job["artifacts"].get("vocals") or {}
    src_vocals = {m["path"]: vocals_map.get(str(i))
                  for i, m in enumerate(job["media"]) if vocals_map.get(str(i))}
    src_has_audio = {m["path"]: m["has_audio"] for m in job["media"]}
    audio_mode = source_audio_mode({**opts, "mode": script.get("mode")})
    if audio_mode == "vocals":
        missing = [src for src, has_audio in src_has_audio.items() if has_audio and not src_vocals.get(src)]
        if missing:
            raise RuntimeError("仅保留人声需要先完成人声分离，请重新生成任务")
    with_audio = audio_mode != "none"

    # 1) 逐段裁剪编码
    seg_files = []
    preserve_dialogue_timing = script.get("mode") == "beat" and any(
        "beat_windows" in segment for segment in script["segments"]
    )
    total = len(script["segments"])
    for i, seg in enumerate(script["segments"]):
        out = work / f"seg_{i:03d}.mov"
        is_outro = bool(seg.get("outro"))
        ss, dur = str(seg["start"]), str(seg["duration"])
        args = ["-ss", ss, "-t", dur, "-i", str(jdir / seg["src"])]

        # 该片段的音频来源:片尾始终用自带原声;无可用音轨时补静音,
        # 保证 with_audio 时每个片段都有结构一致的音轨(concat 硬性要求)
        seg_audio = "original" if is_outro else audio_mode
        if is_outro:
            has_aud = bool((job["artifacts"].get("outro_info") or {}).get("has_audio"))
        else:
            has_aud = src_has_audio.get(seg["src"], False)
        audio_input = None
        if with_audio:
            if seg_audio == "vocals" and src_vocals.get(seg["src"]):
                args += ["-ss", ss, "-t", dur, "-i", str(jdir / src_vocals[seg["src"]])]
                audio_input = 1
            elif seg_audio == "original" and has_aud:
                audio_input = 0
            else:
                args += ["-f", "lavfi", "-t", dur, "-i", "anullsrc=r=44100:cl=stereo"]
                audio_input = 1

        if opts.get("mask_enabled") and not is_outro:
            args += ["-filter_complex", _mask_filter(opts, scale), "-map", "[out]"]
        else:
            args += ["-vf", scale]
            if with_audio:
                # 显式 -map 会关闭自动流选择,必须把视频流也映射上
                args += ["-map", "0:v"]
        if with_audio:
            if preserve_dialogue_timing:
                args += ["-af", f"aresample=44100,apad,atrim=duration={dur},asetpts=N/SR/TB"]
            args += ["-map", f"{audio_input}:a", *INTERMEDIATE_AUDIO]
        else:
            args += ["-an"]
        args += [*_x264_args(), str(out)]
        ffmpeg_util.run(args, desc=f"裁剪片段 {i + 1}/{total}")
        seg_files.append(out)
        job["stages"]["render"]["message"] = f"裁剪片段 {i + 1}/{total}"
        job["stages"]["render"]["progress"] = int((i + 1) / (total + 2) * 100)
        jobstore.save(job)

    # 2) 拼接
    concat_list = work / "concat.txt"
    concat_entries = []
    for path, segment in zip(seg_files, script["segments"]):
        concat_entries.append(f"file '{path.name}'")
        if preserve_dialogue_timing:
            # The encoded video can round up by one frame. Advance the clock
            # by the selected duration to keep dialogue and musical beats aligned.
            concat_entries.append(f"duration {segment['duration']:.3f}")
    concat_list.write_text("\n".join(concat_entries), encoding="utf-8")
    timeline = work / "timeline.mov"
    ffmpeg_util.run(["-f", "concat", "-safe", "0", "-i", str(concat_list),
                     "-c", "copy", str(timeline)], desc="拼接片段")
    timeline = _postprocess_timeline(job, jdir, timeline, script)
    return timeline


def run(job: dict, jdir: Path) -> None:
    script = json.loads((jdir / job["artifacts"]["script"]).read_text(encoding="utf-8"))
    opts = job["options"]
    work = jdir / "work"
    audio_mode = source_audio_mode({**opts, "mode": script.get("mode")})
    with_audio = audio_mode != "none"
    from . import concat_copy, concat_render
    timeline = None
    render_plan = None
    if script.get("mode") == "concat":
        render_plan = {"strategy": "standard", "requested_fps": script["target"]["fps"],
                       "source_fps_preserved": False}
        copy_plan = concat_copy.plan(job, jdir, script, allow_source_fps=True)
        if copy_plan is not None:
            try:
                timeline = concat_copy.render_timeline(copy_plan, jdir)
            except ffmpeg_util.FFmpegError:
                render_plan["fallback_reason"] = "视频直拷未完成，改用视频编码"
            else:
                # Concat has no user frame-rate selector: copying compatible
                # complete inputs keeps every source frame at its original rate.
                fps = float(copy_plan.source_fps)
                render_plan.update(strategy="video_copy", video_encoding_passes=0,
                                   source_fps_preserved=True, actual_fps=int(fps) if fps.is_integer() else fps)
        if timeline is None and concat_render.can_render(job, script):
            try:
                timeline = concat_render.run_timeline(
                    job, jdir, script, x264_args=_x264_args, mask_filter=_mask_filter,
                    dedupe_filters=_dedupe_base_filters, intermediate_audio=INTERMEDIATE_AUDIO,
                )
            except concat_render.ConcatRenderUnsupported as exc:
                render_plan["fallback_reason"] = str(exc)
            else:
                render_plan.update(strategy="single_encode", video_encoding_passes=1,
                                   actual_fps=script["target"]["fps"])
        elif timeline is None:
            render_plan["fallback_reason"] = concat_render.fallback_reason(job, script)
    if timeline is None:
        timeline = _render_standard_timeline(job, jdir, script)
        if render_plan is not None:
            render_plan.update(video_encoding_passes=2 if _needs_visual_postprocess(job, script) else 1,
                               actual_fps=script["target"]["fps"])
    if render_plan is not None:
        script["render"] = render_plan
        (jdir / job["artifacts"]["script"]).write_text(json.dumps(script, ensure_ascii=False, indent=2), encoding="utf-8")
        (work / "render_plan.json").write_text(json.dumps(render_plan, ensure_ascii=False, indent=2), encoding="utf-8")
        job["artifacts"]["render_plan"] = "work/render_plan.json"

    job["stages"]["render"]["message"] = "拼接完成,混音导出中"
    jobstore.save(job)

    # 3) 混音导出:人声(时间轴自带) + BGM(循环+淡出)
    final = jdir / "output" / "final.mp4"
    duration = script["total_duration"]
    bgm_vol = float(opts.get("bgm_volume", 0.6))
    voice_vol = float(opts.get("voice_volume", 1.0))
    source_vol = float(opts.get("source_volume", opts.get("voice_volume", 1.0)))
    fade_start = max(0.0, duration - 2.0)

    def export(args: list[str], desc: str) -> None:
        # Individual clips round up to full frames; cap only beat-mode exports.
        if script.get("mode") == "beat":
            args[-1:-1] = ["-t", f"{duration:.3f}"]
        ffmpeg_util.run(args, desc=desc)

    narration_audio = script.get("narration_audio")
    if narration_audio and with_audio:
        # Source dialogue sits beneath the generated narration. Source gain is
        # independent from narration gain; no source normalization changes balance.
        mix = (
            f"[1:a]loudnorm=I=-16:TP=-1.5:LRA=11,volume={voice_vol}[na];"
            f"[0:a]volume={source_vol * 0.25}[sa];"
        )
        args = ["-i", str(timeline), "-i", str(jdir / narration_audio)]
        streams = "[na][sa]"
        count = 2
        if script.get("bgm"):
            args += ["-stream_loop", "-1", "-i", str(jdir / script["bgm"])]
            mix += f"[2:a]loudnorm=I=-22:TP=-2:LRA=14,volume={bgm_vol},afade=t=out:st={fade_start:.2f}:d=2[ba];"
            streams += "[ba]"
            count = 3
        mix += f"{streams}amix=inputs={count}:duration=first:normalize=0,aresample=192000,alimiter=limit=0.794328:level=false,aresample=44100[aout]"
        export(args + ["-filter_complex", mix, "-map", "0:v", "-map", "[aout]",
                       "-c:v", "copy", *AAC, "-shortest", str(final)], desc="解说与原声音轨混音导出")
    elif narration_audio and script.get("bgm"):
        # Normalize before applying user controls so the selected volume
        # multiplier remains audible in the final mix.
        mix = (
            f"[1:a]loudnorm=I=-16:TP=-1.5:LRA=11,volume={voice_vol}[na];"
            f"[2:a]loudnorm=I=-22:TP=-2:LRA=14,volume={bgm_vol},afade=t=out:st={fade_start:.2f}:d=2[ba];"
            "[na][ba]amix=inputs=2:duration=first:normalize=0,aresample=192000,alimiter=limit=0.794328:level=false,aresample=44100[aout]"
        )
        export(
            ["-i", str(timeline), "-i", str(jdir / narration_audio),
             "-stream_loop", "-1", "-i", str(jdir / script["bgm"]),
             "-filter_complex", mix, "-map", "0:v", "-map", "[aout]",
             "-c:v", "copy", *AAC, "-shortest", str(final)],
            desc="解说优先混音导出",
        )
    elif narration_audio:
        export(
            ["-i", str(timeline), "-i", str(jdir / narration_audio),
             "-map", "0:v", "-map", "1:a", "-c:v", "copy",
             "-af", f"loudnorm=I=-16:TP=-1.5:LRA=11,volume={voice_vol},aresample=192000,alimiter=limit=0.794328:level=false,aresample=44100",
             *AAC, "-shortest", str(final)],
            desc="解说响度优化导出",
        )
    elif script.get("bgm") and with_audio:
        mix = (
            f"[0:a]volume={source_vol}[va];"
            f"[1:a]loudnorm=I=-22:TP=-2:LRA=14,volume={bgm_vol},afade=t=out:st={fade_start:.2f}:d=2[ba];"
            "[va][ba]amix=inputs=2:duration=first:normalize=0,aresample=192000,alimiter=limit=0.794328:level=false,aresample=44100[aout]"
        )
        export(
            ["-i", str(timeline), "-stream_loop", "-1", "-i", str(jdir / script["bgm"]),
             "-filter_complex", mix, "-map", "0:v", "-map", "[aout]",
             "-c:v", "copy", *AAC, "-shortest", str(final)],
            desc="原声/人声+BGM 混音导出",
        )
    elif script.get("bgm"):
        export(
            ["-i", str(timeline), "-stream_loop", "-1", "-i", str(jdir / script["bgm"]),
             "-map", "0:v", "-map", "1:a", "-c:v", "copy",
             "-af", f"loudnorm=I=-22:TP=-2:LRA=14,volume={bgm_vol},"
                    f"afade=t=out:st={fade_start:.2f}:d=2,aresample=192000,alimiter=limit=0.794328:level=false,aresample=44100",
             *AAC, "-shortest", str(final)],
            desc="混入 BGM 导出",
        )
    else:
        if with_audio:
            export(
                ["-i", str(timeline), "-map", "0:v", "-map", "0:a", "-c:v", "copy",
                 "-af", f"volume={source_vol},aresample=192000,alimiter=limit=0.794328:level=false,aresample=44100", *AAC, str(final)],
                desc="导出成品",
            )
        else:
            export(["-i", str(timeline), "-c", "copy", str(final)], desc="导出成品")

    info = ffmpeg_util.probe(final)
    if info["duration"] <= 0:
        raise RuntimeError("成品文件校验失败")
    job["artifacts"]["final"] = "output/final.mp4"
    job["stages"]["render"]["message"] = (
        f"成品 {info['width']}x{info['height']}, {info['duration']:.1f}s"
    )
