"""Plot-mode story analysis."""
import json
import math
import re
from pathlib import Path

import requests

from .. import jobstore
from ..config import settings
from . import zhuque_client
from .llm_json import parse_json_object


HTTP = requests.Session()
HTTP.trust_env = False

MAX_RETRIES = 2
HOOK_MAX = 3.0
MIN_SEG = 1.5
MAX_CANDIDATES_PER_VIDEO = 6
MAX_FALLBACK_VIDEOS = 3
MAX_SINGLE_PASS_CHARACTERS = 6500
MAX_SINGLE_PASS_VIDEOS = 4
MAX_GROUP_CHARACTERS = 3800
MAX_STORY_GROUPS = 3

_PROMPT_LINE = re.compile(
    r"^\[video\s+(\d+)\s+([0-9.]+)-([0-9.]+)\]\s*(.*)$"
)

PROMPT_TEMPLATE = """You are an expert short-drama highlight editor.

Below is subtitle dialogue with video indexes and source timestamps in seconds.
Create a highlight edit around {target} seconds that can be understood without narration.

Rules:
1. Output JSON only.
2. Select one strong hook: conflict, reversal, identity reveal, emotional collapse, or cliffhanger. Hook must be no more than 3 seconds.
3. Select story segments in narrative order. Segments may come from different videos, but the final edit must make sense.
4. Each story segment should be a complete scene of 3-10 seconds when possible.
5. Cut points must stay on subtitle sentence boundaries.
6. Total story-segment duration should be close to {target} seconds, preferably 80%-110%.
7. Do not jump backward inside the same video unless the segment is clearly a flashback.
8. Build one causal story, not a list of exciting but disconnected events. Avoid selecting two clips that repeat the same meeting, proposal, or reveal.
9. The final item in segments must be an unresolved conflict, revelation, threat, or question that works as a closing cliffhanger. Prefix its reason with "ENDING_HOOK:".

JSON format:
{{
  "plot_summary": "one sentence summary",
  "hook": {{"video": 0, "start": 12.0, "end": 14.5, "reason": "why this is a hook"}},
  "segments": [
    {{"video": 0, "start": 15.0, "end": 22.0, "reason": "why this segment matters"}}
  ]
}}

Subtitle timeline:
{subtitles}
"""

_SRT_TIME = re.compile(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})")


def _sec(t: tuple[str, str, str, str]) -> float:
    return int(t[0]) * 3600 + int(t[1]) * 60 + int(t[2]) + int(t[3]) / 1000


def _srt_to_prompt_lines(srt_text: str, video_index: int) -> str:
    lines = []
    blocks = re.split(r"\n\s*\n", srt_text.strip())
    for block in blocks:
        rows = [r.strip() for r in block.splitlines() if r.strip()]
        if len(rows) < 3:
            continue
        times = _SRT_TIME.findall(rows[1])
        if len(times) < 2:
            continue
        start, end = _sec(times[0]), _sec(times[1])
        text = " ".join(rows[2:])
        lines.append(f"[video {video_index} {start:.1f}-{end:.1f}] {text}")
    return "\n".join(lines)


def _call_llm(prompt: str) -> dict:
    resp = HTTP.post(
        f"{settings.llm.base_url}/chat/completions",
        headers={
            "Authorization": f"Bearer {settings.llm.api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": settings.llm.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": settings.llm.max_tokens,
            "temperature": 0.7,
            "response_format": {"type": "json_object"},
        },
        timeout=settings.llm.timeout,
    )
    if resp.status_code >= 400:
        try:
            detail = json.dumps(resp.json().get("error") or {}, ensure_ascii=False)[:300]
        except ValueError:
            detail = resp.text[:300]
        raise RuntimeError(f"LLM API {resp.status_code}: {detail}")
    return parse_json_object(resp.json()["choices"][0]["message"]["content"])


