"""阶段:剪辑脚本生成 —— 系统的中枢:产出剪辑脚本 JSON。

两种模式:
- beat(卡点混剪):BGM 节拍分窗 → 能量高光片段填充窗口
- plot(高光剧情混剪):LLM 剧情理解结果 → 钩子(≤3s)在前 + 剧情段依序

脚本 JSON 的 segments 携带 ost(0=丢原声 1=保留原声)/ narration_text
(预留解说)字段,渲染层只认这份 JSON,不感知模式。
"""
import json
import math
import os
import re
from pathlib import Path

from . import beat_dialogue, beat_selection, plot_quality, safety_audit

MIN_CLIP = 1.2
MAX_CLIP = 4.5
DEFAULT_TARGET = 30.0


class NarrationFootageError(RuntimeError):
    """Narration must be replanned to fit available safe footage."""


ENDING_TAIL_PAD = 1.2
PLOT_MERGE_GAP = 2.5
PLOT_CONTEXT_TARGET = 2.4
PLOT_CONTEXT_MAX = 6.0
PLOT_RESPONSE_CONTEXT_GAP = 6.0

_DEPENDENT_DIALOGUE_START = re.compile(
    r"^(?:no\b|yes\b|yeah\b|but\b|and\b|so\b|well\b|hmm+\b|"
    r"because\b|that's\b|that is\b|the same\b|i(?:'m| am) in a similar\b)",
    re.IGNORECASE,
)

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


def _plot_segments(job: dict, jdir: Path, plot: dict | None = None) -> list[dict]:
    """Plot mode: opening hook followed by model-selected source scenes."""
    if plot is None:
        plot = json.loads((jdir / job["artifacts"]["plot"]).read_text(encoding="utf-8"))
    segments = []

    hook = plot["hook"]
    hook_dur = min(float(hook["end"]) - float(hook["start"]), 3.0)
    segments.append({
        "src": job["media"][hook["video"]]["path"],
        "start": round(float(hook["start"]), 3),
        "duration": round(hook_dur, 3),
        "ost": 1, "narration_text": None,
        "reason": f"钩子: {hook.get('reason', '')}",
    })
    for seg in plot["segments"]:
        dur = float(seg["end"]) - float(seg["start"])
        segments.append({
            "src": job["media"][seg["video"]]["path"],
            "start": round(float(seg["start"]), 3),
            "duration": round(dur, 3),
            "ost": 1, "narration_text": None,
            "reason": seg.get("reason", ""),
        })
    return segments


def _media_for_src(job: dict, src: str) -> dict | None:
    return next((m for m in job["media"] if m.get("path") == src), None)


_SRT_RANGE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*"
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)


def _srt_seconds(parts: tuple[str, str, str, str]) -> float:
    return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2]) + int(parts[3]) / 1000


def _subtitle_cues_by_src(job: dict, jdir: Path) -> dict[str, list[tuple[float, float]]]:
    cues_by_src: dict[str, list[tuple[float, float]]] = {}
    subtitle_map = job.get("artifacts", {}).get("subtitles") or {}
    media = job.get("media") or []
    for key, relative_path in subtitle_map.items():
        try:
            video_index = int(key)
            src = str(media[video_index]["path"])
            text = (jdir / str(relative_path)).read_text(encoding="utf-8")
        except (IndexError, KeyError, OSError, TypeError, ValueError):
            continue
        cues = []
        for match in _SRT_RANGE.finditer(text):
            start = _srt_seconds(match.groups()[:4])
            end = _srt_seconds(match.groups()[4:])
            if end > start:
                cues.append((start, end))
        if cues:
            cues_by_src[src] = cues
    return cues_by_src


def _subtitle_entries_by_src(job: dict, jdir: Path) -> dict[str, list[tuple[float, float, str]]]:
    entries_by_src: dict[str, list[tuple[float, float, str]]] = {}
    subtitle_map = job.get("artifacts", {}).get("subtitles") or {}
    media = job.get("media") or []
    for key, relative_path in subtitle_map.items():
        try:
            video_index = int(key)
            src = str(media[video_index]["path"])
            text = (jdir / str(relative_path)).read_text(encoding="utf-8")
        except (IndexError, KeyError, OSError, TypeError, ValueError):
            continue
        entries = []
        for block in re.split(r"\n\s*\n", text.strip()):
            rows = [row.strip() for row in block.splitlines() if row.strip()]
            if len(rows) < 3:
                continue
            match = _SRT_RANGE.search(rows[1])
            if not match:
                continue
            start = _srt_seconds(match.groups()[:4])
            end = _srt_seconds(match.groups()[4:])
            if end > start:
                entries.append((start, end, " ".join(rows[2:])))
        if entries:
            entries_by_src[src] = entries
    return entries_by_src


