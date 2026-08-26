"""阶段:剪辑脚本生成 —— 系统的中枢:产出剪辑脚本 JSON。

两种模式:
- beat(卡点混剪):BGM 节拍分窗 → 能量高光片段填充窗口
- plot(高光剧情混剪):LLM 剧情理解结果 → 钩子(≤3s)在前 + 剧情段依序

脚本 JSON 的 segments 携带 ost(0=丢原声 1=保留原声)/ narration_text
(预留解说)字段,渲染层只认这份 JSON,不感知模式。
"""
import json
import os
from pathlib import Path

from . import beat_selection, safety_audit

MIN_CLIP = 1.2
MAX_CLIP = 4.5
DEFAULT_TARGET = 30.0
PLOT_MIN_DIALOGUE_CLIP = 2.0
ENDING_TAIL_PAD = 1.2

ORIENTATIONS = {
    "landscape": (1920, 1080),
    "portrait": (1080, 1920),
}

CLOUD_ORIENTATIONS = {
    "landscape": (1280, 720),
    "portrait": (720, 1280),
}


def _cloud_render_enabled() -> bool:
    profile = os.environ.get("CLIPFLOW_RENDER_PROFILE", "").strip().lower()
    return profile in {"railway", "cloud", "low_resource"} or bool(os.environ.get("RAILWAY_ENVIRONMENT"))


def _append_outro(job: dict, segments: list[dict]) -> None:
    outro = job["inputs"].get("outro")
    if not outro:
        return
    outro_info = job["artifacts"].get("outro_info") or {}
    duration = float(outro_info.get("duration") or 0)
    if duration <= 0:
        return
    segments.append({
        "src": outro,
        "start": 0.0,
        "duration": round(duration, 3),
        "ost": 1,
        "narration_text": None,
        "outro": True,
    })


def _beat_windows(beats: list[float], target_duration: float) -> list[float]:
    """Use beat boundaries internally; the final boundary respects the target."""
    windows = []
    total = 0.0
    i = 0
    while i < len(beats) - 1 and total < target_duration:
        j = i + 1
        while j < len(beats) - 1 and beats[j] - beats[i] < MIN_CLIP:
            j += 1
        dur = beats[j] - beats[i]
        if dur > MAX_CLIP:
            dur = MAX_CLIP
        if dur < 0.4:  # 节拍数据异常兜底
            break
        remaining = round(target_duration - total, 3)
        dur = round(min(dur, remaining), 3)
        if dur <= 0:
            break
        if dur < 0.4 and windows:
            windows[-1] = round(windows[-1] + dur, 3)
        else:
            windows.append(dur)
        total = round(total + dur, 3)
        i = j
    return windows


def _loop_beats_for_target(beats: list[float], bgm_duration: float, target_duration: float) -> list[float]:
    """Loop detected BGM beat points so beat-mode can exceed one BGM pass."""
    base = sorted({round(float(b), 4) for b in beats if float(b) >= 0})
    if len(base) < 2:
        return base
    period = float(bgm_duration or 0)
    if period <= 0:
        period = max(base[-1], target_duration)
    if period <= 0 or target_duration <= period:
        return base
    expanded = []
    offset = 0.0
    limit = target_duration + MAX_CLIP + 1.0
    while offset <= limit:
        for beat in base:
            value = beat + offset
            if value <= limit:
                expanded.append(round(value, 4))
        offset += period
    return sorted(set(expanded))