def _call_zhuque(
    target: float,
    subtitle_timeline: str,
    revision_issues: list[str] | None = None,
    previous_plot: dict | None = None,
    candidate_mode: bool = False,
) -> dict:
    if candidate_mode:
        runtime_prompt = f"""Analyze this chronological subset only.
Select a small number of coherent candidate scenes with original video indexes and timestamps.
Keep complete dialogue exchanges and include a strong unresolved ending candidate from the latest available video.
Return the JSON structure required by the system template. Candidate duration target: {int(target)} seconds.

Subtitle timeline:
{subtitle_timeline}"""
    else:
        runtime_prompt = f"""Runtime editing requirements:
- Build one clear causal storyline that an audience can follow without narration.
- Use source videos in upload order unless a later clip is explicitly needed as the closing hook.
- Do not repeat the same story event from different videos.
- Treat opening recap/preview subtitles as a separate summary layer. A recap may supply the opening hook, but do not mix recap exposition with later full scenes that repeat the same events.
- Prefer a small number of coherent scene blocks over many isolated exciting lines. Every transition must preserve the active character, conflict, or direct cause-and-effect.
- Select complete dialogue exchanges, not isolated one-line fragments. Prefer 3-10 second scenes.
- Every start and end must match the supplied subtitle sentence boundaries.
- The final segment must come from the latest narrative point and be a strong unresolved conflict, revelation, threat, or question. Never move an earlier recap or duplicated event to the end. Prefix its reason with ENDING_HOOK:.
- Avoid ending on routine action, logistics, greetings, or ordinary dialogue.
- Keep the total selected story duration close to {int(target)} seconds.

Subtitle timeline:
{subtitle_timeline}"""
    if revision_issues:
        runtime_prompt += "\n\nThe previous draft failed quality review:\n- " + "\n- ".join(revision_issues)
        if previous_plot:
            runtime_prompt += (
                "\n\nPrevious draft JSON:\n"
                + json.dumps(previous_plot, ensure_ascii=False)
                + "\nReturn a fully revised JSON result, not commentary."
            )
    return zhuque_client.call_text_task(
        settings.zhuque.highlight_task_code,
        {
            "target_duration_seconds": int(target),
            "subtitle_timeline": "Use the subtitle timeline provided in the user prompt.",
        },
        prompt=runtime_prompt,
        thinking="disabled",
        temperature=0.3,
        max_tokens=2500,
    )


def _validate(plot: dict, media: list[dict], target: float) -> list[str]:
    problems = []
    n = len(media)

    def check_clip(clip: dict, name: str, max_len: float | None = None) -> None:
        if not isinstance(clip, dict):
            problems.append(f"{name} is not an object")
            return
        vi = clip.get("video")
        if not isinstance(vi, int) or not (0 <= vi < n):
            problems.append(f"{name}.video is invalid: {vi!r}")
            return
        try:
            start, end = float(clip["start"]), float(clip["end"])
        except (KeyError, TypeError, ValueError):
            problems.append(f"{name} has invalid start/end")
            return
        duration = float(media[vi]["duration"])
        if not (0 <= start < end <= duration + 0.5):
            problems.append(f"{name} time range is out of bounds: {start}-{end} / video {vi} {duration:.1f}s")
        if end - start < 0.5:
            problems.append(f"{name} is too short: {end - start:.1f}s")
        if max_len and end - start > max_len + 0.51:
            problems.append(f"{name} exceeds {max_len}s: {end - start:.1f}s")

    check_clip(plot.get("hook"), "hook", max_len=HOOK_MAX)
    segments = plot.get("segments")
    if not isinstance(segments, list) or not segments:
        problems.append("segments is empty")
    else:
        for i, seg in enumerate(segments):
            check_clip(seg, f"segments[{i}]")
        total = sum(
            float(s.get("end", 0)) - float(s.get("start", 0))
            for s in segments
            if isinstance(s, dict)
        )
        if total < target * 0.6:
            problems.append(f"story segments are too short: {total:.1f}s, target {target:.1f}s")
        if total > target * 1.15:
            problems.append(f"story segments are too long: {total:.1f}s, target {target:.1f}s")
    return problems


def _normalize_clip(clip: dict) -> dict:
    fixed = dict(clip)
    fixed["video"] = int(fixed["video"])
    fixed["start"] = round(float(fixed["start"]), 3)
    fixed["end"] = round(float(fixed["end"]), 3)
    return fixed