def _include_response_context(
    start: float,
    end: float,
    entries: list[tuple[float, float, str]],
) -> tuple[float, float]:
    indexes = [i for i, (cue_start, cue_end, _text) in enumerate(entries) if cue_end > start and cue_start < end]
    if not indexes:
        return start, end
    first = indexes[0]
    first_text = entries[first][2].strip()
    if first <= 0 or not _DEPENDENT_DIALOGUE_START.match(first_text):
        return start, end
    previous_start, previous_end, _previous_text = entries[first - 1]
    if start - previous_end > PLOT_RESPONSE_CONTEXT_GAP:
        return start, end
    return previous_start, end


def _align_to_subtitle_cues(
    start: float,
    end: float,
    cues: list[tuple[float, float]],
) -> tuple[float, float]:
    aligned_start = start
    aligned_end = end
    for cue_start, cue_end in cues:
        if cue_start - 0.12 <= start <= cue_end:
            aligned_start = cue_start
            break
    for cue_start, cue_end in cues:
        if cue_start < end <= cue_end + 0.12:
            aligned_end = cue_end
            break
        if 0 <= end - cue_end <= 0.20:
            aligned_end = cue_end
    return aligned_start, max(aligned_start + 0.2, aligned_end)


def _expand_short_dialogue(
    start: float,
    end: float,
    cues: list[tuple[float, float]],
) -> tuple[float, float]:
    if end - start >= PLOT_CONTEXT_TARGET:
        return start, end
    indexes = [i for i, (cue_start, cue_end) in enumerate(cues) if cue_end > start and cue_start < end]
    if not indexes:
        return start, end
    first, last = indexes[0], indexes[-1]
    candidates = []
    if first > 0:
        previous_start, previous_end = cues[first - 1]
        if start - previous_end <= PLOT_MERGE_GAP and end - previous_start <= PLOT_CONTEXT_MAX:
            candidates.append((previous_start, end))
    if last + 1 < len(cues):
        next_start, next_end = cues[last + 1]
        if next_start - end <= PLOT_MERGE_GAP and next_end - start <= PLOT_CONTEXT_MAX:
            candidates.append((start, next_end))
    if not candidates:
        return start, end
    # Previous dialogue usually supplies the missing subject or question.
    return min(candidates, key=lambda pair: (pair[0] == start, pair[1] - pair[0]))