def _plot_segments(job: dict, jdir: Path) -> list[dict]:
    """plot 模式:钩子在前 + LLM 选定的剧情片段依序,全部保留原声。

    硬性兜底:即使 LLM 选段超长,正文总时长也裁到目标的 115% 以内
    (按叙事顺序保留前面的段落,丢弃放不下的尾部段落)。
    """
    plot = json.loads((jdir / job["artifacts"]["plot"]).read_text(encoding="utf-8"))
    target = float(job["options"].get("target_duration") or 30)
    budget = target * 1.15
    segments = []
    dropped = 0

    hook = plot["hook"]
    hook_dur = min(float(hook["end"]) - float(hook["start"]), 3.0)
    segments.append({
        "src": job["media"][hook["video"]]["path"],
        "start": round(float(hook["start"]), 3),
        "duration": round(hook_dur, 3),
        "ost": 1, "narration_text": None,
        "reason": f"钩子: {hook.get('reason', '')}",
    })
    total = hook_dur
    for seg in plot["segments"]:
        dur = float(seg["end"]) - float(seg["start"])
        if total + dur > budget:
            dropped += 1
            continue
        segments.append({
            "src": job["media"][seg["video"]]["path"],
            "start": round(float(seg["start"]), 3),
            "duration": round(dur, 3),
            "ost": 1, "narration_text": None,
            "reason": seg.get("reason", ""),
        })
        total += dur
    if dropped:
        job["stages"]["script"]["message"] = f"超出目标时长,已裁掉 {dropped} 个尾部片段"
    return segments


def _media_for_src(job: dict, src: str) -> dict | None:
    return next((m for m in job["media"] if m.get("path") == src), None)


def _extend_last_segment_tail(job: dict, segments: list[dict], pad: float = ENDING_TAIL_PAD) -> str:
    if not segments:
        return ""
    last_index = next((i for i in range(len(segments) - 1, -1, -1) if not segments[i].get("outro")), None)
    if last_index is None:
        return ""
    last = segments[last_index]
    media = _media_for_src(job, str(last.get("src") or ""))
    if not media:
        return ""
    media_duration = float(media.get("duration") or 0)
    start = float(last.get("start") or 0)
    duration = float(last.get("duration") or 0)
    available = max(0.0, media_duration - start - duration)
    extra = min(float(pad), available)
    if extra <= 0.05:
        return ""
    last["duration"] = round(duration + extra, 3)
    return f"结尾片段已自动延长 {extra:.1f}s，避免对白/场景被截断"


def _protect_dialogue_segments(job: dict, segments: list[dict]) -> str:
    changed = 0
    for seg in segments:
        if seg.get("outro"):
            continue
        duration = float(seg.get("duration") or 0)
        if duration >= PLOT_MIN_DIALOGUE_CLIP:
            continue
        media = _media_for_src(job, str(seg.get("src") or ""))
        if not media:
            continue
        start = float(seg.get("start") or 0)
        media_duration = float(media.get("duration") or 0)
        new_duration = min(PLOT_MIN_DIALOGUE_CLIP, max(duration, media_duration - start))
        if new_duration > duration + 0.05:
            seg["duration"] = round(new_duration, 3)
            changed += 1
    return f"已自动延长 {changed} 个过短对白片段" if changed else ""


def _add_script_notes(job: dict, notes: list[str]) -> None:
    notes = [note for note in notes if note]
    if not notes:
        return
    existing = job["stages"]["script"].get("message") or ""
    job["stages"]["script"]["message"] = "；".join([existing, *notes] if existing else notes)


def _apply_safety_filter(job: dict, jdir: Path, segments: list[dict]) -> tuple[list[dict], str]:
    opts = job.get("options") or {}
    if not opts.get("enable_safety_audit") or opts.get("safety_action") != "auto_remove":
        return segments, ""
    by_src = {media.get("path"): index for index, media in enumerate(job.get("media") or [])}
    filtered: list[dict] = []
    changed = 0
    for segment in segments:
        if segment.get("outro"):
            filtered.append(segment)
            continue
        video = by_src.get(segment.get("src"))
        if video is None:
            filtered.append(segment)
            continue
        start = float(segment.get("start") or 0)
        end = start + float(segment.get("duration") or 0)
        fragments = safety_audit.safe_fragments(job, jdir, video, start, end)
        if len(fragments) == 1 and abs(fragments[0][0] - start) < 0.001 and abs(fragments[0][1] - end) < 0.001:
            filtered.append(segment)
            continue
        changed += 1
        for frag_start, frag_end in fragments:
            safe_segment = dict(segment)
            safe_segment["start"] = round(frag_start, 3)
            safe_segment["duration"] = round(frag_end - frag_start, 3)
            filtered.append(safe_segment)
    if not filtered:
        raise RuntimeError("发布安全审核移除风险画面后没有可用片段，请更换素材")
    return filtered, f"发布安全审核已处理 {changed} 个风险片段" if changed else ""