def _normalize_plot(plot: dict) -> tuple[dict, str]:
    fixed = dict(plot)
    changed = False
    hook = fixed.get("hook")
    if isinstance(hook, dict):
        try:
            normalized = _normalize_clip(hook)
            changed = changed or normalized != hook
            fixed["hook"] = normalized
        except (KeyError, TypeError, ValueError):
            pass
    segments = fixed.get("segments")
    if isinstance(segments, list):
        normalized_segments = []
        for seg in segments:
            if not isinstance(seg, dict):
                normalized_segments.append(seg)
                continue
            try:
                normalized = _normalize_clip(seg)
                changed = changed or normalized != seg
                normalized_segments.append(normalized)
            except (KeyError, TypeError, ValueError):
                normalized_segments.append(seg)
        fixed["segments"] = normalized_segments
    return fixed, "已自动修正模型输出字段类型" if changed else ""


def _fit_hook(plot: dict, media: list[dict]) -> tuple[dict, str]:
    hook = plot.get("hook")
    if not isinstance(hook, dict):
        return plot, ""
    try:
        vi = int(hook["video"])
        start = max(0.0, float(hook["start"]))
        end = min(float(hook["end"]), float(media[vi]["duration"]))
    except (KeyError, TypeError, ValueError, IndexError):
        return plot, ""
    if end <= start:
        return plot, ""
    fixed = dict(plot)
    fixed_hook = dict(hook)
    fixed_hook["video"] = vi
    fixed_hook["start"] = round(start, 3)
    if end - start <= HOOK_MAX + 0.01:
        fixed_hook["end"] = round(end, 3)
        fixed["hook"] = fixed_hook
        return fixed, ""
    fixed_hook["end"] = round(start + HOOK_MAX, 3)
    fixed_hook["reason"] = str(fixed_hook.get("reason") or "") + "（已自动压缩钩子时长）"
    fixed["hook"] = fixed_hook
    return fixed, f"钩子已自动压缩到 {HOOK_MAX:.0f}s"


def _sort_segments_for_continuity(plot: dict) -> tuple[dict, str]:
    segments = plot.get("segments")
    if not isinstance(segments, list):
        return plot, ""
    sortable = [seg for seg in segments if isinstance(seg, dict)]
    ordered = sorted(sortable, key=lambda seg: (int(seg.get("video", 0)), float(seg.get("start", 0))))
    if ordered == segments:
        return plot, ""
    fixed = dict(plot)
    fixed["segments"] = ordered
    return fixed, "已按素材顺序校正剧情片段，避免同一素材内时间线回跳"


_ENDING_HOOK_WEIGHTS = {
    "ending_hook": 12,
    "cliffhanger": 8,
    "climax": 6,
    "conflict": 5,
    "reversal": 5,
    "twist": 5,
    "reveal": 4,
    "shock": 4,
    "confrontation": 4,
    "threat": 4,
    "悬念": 8,
    "高潮": 6,
    "冲突": 5,
    "反转": 5,
    "揭露": 4,
    "震惊": 4,
    "对峙": 4,
    "威胁": 4,
    "结尾钩子": 12,
}


def _ending_hook_score(seg: dict) -> int:
    reason = str(seg.get("reason") or "").lower()
    return sum(weight for keyword, weight in _ENDING_HOOK_WEIGHTS.items() if keyword in reason)


def _promote_ending_hook(plot: dict) -> tuple[dict, str]:
    """Promote a closing hook without jumping back to an earlier episode."""
    segments = plot.get("segments")
    if not isinstance(segments, list) or len(segments) < 2:
        return plot, ""

    valid_segments = [(index, seg) for index, seg in enumerate(segments) if isinstance(seg, dict)]
    if not valid_segments:
        return plot, ""
    latest_video = max(int(seg.get("video", 0)) for _index, seg in valid_segments)
    eligible = [
        (index, _ending_hook_score(seg))
        for index, seg in valid_segments
        if int(seg.get("video", 0)) == latest_video
    ]
    best_index, best_score = max(eligible, key=lambda item: item[1])
    if best_score < 5 or best_index == len(segments) - 1:
        return plot, ""
    fixed = dict(plot)
    reordered = list(segments)
    ending = reordered.pop(best_index)
    reordered.append(ending)
    fixed["segments"] = reordered
    return fixed, "已将强冲突/悬念片段调整为结尾钩子"