def _protect_dialogue_segments(job: dict, jdir: Path, segments: list[dict]) -> str:
    """Align plot cuts to complete subtitle cues inside any safety boundary."""
    cues_by_src = _subtitle_cues_by_src(job, jdir)
    entries_by_src = _subtitle_entries_by_src(job, jdir)
    aligned = 0
    context_added = 0
    discarded = 0
    protected = []
    for seg in segments:
        if seg.get("outro"):
            protected.append(seg)
            continue
        src = str(seg.get("src") or "")
        cues = cues_by_src.get(src)
        if not cues:
            protected.append(seg)
            continue
        start = float(seg.get("start") or 0)
        end = start + float(seg.get("duration") or 0)
        new_start, new_end = _align_to_subtitle_cues(start, end, cues)
        if not str(seg.get("reason") or "").startswith("钩子:"):
            new_start, new_end = _expand_short_dialogue(new_start, new_end, cues)
            contextual_start, contextual_end = _include_response_context(
                new_start,
                new_end,
                entries_by_src.get(src, []),
            )
            if contextual_start < new_start - 0.02:
                context_added += 1
            new_start, new_end = contextual_start, contextual_end

        safe_start = seg.get("_safe_start")
        safe_end = seg.get("_safe_end")
        if safe_start is not None and safe_end is not None:
            safe_start = float(safe_start)
            safe_end = float(safe_end)
            intersecting = [
                cue for cue in cues
                if cue[1] > safe_start + 0.02 and cue[0] < safe_end - 0.02
            ]
            complete = [
                cue for cue in intersecting
                if cue[0] >= safe_start - 0.02 and cue[1] <= safe_end + 0.02
            ]
            if intersecting and not complete:
                discarded += 1
                continue
            if complete:
                new_start = max(new_start, safe_start, complete[0][0])
                new_end = min(new_end, safe_end, complete[-1][1])
            else:
                new_start = max(new_start, safe_start)
                new_end = min(new_end, safe_end)
            if new_end - new_start < 0.2:
                discarded += 1
                continue
        if abs(new_start - start) > 0.02 or abs(new_end - end) > 0.02:
            seg["start"] = round(new_start, 3)
            seg["duration"] = round(new_end - new_start, 3)
            aligned += 1
        protected.append(seg)

    segments[:] = protected

    selected_ranges = [
        (
            seg.get("src"),
            float(seg.get("start") or 0),
            float(seg.get("start") or 0) + float(seg.get("duration") or 0),
            id(seg),
        )
        for seg in segments
        if not seg.get("outro")
    ]
    merged: list[dict] = []
    merge_count = 0
    for seg in segments:
        if not merged or seg.get("outro"):
            merged.append(seg)
            continue
        previous = merged[-1]
        previous_start = float(previous.get("start") or 0)
        previous_end = float(previous.get("start") or 0) + float(previous.get("duration") or 0)
        current_start = float(seg.get("start") or 0)
        gap_contains_selected_clip = any(
            src == seg.get("src")
            and segment_id not in {id(previous), id(seg)}
            and other_start < current_start
            and other_end > previous_end
            for src, other_start, other_end, segment_id in selected_ranges
        )
        same_source = not previous.get("outro") and previous.get("src") == seg.get("src")
        current_end = current_start + float(seg.get("duration") or 0)
        ranges_overlap = current_start < previous_end and current_end > previous_start
        if same_source and ranges_overlap:
            previous["start"] = round(min(previous_start, current_start), 3)
            previous["duration"] = round(max(previous_end, current_end) - min(previous_start, current_start), 3)
            reasons = [str(previous.get("reason") or "").strip(), str(seg.get("reason") or "").strip()]
            previous["reason"] = " / ".join(reason for reason in reasons if reason)
            merge_count += 1
        elif (
            not previous.get("outro")
            and previous.get("src") == seg.get("src")
            and 0 <= current_start - previous_end <= PLOT_MERGE_GAP
            and not gap_contains_selected_clip
        ):
            previous["duration"] = round(max(previous_end, current_end) - float(previous.get("start") or 0), 3)
            reasons = [str(previous.get("reason") or "").strip(), str(seg.get("reason") or "").strip()]
            previous["reason"] = " / ".join(reason for reason in reasons if reason)
            merge_count += 1
        else:
            merged.append(seg)
    segments[:] = merged

    notes = []
    if aligned:
        notes.append(f"{aligned} 个片段已对齐完整对白")
    if context_added:
        notes.append(f"{context_added} 个承接句已补充前置对白")
    if merge_count:
        notes.append(f"{merge_count} 组连续对白已合并")
    if discarded:
        notes.append(f"{discarded} 个仅剩半句的安全碎片已移除")
    return "，".join(notes)


def _fit_protected_plot_duration(job: dict, segments: list[dict]) -> str:
    target = float((job.get("options") or {}).get("target_duration") or DEFAULT_TARGET)
    return plot_quality.fit_script_duration(target, segments)