def _narration_segments(job: dict, jdir: Path) -> tuple[list[dict], str | None, str | None]:
    """Narration mode: one target-language narration line drives one source clip."""
    tts = json.loads((jdir / job["artifacts"]["tts"]).read_text(encoding="utf-8"))
    lines = tts.get("lines") or []
    segments = []
    for line in lines:
        vi = int(line["video"])
        media = job["media"][vi]
        start = max(0.0, float(line["source_start"]))
        src_end = min(float(line["source_end"]), float(media["duration"]))
        media_duration = float(media["duration"])
        audio_dur = float(line.get("duration") or max(0.8, src_end - start))
        duration = min(media_duration, max(0.8, audio_dur))
        if start + duration > media_duration:
            start = max(0.0, media_duration - duration)
        segments.append({
            "src": media["path"],
            "start": round(start, 3),
            "duration": round(duration, 3),
            "ost": 0,
            "narration_text": str(line.get("text") or ""),
            "narration_audio": line.get("audio"),
            "reason": f"Target-language narration: {line.get('role', '')}",
        })
    if not segments:
        raise RuntimeError("对应语言解说模式未生成可用片段")
    audio_total = float(tts.get("audio_duration") or 0)
    video_total = sum(float(s["duration"]) for s in segments)
    if audio_total > video_total:
        last = segments[-1]
        media = next((m for m in job["media"] if m["path"] == last["src"]), None)
        if media:
            media_duration = float(media["duration"])
            needed = audio_total - video_total
            new_duration = min(media_duration, float(last["duration"]) + needed)
            new_start = float(last["start"])
            if new_start + new_duration > media_duration:
                new_start = max(0.0, media_duration - new_duration)
            last["start"] = round(new_start, 3)
            last["duration"] = round(new_duration, 3)
    _extend_last_segment_tail(job, segments)
    return segments, tts.get("audio"), tts.get("subtitles")