def _narrative_quality_problems(plot: dict) -> list[str]:
    segments = [seg for seg in (plot.get("segments") or []) if isinstance(seg, dict)]
    if not segments:
        return ["No usable story segments were selected."]
    final = segments[-1]
    latest_video = max(int(seg.get("video", 0)) for seg in segments)
    problems = []
    if int(final.get("video", 0)) != latest_video:
        problems.append("The ending jumps backward to an earlier source video instead of the latest narrative point.")
    if _ending_hook_score(final) < 5:
        problems.append("The final segment is routine dialogue rather than an unresolved conflict, revelation, threat, or cliffhanger.")
    return problems


def _fit_duration(plot: dict, media: list[dict], target: float) -> tuple[dict, str]:
    segments = plot.get("segments")
    if not isinstance(segments, list):
        return plot, ""
    budget = target * 1.10
    fitted = []
    total = 0.0
    dropped = 0
    trimmed = False
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        try:
            vi = int(seg["video"])
            start = max(0.0, float(seg["start"]))
            end = min(float(seg["end"]), float(media[vi]["duration"]))
        except (KeyError, TypeError, ValueError, IndexError):
            fitted.append(seg)
            continue
        dur = end - start
        if dur <= 0:
            continue
        remaining = budget - total
        if remaining <= 0:
            dropped += 1
            continue
        if dur > remaining:
            if remaining >= MIN_SEG:
                new_seg = dict(seg)
                new_seg["video"] = vi
                new_seg["start"] = round(start, 3)
                new_seg["end"] = round(start + remaining, 3)
                new_seg["reason"] = str(new_seg.get("reason") or "") + "（已按目标时长自动裁剪）"
                fitted.append(new_seg)
                total += remaining
                trimmed = True
            else:
                dropped += 1
            continue
        new_seg = dict(seg)
        new_seg["video"] = vi
        new_seg["start"] = round(start, 3)
        new_seg["end"] = round(end, 3)
        fitted.append(new_seg)
        total += dur
    if len(fitted) == len(segments) and not trimmed:
        return plot, ""
    fixed = dict(plot)
    fixed["segments"] = fitted
    note = f"已按目标时长自动适配: 保留 {len(fitted)} 段"
    if dropped:
        note += f"，删除 {dropped} 段"
    if trimmed:
        note += "，裁剪 1 段"
    note += f"，剧情片段约 {total:.1f}s"
    return fixed, note


def _prepare_plot(plot: dict, media: list[dict], target: float) -> tuple[dict, str, list[str]]:
    notes = []
    plot, note = _normalize_plot(plot)
    notes.append(note)
    plot, note = _fit_hook(plot, media)
    notes.append(note)
    plot, note = _sort_segments_for_continuity(plot)
    notes.append(note)
    plot, note = _fit_duration(plot, media, target)
    notes.append(note)
    plot, note = _promote_ending_hook(plot)
    notes.append(note)
    problems = _validate(plot, media, target)
    return plot, "；".join(note for note in notes if note), problems


def _clip_duration(clip: dict) -> float:
    try:
        return max(0.0, float(clip["end"]) - float(clip["start"]))
    except (KeyError, TypeError, ValueError):
        return 0.0


def _trim_candidate_plot(plot: dict, max_segments: int = MAX_CANDIDATES_PER_VIDEO) -> dict:
    fixed = dict(plot)
    segments = fixed.get("segments")
    if isinstance(segments, list):
        fixed["segments"] = segments[:max_segments]
    return fixed


def _force_candidate_video(plot: dict, video_index: int) -> dict:
    fixed = dict(plot)
    hook = fixed.get("hook")
    if isinstance(hook, dict):
        fixed_hook = dict(hook)
        fixed_hook["video"] = video_index
        fixed["hook"] = fixed_hook
    segments = fixed.get("segments")
    if isinstance(segments, list):
        fixed["segments"] = [
            {**seg, "video": video_index} if isinstance(seg, dict) else seg
            for seg in segments
        ]
    return fixed


def _candidate_lines(video_index: int, candidate: dict) -> list[str]:
    lines = []
    hook = candidate.get("hook")
    if isinstance(hook, dict):
        lines.append(
            f"[candidate hook video {video_index} {hook.get('start')}-{hook.get('end')}] "
            f"{hook.get('reason', '')}"
        )
    for idx, seg in enumerate(candidate.get("segments") or []):
        if not isinstance(seg, dict):
            continue
        lines.append(
            f"[candidate segment {idx + 1} video {video_index} {seg.get('start')}-{seg.get('end')} "
            f"duration {_clip_duration(seg):.1f}s] {seg.get('reason', '')}"
        )
    return lines