def _supplement_complete_dialogue_duration(job: dict, jdir: Path, segments: list[dict]) -> str:
    """Recover alignment shortfall by expanding only to adjacent complete cues."""
    target = float((job.get("options") or {}).get("target_duration") or DEFAULT_TARGET)
    minimum = plot_quality.POLICY.minimum_duration(target)
    maximum = plot_quality.POLICY.maximum_duration(target)

    def total_duration() -> float:
        return sum(float(seg.get("duration") or 0) for seg in segments if not seg.get("outro"))

    if total_duration() >= minimum - 0.05:
        return ""
    cues_by_src = _subtitle_cues_by_src(job, jdir)
    expanded = 0
    while total_duration() < minimum - 0.05:
        selected = [
            (
                str(seg.get("src") or ""),
                float(seg.get("start") or 0),
                float(seg.get("start") or 0) + float(seg.get("duration") or 0),
                index,
            )
            for index, seg in enumerate(segments)
            if not seg.get("outro")
        ]
        last_story_index = selected[-1][3] if selected else -1
        choices = []
        remaining_budget = maximum - total_duration()
        for src, start, end, index in selected:
            if str(segments[index].get("reason") or "").startswith("钩子:"):
                continue
            safe_start = float(segments[index].get("_safe_start", 0.0) or 0.0)
            safe_end_value = segments[index].get("_safe_end")
            safe_end = float(safe_end_value) if safe_end_value is not None else float("inf")
            cues = cues_by_src.get(src) or []
            previous = [cue for cue in cues if cue[1] <= start + 0.02]
            following = [cue for cue in cues if cue[0] >= end - 0.02]
            candidates = []
            if previous:
                cue = previous[-1]
                if start - cue[1] <= PLOT_MERGE_GAP and cue[0] >= safe_start - 0.02:
                    candidates.append((cue[0], end, "前置"))
            # Keep the chosen final cliffhanger as the final spoken beat.
            if following and index != last_story_index:
                cue = following[0]
                if cue[0] - end <= PLOT_MERGE_GAP and cue[1] <= safe_end + 0.02:
                    candidates.append((start, cue[1], "后续"))
            for new_start, new_end, direction in candidates:
                added = (new_end - new_start) - (end - start)
                if added <= 0.05 or added > remaining_budget + 0.05:
                    continue
                overlaps = any(
                    other_src == src
                    and other_index != index
                    and max(new_start, other_start) < min(new_end, other_end) - 0.02
                    for other_src, other_start, other_end, other_index in selected
                )
                if not overlaps:
                    choices.append((added, index, new_start, new_end, direction))
        if not choices:
            break
        _added, index, new_start, new_end, direction = min(
            choices,
            key=lambda item: (abs((minimum - total_duration()) - item[0]), item[0]),
        )
        segments[index]["start"] = round(new_start, 3)
        segments[index]["duration"] = round(new_end - new_start, 3)
        segments[index]["reason"] = (
            str(segments[index].get("reason") or "") + f"（补充{direction}完整对白）"
        )
        expanded += 1
    if not expanded:
        return ""
    return f"有效时长不足时已补充 {expanded} 处相邻完整对白"


def _assert_plot_duration(job: dict, segments: list[dict]) -> None:
    target = float((job.get("options") or {}).get("target_duration") or DEFAULT_TARGET)
    plot_quality.assert_script_duration(target, segments)


def prepare_plot_segments(job: dict, jdir: Path, plot: dict | None = None) -> tuple[list[dict], list[str]]:
    """Preview the exact renderable edit without writing artifacts or calling models."""
    segments = _plot_segments(job, jdir, plot)
    segments, safety_note = _apply_safety_filter(job, jdir, segments)
    notes = [safety_note, _protect_dialogue_segments(job, jdir, segments)]
    notes.append(_fit_protected_plot_duration(job, segments))
    notes.append(_extend_last_segment_tail(job, jdir, segments))
    notes.append(_supplement_complete_dialogue_duration(job, jdir, segments))
    notes.append(_fit_protected_plot_duration(job, segments))
    opts = job.get("options") or {}
    if opts.get("enable_safety_audit") and opts.get("safety_action") == "auto_remove":
        # Dialogue expansion/merging must not bring excluded frames back in.
        by_src = {media["path"]: index for index, media in enumerate(job["media"])}
        ranges = safety_audit.blocked_ranges(job, jdir)
        for segment in segments:
            start = float(segment["start"])
            end = start + float(segment["duration"])
            if any(safety_audit.intervals_overlap(start, end, a, b) for a, b in ranges.get(by_src[segment["src"]], [])):
                raise RuntimeError("完整对白扩展后仍与安全移除区间重叠，需要重新选择安全剧情")
    _assert_plot_duration(job, segments)
    return segments, notes