def run(job: dict, jdir: Path) -> None:
    opts = job["options"]
    if opts.get("mode") == "narration":
        segments, narration_audio, narration_subtitles = _narration_segments(job, jdir)
        _append_outro(job, segments)
        _finalize(job, jdir, segments, mode="narration",
                  narration_audio=narration_audio,
                  narration_subtitles=narration_subtitles)
        return
    if opts.get("mode") == "plot":
        segments = _plot_segments(job, jdir)
        segments, safety_note = _apply_safety_filter(job, jdir, segments)
        _add_script_notes(job, [safety_note, _protect_dialogue_segments(job, segments), _extend_last_segment_tail(job, segments)])
        _append_outro(job, segments)
        _finalize(job, jdir, segments, mode="plot")
        return

    highlights = json.loads((jdir / job["artifacts"]["highlights"]).read_text(encoding="utf-8"))
    beats_data = json.loads((jdir / job["artifacts"]["beats"]).read_text(encoding="utf-8"))

    bgm_duration = float(job["artifacts"].get("bgm_duration") or DEFAULT_TARGET)
    target = float(opts.get("target_duration") or DEFAULT_TARGET)
    beats = _loop_beats_for_target(beats_data["beats"], bgm_duration, target)
    if target > bgm_duration:
        job["stages"]["script"]["message"] = "目标时长超过 BGM 时长,已循环 BGM 节拍补齐"

    windows = _beat_windows(beats, target)
    if not windows:
        raise RuntimeError("无法从节拍数据生成剪辑窗口")
    if sum(windows) < target - 0.05:
        raise RuntimeError("可用节拍长度不足以达到目标时长，请更换 BGM 或缩短目标时长")

    # Reserve the entire candidate shot once selected, not just its used prefix.
    pools = [list(entry["segments"]) for entry in highlights]
    if not any(pools):
        raise RuntimeError("没有可用的高光片段")

    segments = []
    used_shots: dict[str, list[tuple[float, float]]] = {}
    guard = beat_selection.VisualGuard(len(windows))
    report = {"selected": [], "rejected": [], "requested_duration": target}
    vi = 0
    n_videos = len(pools)
    for dur in windows:
        placed = False
        for _ in range(n_videos):
            pool_index = vi % n_videos
            pool = pools[pool_index]
            vi += 1
            for seg in list(pool):
                src = job["media"][highlights[pool_index]["video_index"]]["path"]
                start, end = float(seg["start"]), float(seg["end"])
                if end - start + 0.001 < dur:
                    continue
                if any(start < old_end and end > old_start for old_start, old_end in used_shots.get(src, [])):
                    pool.remove(seg)
                    continue
                reason, frames = guard.check(jdir / src, start, dur)
                pool.remove(seg)
                if reason == "accepted":
                    segments.append({
                        "src": src,
                        "start": round(start, 3),
                        "duration": dur,
                        "ost": 0,               # v1.1: 0=丢原声配解说 1=保留原声
                        "narration_text": None,  # v1.1: 解说稿文本
                    })
                    used_shots.setdefault(src, []).append((start, end))
                    guard.accepted.append(frames)
                    report["selected"].append({"src": src, "shot_start": start, "shot_end": end, "duration": dur})
                    placed = True
                    break
                report["rejected"].append({"src": src, "start": start, "end": end, "reason": reason})
            if placed:
                break
        if not placed:
            raise RuntimeError("可用的不重复镜头不足以达到目标时长，请缩短时长或增加不同画面的素材")

    if not segments:
        raise RuntimeError("未能编排出任何片段,请检查素材时长")
    segments, safety_note = _apply_safety_filter(job, jdir, segments)
    report["checked"] = guard.checked
    (jdir / "work" / "beat_selection.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    job["artifacts"]["beat_selection"] = "work/beat_selection.json"
    _add_script_notes(job, [safety_note])
    _append_outro(job, segments)
    _finalize(job, jdir, segments, mode="beat")


def _finalize(job: dict, jdir: Path, segments: list[dict], mode: str,
              narration_audio: str | None = None,
              narration_subtitles: str | None = None) -> None:
    opts = job["options"]
    target_set = CLOUD_ORIENTATIONS if _cloud_render_enabled() else ORIENTATIONS
    w, h = target_set.get(opts.get("orientation", "landscape"), target_set["landscape"])
    fps = 24 if _cloud_render_enabled() else 30
    script = {
        "mode": mode,
        "segments": segments,
        "bgm": job["inputs"].get("bgm") or None,
        "target": {"w": w, "h": h, "fps": fps},
        "total_duration": round(sum(s["duration"] for s in segments), 3),
    }
    if narration_audio:
        script["narration_audio"] = narration_audio
    if narration_subtitles and opts.get("generate_narration_subtitles", True):
        script["narration_subtitles"] = narration_subtitles
        script["subtitle_position"] = opts.get("narration_subtitle_position", "middle")
        script["subtitle_size"] = opts.get("narration_subtitle_size", "medium")
    out = jdir / "work" / "script.json"
    out.write_text(json.dumps(script, ensure_ascii=False, indent=2), encoding="utf-8")
    job["artifacts"]["script"] = "work/script.json"
    note = job["stages"]["script"].get("message") or ""
    summary = f"{len(segments)} 个片段,共 {script['total_duration']}s"
    job["stages"]["script"]["message"] = f"{summary}({note})" if note else summary