def _needs_grouped_analysis(parts_by_video: list[tuple[int, str]]) -> bool:
    total_characters = sum(len(timeline) for _video_index, timeline in parts_by_video)
    return (
        len(parts_by_video) > MAX_SINGLE_PASS_VIDEOS
        or total_characters > MAX_SINGLE_PASS_CHARACTERS
    )


def _partition_story_groups(parts_by_video: list[tuple[int, str]]) -> list[list[tuple[int, str]]]:
    """Split large inputs into a small number of contiguous story groups."""
    if not parts_by_video:
        return []
    total_characters = sum(len(timeline) for _video_index, timeline in parts_by_video)
    group_count = min(
        len(parts_by_video),
        MAX_STORY_GROUPS,
        max(2, math.ceil(total_characters / MAX_GROUP_CHARACTERS)),
    )
    if group_count <= 1:
        return [parts_by_video]

    groups = []
    current = []
    current_characters = 0
    remaining_characters = total_characters
    remaining_groups = group_count
    for item in parts_by_video:
        item_characters = len(item[1])
        ideal_group_size = remaining_characters / max(remaining_groups, 1)
        should_close = (
            current
            and len(groups) < group_count - 1
            and current_characters + item_characters > ideal_group_size * 1.15
        )
        if should_close:
            groups.append(current)
            remaining_characters -= current_characters
            remaining_groups -= 1
            current = []
            current_characters = 0
        current.append(item)
        current_characters += item_characters
    if current:
        groups.append(current)
    return groups


def _compact_candidate_timeline(
    parts_by_video: list[tuple[int, str]],
    candidates: list[dict],
) -> str:
    """Keep original subtitle cues that overlap model-selected candidate scenes."""
    selected_ranges: dict[int, list[tuple[float, float]]] = {}
    for candidate in candidates:
        clips = [candidate.get("hook"), *(candidate.get("segments") or [])]
        for clip in clips:
            if not isinstance(clip, dict):
                continue
            try:
                video_index = int(clip["video"])
                start = float(clip["start"])
                end = float(clip["end"])
            except (KeyError, TypeError, ValueError):
                continue
            selected_ranges.setdefault(video_index, []).append((start, end))

    compact_lines = []
    seen = set()
    for _video_index, timeline in parts_by_video:
        for line in timeline.splitlines():
            match = _PROMPT_LINE.match(line.strip())
            if not match:
                continue
            video_index = int(match.group(1))
            cue_start = float(match.group(2))
            cue_end = float(match.group(3))
            overlaps = any(
                cue_end > selected_start and cue_start < selected_end
                for selected_start, selected_end in selected_ranges.get(video_index, [])
            )
            if overlaps and line not in seen:
                compact_lines.append(line)
                seen.add(line)
    return "\n".join(compact_lines)


def _compress_timeline(timeline: str, max_block_seconds: float = 12.0) -> str:
    """Merge adjacent subtitle cues into scene-sized lines without dropping dialogue."""
    blocks = []
    current = None
    for raw_line in timeline.splitlines():
        match = _PROMPT_LINE.match(raw_line.strip())
        if not match:
            continue
        cue = {
            "video": int(match.group(1)),
            "start": float(match.group(2)),
            "end": float(match.group(3)),
            "text": match.group(4).strip(),
        }
        can_merge = (
            current
            and cue["video"] == current["video"]
            and cue["start"] - current["end"] <= 1.2
            and cue["end"] - current["start"] <= max_block_seconds
            and len(current["text"]) + len(cue["text"]) <= 260
        )
        if can_merge:
            current["end"] = cue["end"]
            current["text"] = f"{current['text']} {cue['text']}".strip()
        else:
            if current:
                blocks.append(current)
            current = cue
    if current:
        blocks.append(current)
    return "\n".join(
        f"[video {block['video']} {block['start']:.1f}-{block['end']:.1f}] {block['text']}"
        for block in blocks
    )