def _extend_last_segment_tail(job: dict, jdir: Path, segments: list[dict], pad: float = ENDING_TAIL_PAD) -> str:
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
    cues = _subtitle_cues_by_src(job, jdir).get(str(last.get("src") or ""))
    if cues:
        _, aligned_end = _align_to_subtitle_cues(start, start + duration, cues)
        if last.get("_safe_end") is not None:
            aligned_end = min(aligned_end, float(last["_safe_end"]))
        if aligned_end > start + duration + 0.02:
            last["duration"] = round(aligned_end - start, 3)
            return "结尾已对齐完整对白"
        return ""
    available = max(0.0, media_duration - start - duration)
    # Without subtitles, keep only a tiny visual tail. Never pull a full next line.
    extra = min(float(pad), available, 0.2)
    if extra <= 0.05:
        return ""
    last["duration"] = round(duration + extra, 3)
    return f"结尾片段已保留 {extra:.1f}s 画面余量"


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
            safe_segment["_safe_start"] = round(frag_start, 3)
            safe_segment["_safe_end"] = round(frag_end, 3)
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
        duration = max(0.0, audio_dur)
        opts = job.get("options") or {}
        if opts.get("enable_safety_audit") and opts.get("safety_action") == "auto_remove":
            safe = safety_audit.safe_fragments(job, jdir, vi, 0.0, media_duration)
        else:
            safe = [(0.0, media_duration)]
        # Stay within a safe scene overlapping the planned footage. Never shift
        # to an unrelated episode or let a longer voice line cross a risk range.
        candidates = [(a, b) for a, b in safe
                      if a < src_end and b > start and b - a >= duration]
        if not candidates or duration <= 0:
            raise NarrationFootageError(
                f"解说安全画面不足：video {vi} 的 {start:.3f}-{src_end:.3f}s 场景无法覆盖 {duration:.3f}s 配音。"
                "请选择同一剧情的更长安全场景，或将这句解说拆成对应不同安全场景的短句。"
            )
        a, b = min(candidates, key=lambda pair: abs(max(pair[0], min(start, pair[1] - duration)) - start))
        start = max(a, min(start, b - duration))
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
    if abs(audio_total - video_total) > 0.15:
        raise RuntimeError("解说音画时长不一致，请重新生成配音后重试")
    return segments, tts.get("audio"), tts.get("subtitles")


def _trim_concat_dialogue(job: dict, jdir: Path, segments: list[dict]) -> str:
    """Trim only cut boundaries inward; never move episode order or add footage."""
    cues_by_src = _subtitle_cues_by_src(job, jdir)
    kept = []
    changed = 0
    unverified = False
    for segment in segments:
        if "_safe_start" not in segment:
            kept.append(segment)
            continue
        cues = cues_by_src.get(segment["src"], [])
        if not cues:
            unverified = True
            kept.append(segment)
            continue
        start = segment["start"]
        end = start + segment["duration"]
        for a, b in cues:
            if a < start < b:
                start = max(start, b)
            if a < end < b:
                end = min(end, a)
        if start != segment["start"] or end != segment["start"] + segment["duration"]:
            changed += 1
        if end - start >= 0.6:
            kept.append({**segment, "start": round(start, 3), "duration": round(end - start, 3)})
    if not kept:
        raise RuntimeError("安全删减后没有可用于拼接的完整片段，请增加其他素材")
    segments[:] = kept
    notes = [f"{changed} 处删减边界已避开半句对白"] if changed else []
    if unverified:
        notes.append("已移除风险画面；素材无对白时间轴，请预览检查删减处的剧情衔接")
    return "；".join(notes)


def concat_trim_seconds(options: dict) -> float:
    """Manual episode trim is optional and has no arbitrary maximum duration."""
    if options.get("mode") != "concat" or not options.get("concat_trim_enabled", False):
        return 0.0
    try:
        seconds = float(options.get("concat_trim_seconds", 2.0))
    except (TypeError, ValueError) as exc:
        raise ValueError("片尾裁剪秒数必须是有效的正数") from exc
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("片尾裁剪秒数必须是有效的正数")
    return seconds


def concat_video_end(options: dict, duration: float, video_number: int) -> float:
    seconds = concat_trim_seconds(options)
    end = round(duration - seconds, 3)
    if not math.isfinite(end) or end <= 0:
        if seconds:
            raise ValueError(
                f"第 {video_number} 个素材仅 {duration:g} 秒，裁剪片尾 {seconds:g} 秒后没有可用画面；"
                "请调小裁剪秒数或关闭片尾裁剪"
            )
        raise ValueError(f"第 {video_number} 个素材没有可用画面，请检查素材")
    return end


