"""Shared quality policy and deterministic fixes for plot-mode edits.

Model prompts decide what story to tell. This module owns the measurable
constraints that must stay identical across analysis and script generation.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class PlotQualityPolicy:
    minimum_duration_ratio: float = 0.90
    maximum_duration_ratio: float = 1.10
    hook_max_seconds: float = 3.0
    minimum_segment_seconds: float = 1.5
    overlap_tolerance_seconds: float = 0.05
    ending_hook_minimum_score: int = 5

    def minimum_duration(self, target: float) -> float:
        return float(target) * self.minimum_duration_ratio

    def maximum_duration(self, target: float) -> float:
        return float(target) * self.maximum_duration_ratio


POLICY = PlotQualityPolicy()


ENDING_HOOK_WEIGHTS = {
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

SCRIPT_SCENE_IMPORTANCE = {
    "cliffhanger": 8,
    "climax": 6,
    "conflict": 5,
    "reversal": 5,
    "twist": 5,
    "reveal": 4,
    "shock": 4,
    "establish": 2,
    "setup": 2,
    "introduc": 2,
    "inciting": 2,
    "悬念": 8,
    "高潮": 6,
    "冲突": 5,
    "反转": 5,
    "揭露": 4,
    "铺垫": 2,
    "引入": 2,
}


def clip_duration(clip: dict) -> float:
    try:
        return max(0.0, float(clip["end"]) - float(clip["start"]))
    except (KeyError, TypeError, ValueError):
        return 0.0


def ending_hook_score(segment: dict) -> int:
    reason = str(segment.get("reason") or "").lower()
    return sum(weight for keyword, weight in ENDING_HOOK_WEIGHTS.items() if keyword in reason)


def scene_importance(segment: dict) -> int:
    reason = str(segment.get("reason") or "").lower()
    return sum(weight for keyword, weight in SCRIPT_SCENE_IMPORTANCE.items() if keyword in reason)


def narrative_quality_problems(plot: dict, policy: PlotQualityPolicy = POLICY) -> list[str]:
    segments = [seg for seg in (plot.get("segments") or []) if isinstance(seg, dict)]
    if not segments:
        return ["No usable story segments were selected."]
    final = segments[-1]
    latest_video = max(int(seg.get("video", 0)) for seg in segments)
    problems = []
    if int(final.get("video", 0)) != latest_video:
        problems.append("The ending jumps backward to an earlier source video instead of the latest narrative point.")
    if ending_hook_score(final) < policy.ending_hook_minimum_score:
        problems.append("The final segment is routine dialogue rather than an unresolved conflict, revelation, threat, or cliffhanger.")
    return problems


def validate_plot(
    plot: dict,
    media: list[dict],
    target: float,
    policy: PlotQualityPolicy = POLICY,
) -> list[str]:
    problems = []
    media_count = len(media)

    def check_clip(clip: dict, name: str, max_len: float | None = None) -> None:
        if not isinstance(clip, dict):
            problems.append(f"{name} is not an object")
            return
        video_index = clip.get("video")
        if not isinstance(video_index, int) or not (0 <= video_index < media_count):
            problems.append(f"{name}.video is invalid: {video_index!r}")
            return
        try:
            start, end = float(clip["start"]), float(clip["end"])
        except (KeyError, TypeError, ValueError):
            problems.append(f"{name} has invalid start/end")
            return
        media_duration = float(media[video_index]["duration"])
        if not (0 <= start < end <= media_duration + 0.5):
            problems.append(
                f"{name} time range is out of bounds: {start}-{end} / "
                f"video {video_index} {media_duration:.1f}s"
            )
        if end - start < 0.5:
            problems.append(f"{name} is too short: {end - start:.1f}s")
        if max_len and end - start > max_len + 0.51:
            problems.append(f"{name} exceeds {max_len}s: {end - start:.1f}s")

    check_clip(plot.get("hook"), "hook", max_len=policy.hook_max_seconds)
    segments = plot.get("segments")
    if not isinstance(segments, list) or not segments:
        problems.append("segments is empty")
        return problems

    for index, segment in enumerate(segments):
        check_clip(segment, f"segments[{index}]")

    story_total = sum(clip_duration(segment) for segment in segments if isinstance(segment, dict))
    hook = plot.get("hook")
    hook_duration = clip_duration(hook) if isinstance(hook, dict) else 0.0
    total = story_total + hook_duration
    minimum = policy.minimum_duration(target)
    maximum = policy.maximum_duration(target)
    if total < minimum:
        problems.append(
            f"total selected duration is too short: {total:.1f}s, "
            f"must be at least {minimum:.1f}s for target {target:.1f}s"
        )
    if total > maximum:
        problems.append(f"total selected duration is too long: {total:.1f}s, target {target:.1f}s")

    ordered = [segment for segment in segments if isinstance(segment, dict)]
    for previous, current in zip(ordered, ordered[1:]):
        try:
            same_video = int(previous["video"]) == int(current["video"])
            overlap_start = max(float(previous["start"]), float(current["start"]))
            overlap_end = min(float(previous["end"]), float(current["end"]))
            overlap = overlap_end - overlap_start > policy.overlap_tolerance_seconds
        except (KeyError, TypeError, ValueError):
            continue
        if same_video and overlap:
            problems.append(
                "selected ranges overlap in the same source video: "
                f"video {current['video']} {previous['start']}-{previous['end']} "
                f"and {current['start']}-{current['end']}"
            )
    return problems


def fit_selection_duration(
    plot: dict,
    media: list[dict],
    target: float,
    policy: PlotQualityPolicy = POLICY,
) -> tuple[dict, str]:
    """Fit model-selected ranges into the shared total duration budget."""
    segments = plot.get("segments")
    if not isinstance(segments, list):
        return plot, ""
    hook = plot.get("hook")
    hook_duration = clip_duration(hook) if isinstance(hook, dict) else 0.0
    budget = max(0.0, policy.maximum_duration(target) - hook_duration)
    fitted = []
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        try:
            video_index = int(segment["video"])
            start = max(0.0, float(segment["start"]))
            end = min(float(segment["end"]), float(media[video_index]["duration"]))
        except (KeyError, TypeError, ValueError, IndexError):
            fitted.append(segment)
            continue
        duration = end - start
        if duration <= 0:
            continue
        fixed_segment = dict(segment)
        fixed_segment.update({"video": video_index, "start": round(start, 3), "end": round(end, 3)})
        fitted.append(fixed_segment)

    total = sum(clip_duration(segment) for segment in fitted)
    if total <= budget + 0.01:
        return plot, ""

    dropped = 0
    trimmed = False
    minimum_story = max(0.0, policy.minimum_duration(target) - hook_duration)
    while total > budget + 0.01 and len(fitted) > 2:
        candidates = list(range(1, len(fitted) - 1))
        viable = [
            index for index in candidates
            if total - clip_duration(fitted[index]) >= minimum_story - 0.01
        ]
        if not viable:
            break
        drop_index = min(
            viable,
            key=lambda index: (scene_importance(fitted[index]), -clip_duration(fitted[index])),
        )
        total -= clip_duration(fitted[drop_index])
        fitted.pop(drop_index)
        dropped += 1

    if total > budget + 0.01 and len(fitted) > 1:
        candidates = list(range(0, len(fitted) - 1))
        trim_index = min(
            candidates,
            key=lambda index: (scene_importance(fitted[index]), -clip_duration(fitted[index])),
        )
        excess = total - budget
        current_duration = clip_duration(fitted[trim_index])
        remaining = current_duration - excess
        if remaining >= policy.minimum_segment_seconds:
            fitted[trim_index]["end"] = round(float(fitted[trim_index]["start"]) + remaining, 3)
            fitted[trim_index]["reason"] = (
                str(fitted[trim_index].get("reason") or "") + "（已为结尾钩子腾出时长）"
            )
            total = budget
            trimmed = True

    fixed = dict(plot)
    fixed["segments"] = fitted
    note = f"已按目标时长自动适配: 保留 {len(fitted)} 段"
    if dropped:
        note += f"，删除 {dropped} 段"
    if trimmed:
        note += "，裁剪 1 段"
    note += f"，剧情片段约 {total:.1f}s"
    return fixed, note


def fit_script_duration(
    target: float,
    segments: list[dict],
    policy: PlotQualityPolicy = POLICY,
) -> str:
    """Converge after subtitle alignment by dropping whole weak scenes only."""
    limit = policy.maximum_duration(target)
    removed = 0

    def total() -> float:
        return sum(float(segment.get("duration") or 0) for segment in segments if not segment.get("outro"))

    while total() > limit + 0.05 and len(segments) > 3:
        candidates = range(1, len(segments) - 1)
        drop_index = min(
            candidates,
            key=lambda index: (scene_importance(segments[index]), float(segments[index].get("duration") or 0)),
        )
        segments.pop(drop_index)
        removed += 1
    return f"为保持完整对白，已整段移除 {removed} 个次要场景" if removed else ""


def assert_script_duration(
    target: float,
    segments: list[dict],
    policy: PlotQualityPolicy = POLICY,
) -> None:
    """Reject visibly incomplete plot edits before the expensive render stage."""
    total = sum(float(segment.get("duration") or 0) for segment in segments if not segment.get("outro"))
    minimum = policy.minimum_duration(target)
    maximum = policy.maximum_duration(target)
    if total < minimum - 0.05:
        raise RuntimeError(
            f"剪辑脚本有效时长不足：{total:.1f}秒，目标{target:.1f}秒至少需要{minimum:.1f}秒；"
            "请重新生成剧情筛选结果"
        )
    if total > maximum + 0.05:
        raise RuntimeError(
            f"剪辑脚本有效时长超出范围：{total:.1f}秒，目标{target:.1f}秒最多允许{maximum:.1f}秒"
        )