def _deterministic_candidate_merge(candidates: list[dict], media: list[dict], target: float) -> dict:
    all_segments = []
    hook = None
    for candidate in candidates:
        cand_hook = candidate.get("hook")
        if isinstance(cand_hook, dict) and hook is None:
            hook = cand_hook
        for seg in candidate.get("segments") or []:
            if isinstance(seg, dict):
                all_segments.append(seg)
    all_segments.sort(key=lambda s: (int(s.get("video", 0)), float(s.get("start", 0))))
    plot = {
        "plot_summary": "系统已基于候选高光片段自动合成剪辑结构。",
        "hook": hook or (all_segments[0] if all_segments else {}),
        "segments": all_segments,
    }
    plot, _note, _problems = _prepare_plot(plot, media, target)
    return plot


def _zhuque_single_pass(parts_by_video: list[tuple[int, str]], job: dict, target: float) -> tuple[dict, str]:
    subtitle_timeline = "\n".join(timeline for _video_index, timeline in parts_by_video)
    previous_plot = None
    revision_issues = None
    for attempt in range(2):
        job["stages"]["plot_analysis"]["message"] = (
            "剧情筛选：单次分析中" if attempt == 0 else "剧情筛选：质量复核修订中"
        )
        jobstore.save(job)
        jobstore.add_usage(job, "zhuque_llm_requests", 1)
        jobstore.add_usage(job, "zhuque_llm_prompt_characters", len(subtitle_timeline))
        plot = _call_zhuque(target, subtitle_timeline, revision_issues, previous_plot)
        plot, note, problems = _prepare_plot(plot, job["media"], target)
        quality_problems = _narrative_quality_problems(plot)
        if not problems and not quality_problems:
            status = "单次剧情分析完成" if attempt == 0 else "剧情分析经质量复核后完成"
            return plot, status + (f"；{note}" if note else "")
        previous_plot = plot
        revision_issues = problems[:5] + quality_problems[:3]
    raise RuntimeError("剧情质量校验未通过: " + "; ".join((revision_issues or [])[:5]))


def _select_fallback_parts(parts_by_video: list[tuple[int, str]], limit: int = MAX_FALLBACK_VIDEOS) -> list[tuple[int, str]]:
    if len(parts_by_video) <= limit:
        return parts_by_video
    ranked = sorted(parts_by_video, key=lambda item: len(item[1]), reverse=True)
    return sorted(ranked[:limit], key=lambda item: item[0])


def _zhuque_two_pass(parts_by_video: list[tuple[int, str]], job: dict, target: float) -> tuple[dict, str]:
    story_groups = _partition_story_groups(parts_by_video)
    candidates = []
    total_characters = sum(len(timeline) for _video_index, timeline in parts_by_video)
    group_errors = []
    for position, group in enumerate(story_groups, start=1):
        timeline = _compress_timeline(
            "\n".join(part_timeline for _video_index, part_timeline in group)
        )
        job["stages"]["plot_analysis"]["message"] = (
            f"剧情筛选：分组分析 {position}/{len(story_groups)}"
        )
        jobstore.save(job)
        group_share = len(timeline) / max(total_characters, 1)
        group_target = max(15, min(24, target * group_share * 1.1))
        jobstore.add_usage(job, "zhuque_llm_requests", 1)
        jobstore.add_usage(job, "zhuque_llm_prompt_characters", len(timeline))
        try:
            candidate = _call_zhuque(group_target, timeline, candidate_mode=True)
            candidate, _note, problems = _prepare_plot(candidate, job["media"], group_target)
        except Exception as exc:
            group_errors.append(f"第 {position} 组: {exc}")
            continue
        structural_problems = [
            problem for problem in problems
            if not problem.startswith("story segments are too ")
        ]
        if structural_problems:
            group_errors.append(f"第 {position} 组: {'; '.join(structural_problems[:2])}")
            continue
        candidate = _trim_candidate_plot(candidate)
        candidates.append(candidate)

    compact_timeline = _compact_candidate_timeline(parts_by_video, candidates)
    if not compact_timeline.strip():
        details = "；".join(group_errors[:3])
        raise RuntimeError("朱雀分组分析未返回可用候选片段" + (f"：{details}" if details else ""))

    previous_plot = None
    revision_issues = None
    for attempt in range(2):
        job["stages"]["plot_analysis"]["message"] = (
            "剧情筛选：全局剧情整合"
            if attempt == 0 else "剧情筛选：全局质量复核"
        )
        jobstore.save(job)
        jobstore.add_usage(job, "zhuque_llm_requests", 1)
        jobstore.add_usage(job, "zhuque_llm_prompt_characters", len(compact_timeline))
        plot = _call_zhuque(target, compact_timeline, revision_issues, previous_plot)
        plot, note, problems = _prepare_plot(plot, job["media"], target)
        quality_problems = _narrative_quality_problems(plot)
        if not problems and not quality_problems:
            status = (
                f"分组剧情分析完成：{len(story_groups)} 组候选经全局整合"
                + (f"；{note}" if note else "")
            )
            if group_errors:
                status += f"；{len(group_errors)} 组候选已跳过"
            return plot, status
        previous_plot = plot
        revision_issues = problems[:5] + quality_problems[:3]
    raise RuntimeError("全局剧情质量校验未通过: " + "; ".join((revision_issues or [])[:5]))