def run(job: dict, jdir: Path) -> None:
    opts = job["options"]
    if opts.get("mode") == "concat":
        trim_seconds = concat_trim_seconds(opts)
        segments = []
        for video_index, media in enumerate(job.get("media") or []):
            duration = float(media.get("duration") or 0)
            end = concat_video_end(opts, duration, video_index + 1)
            segments.append({
                "src": media["path"],
                "start": 0.0,
                "duration": round(end, 3),
                "ost": 1,
                "narration_text": None,
                "reason": f"手动裁去片尾 {trim_seconds:g} 秒" if trim_seconds else "保留整集",
            })
        if not segments:
            raise RuntimeError("没有可用于拼接的素材")
        job["stages"]["script"]["message"] = (
            f"按上传顺序拼接，每个素材手动裁去片尾 {trim_seconds:g} 秒"
            if trim_seconds else "按上传顺序拼接，保留每个素材片尾"
        )
        segments, safety_note = _apply_safety_filter(job, jdir, segments)
        dialogue_note = _trim_concat_dialogue(job, jdir, segments)
        _add_script_notes(job, [safety_note, dialogue_note])
        _append_outro(job, segments)
        _finalize(job, jdir, segments, mode="concat")
        return
    if opts.get("mode") == "narration":
        segments, narration_audio, narration_subtitles = _narration_segments(job, jdir)
        _append_outro(job, segments)
        _finalize(job, jdir, segments, mode="narration",
                  narration_audio=narration_audio,
                  narration_subtitles=narration_subtitles)
        return
    if opts.get("mode") == "plot":
        segments, notes = prepare_plot_segments(job, jdir)
        _add_script_notes(job, notes)
        for segment in segments:
            segment.pop("_safe_start", None)
            segment.pop("_safe_end", None)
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

    if beat_dialogue.required(job):
        auto_remove = opts.get("enable_safety_audit") and opts.get("safety_action") == "auto_remove"
        safe_spans = {
            media["path"]: (safety_audit.safe_fragments(job, jdir, index, 0.0, float(media["duration"]))
                            if auto_remove else [(0.0, float(media["duration"]))])
            for index, media in enumerate(job["media"])
        }
        report_path = jdir / "work" / "beat_selection.json"
        job["artifacts"]["beat_selection"] = "work/beat_selection.json"
        try:
            segments, report = beat_dialogue.select_segments(
                job, highlights, windows, _subtitle_cues_by_src(job, jdir), safe_spans,
                beat_selection.VisualGuard(len(windows)), jdir,
                entries_by_src=_subtitle_entries_by_src(job, jdir),
            )
        except beat_dialogue.BeatDialogueError as exc:
            report_path.write_text(json.dumps(exc.report, ensure_ascii=False, indent=2), encoding="utf-8")
            raise
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        _add_script_notes(job, ["已按完整对白选择卡点片段，长对白连续占用多个节拍窗口"])
        _append_outro(job, segments)
        _finalize(job, jdir, segments, mode="beat")
        return

    # Reserve the entire candidate shot once selected, not just its used prefix.
    auto_remove = opts.get("enable_safety_audit") and opts.get("safety_action") == "auto_remove"
    pools = []
    for entry in highlights:
        pool = []
        for shot in entry["segments"]:
            start, end = float(shot["start"]), float(shot["end"])
            fragments = (safety_audit.safe_fragments(job, jdir, entry["video_index"], start, end)
                         if auto_remove else [(start, end)])
            for a, b in fragments:
                pool.append({**shot, "start": a, "end": b, "shot_start": start, "shot_end": end})
        pools.append(pool)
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
                shot_start, shot_end = seg["shot_start"], seg["shot_end"]
                if any(shot_start < old_end and shot_end > old_start for old_start, old_end in used_shots.get(src, [])):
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
                    used_shots.setdefault(src, []).append((shot_start, shot_end))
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
    # Candidates were filtered before selection, so no post-cut can shift beats.
    safety_note = "已从安全片段选镜头并保留完整节拍时长" if auto_remove else ""
    if abs(sum(s["duration"] for s in segments) - target) > 0.05:
        raise RuntimeError("卡点安全镜头时长不足，请增加素材或缩短目标时长")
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
    if opts.get("enable_safety_audit") and opts.get("safety_action") == "auto_remove":
        by_src = {media["path"]: i for i, media in enumerate(job.get("media") or [])}
        ranges = safety_audit.blocked_ranges(job, jdir)
        for segment in segments:
            if segment.get("outro"):
                continue
            start = float(segment["start"])
            end = start + float(segment["duration"])
            if any(safety_audit.intervals_overlap(start, end, a, b) for a, b in ranges.get(by_src[segment["src"]], [])):
                raise RuntimeError("成片安全复查未通过：最终画面仍包含已标记的风险区间")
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