def _direct_analysis(parts_by_video: list[tuple[int, str]], job: dict, target: float) -> tuple[dict, str]:
    subtitle_timeline = "\n".join(timeline for _video_index, timeline in parts_by_video)
    prompt = PROMPT_TEMPLATE.format(target=int(target), subtitles=subtitle_timeline)
    last_problems: list[str] = []
    for attempt in range(MAX_RETRIES + 1):
        job["stages"]["plot_analysis"]["message"] = f"剧情筛选：分析 {attempt + 1}/{MAX_RETRIES + 1}"
        jobstore.save(job)
        attempt_prompt = prompt
        if last_problems:
            attempt_prompt += "\n\nFix these validation problems:\n- " + "\n- ".join(last_problems[:5])
        try:
            jobstore.add_usage(job, "aliyun_llm_requests", 1)
            jobstore.add_usage(job, "aliyun_llm_prompt_characters", len(attempt_prompt))
            plot = _call_llm(attempt_prompt)
        except (json.JSONDecodeError, KeyError) as exc:
            last_problems = [f"LLM did not return valid JSON: {exc}"]
            continue
        plot, notes, last_problems = _prepare_plot(plot, job["media"], target)
        if not last_problems:
            return plot, notes
    raise RuntimeError("LLM 输出校验未通过: " + "; ".join(last_problems[:5]))


def _zhuque_hybrid_analysis(parts_by_video: list[tuple[int, str]], job: dict, target: float) -> tuple[dict, str]:
    if _needs_grouped_analysis(parts_by_video):
        job["stages"]["plot_analysis"]["message"] = "素材较长，启用分组剧情分析"
        jobstore.save(job)
        return _zhuque_two_pass(parts_by_video, job, target)
    try:
        return _zhuque_single_pass(parts_by_video, job, target)
    except Exception as exc:
        if "剧情质量校验未通过" in str(exc):
            raise
        job["stages"]["plot_analysis"]["message"] = "单次分析未通过，切换分段兜底"
        jobstore.save(job)
        plot, note = _zhuque_two_pass(parts_by_video, job, target)
        return plot, f"单次分析未通过：{exc}；{note}"


def run(job: dict, jdir: Path) -> None:
    srt_map = job["artifacts"].get("subtitles") or {}
    parts_by_video = []
    for key in sorted(srt_map, key=int):
        srt_text = (jdir / srt_map[key]).read_text(encoding="utf-8")
        timeline = _srt_to_prompt_lines(srt_text, int(key))
        if timeline:
            parts_by_video.append((int(key), timeline))
    if not parts_by_video:
        raise RuntimeError("素材中没有识别到任何对白，剧情模式无法工作；请改用卡点混剪模式")

    target = float(job["options"].get("target_duration") or 30)
    if zhuque_client.configured(settings.zhuque.highlight_task_code):
        plot, notes = _zhuque_hybrid_analysis(parts_by_video, job, target)
    else:
        plot, notes = _direct_analysis(parts_by_video, job, target)

    out = jdir / "work" / "plot.json"
    out.write_text(json.dumps(plot, ensure_ascii=False, indent=2), encoding="utf-8")
    job["artifacts"]["plot"] = "work/plot.json"
    summary = f"钩子1个 + 剧情片段{len(plot['segments'])}个 | {plot.get('plot_summary', '')[:60]}"
    job["stages"]["plot_analysis"]["message"] = notes or summary
