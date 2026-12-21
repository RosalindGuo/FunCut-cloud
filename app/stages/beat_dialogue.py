"""Select whole ASR cues while keeping beat-mode output duration exact."""
from bisect import bisect_right
from dataclasses import dataclass
import math
import time

from ..audio_options import source_audio_mode


MAX_SEARCH_STATES = 2048
MAX_SEARCH_SECONDS = 60
CONTINUATION_GAP_MS = 80


class BeatDialogueError(RuntimeError):
    def __init__(self, message: str, report: dict):
        super().__init__(message)
        self.report = report


def required(job: dict) -> bool:
    options = job.get("options") or {}
    return bool(options.get("enable_asr") and source_audio_mode(options) != "none"
                and any(media.get("has_audio") for media in job.get("media") or []))


def _milliseconds(value: float) -> int:
    return round(float(value) * 1000)


def _merge_cues(cues) -> list[tuple[int, int]]:
    result = []
    intervals = sorted((_milliseconds(a), _milliseconds(b)) for a, b in cues
                       if math.isfinite(a) and math.isfinite(b) and b > a)
    for start, end in intervals:
        # Touching cues still have a valid shared cut. Overlapping cues do not.
        if result and start < result[-1][1]:
            result[-1] = (result[-1][0], max(end, result[-1][1]))
        else:
            result.append((start, end))
    return result


def _continued_cues(entries) -> list[tuple[float, float]]:
    """Join tightly adjacent ASR chunks until their spoken sentence ends."""
    joined = []
    previous = None
    for start, end, text in sorted(entries):
        if not (math.isfinite(start) and math.isfinite(end) and end > start):
            continue
        if previous is not None:
            a, b, previous_text = previous
            tail = previous_text.rstrip().rstrip('\"\'”’」』)】]')
            finished = bool(tail and tail[-1] in ".!?。！？…;；")
            if not finished and 0 <= _milliseconds(start) - _milliseconds(b) <= CONTINUATION_GAP_MS:
                joined.append((a, end))
                previous = (a, end, str(text))
                continue
        previous = (start, end, str(text))
    return joined


def _subtract(regions, used) -> list[tuple[int, int]]:
    result = list(regions)
    for start, end in used:
        remaining = []
        for low, high in result:
            if end <= low or start >= high:
                remaining.append((low, high))
            else:
                if low < start:
                    remaining.append((low, start))
                if end < high:
                    remaining.append((end, high))
        result = remaining
    return result


def _cut_gaps(cues, low: int, high: int) -> list[tuple[int, int]]:
    """Closed intervals where a cut does not fall inside any ASR cue."""
    gaps = []
    cursor = low
    for start, end in cues:
        if end <= low:
            continue
        if start > high:
            break
        if cursor <= start:
            gaps.append((cursor, min(start, high)))
        cursor = max(cursor, end)
        if cursor > high:
            break
    if cursor <= high:
        gaps.append((cursor, high))
    return gaps


def _start_intervals(gaps, duration: int) -> list[tuple[int, int]]:
    """Intersect valid starts with valid ends shifted by the exact duration."""
    result = []
    first = second = 0
    while first < len(gaps) and second < len(gaps):
        a, b = gaps[first]
        c, d = gaps[second][0] - duration, gaps[second][1] - duration
        low, high = max(a, c), min(b, d)
        if low <= high:
            result.append((low, high))
        if b < d:
            first += 1
        elif d < b:
            second += 1
        else:
            first += 1
            second += 1
    return result


@dataclass
class _Source:
    index: int
    path: str
    cues: list[tuple[int, int]]
    regions: list[tuple[int, int]]
    shots: list[tuple[int, int]]


def _candidates(source: _Source, duration: int, used):
    feasible = []
    for low, high in _subtract(source.regions, used):
        if high - low >= duration:
            feasible.extend(_start_intervals(_cut_gaps(source.cues, low, high), duration))
    if not feasible:
        return
    feasible.sort()
    starts = [low for low, _high in feasible]
    cue_ends = [end for _start, end in source.cues]
    seen = set()
    for shot_start, shot_end in source.shots:
        for wanted in (shot_start, (shot_start + shot_end - duration) // 2, shot_end - duration):
            insertion = bisect_right(starts, wanted)
            for position in (insertion - 1, insertion):
                if not 0 <= position < len(feasible):
                    continue
                low, high = feasible[position]
                start = min(high, max(low, wanted))
                end = start + duration
                if start in seen or end <= shot_start or start >= shot_end:
                    continue
                seen.add(start)
                # A voiced source must contribute a whole cue, rather than
                # filling the requested duration only with its silent gaps.
                cue_index = bisect_right(cue_ends, start)
                if source.cues and (cue_index == len(source.cues) or source.cues[cue_index][0] >= end):
                    continue
                yield start, end


def select_segments(job: dict, highlights: list[dict], windows: list[float], cues_by_src: dict,
                    safe_spans_by_src: dict, guard, jdir, *, entries_by_src: dict | None = None) -> tuple[list[dict], dict]:
    """Use integral groups of beat windows, backtracking instead of cutting a cue."""
    report = {"dialogue_protection": True, "policy": "whole_asr_cues",
              "requested_duration": round(sum(windows), 3), "selected": [], "rejected": [],
              "subtitle_boundary_basis": {}, "text_continuations_merged": 0}
    shots_by_video = {entry["video_index"]: entry["segments"] for entry in highlights}
    sources = []
    missing = []
    for index, media in enumerate(job["media"]):
        path = media["path"]
        raw_cues = cues_by_src.get(path, [])
        entries = (entries_by_src or {}).get(path, [])
        continuations = _continued_cues(entries)
        cues = _merge_cues([*raw_cues, *continuations]) if media.get("has_audio") else []
        report["subtitle_boundary_basis"][path] = "text_and_timing" if entries else "timing_only"
        report["text_continuations_merged"] += len(continuations)
        if media.get("has_audio") and not cues:
            missing.append(index + 1)
            continue
        duration = _milliseconds(media["duration"])
        regions = [(max(0, _milliseconds(a)), min(duration, _milliseconds(b)))
                   for a, b in safe_spans_by_src[path] if b > a]
        shots = [(_milliseconds(shot["start"]), _milliseconds(shot["end"]))
                 for shot in shots_by_video.get(index, [])]
        if regions and shots:
            sources.append(_Source(index, path, cues, regions, shots))
    if missing:
        report["missing_subtitle_videos"] = missing
        report["skipped_unverified_videos"] = missing
    if not sources:
        if missing:
            raise BeatDialogueError("卡点对白保护缺少有效字幕时间轴，请重新识别字幕后再生成", report)
        raise BeatDialogueError("没有可用于完整对白卡点的安全高光片段", report)

    prefix = [0]
    for window in windows:
        prefix.append(prefix[-1] + _milliseconds(window))
    used = {source.path: [] for source in sources}
    selected = []
    states = 0
    started = time.monotonic()

    def check_budget():
        if states > MAX_SEARCH_STATES or time.monotonic() - started > MAX_SEARCH_SECONDS:
            report["checked"] = guard.checked
            raise BeatDialogueError("卡点完整对白选段达到处理上限，请调整目标时长或增加素材", report)

    def search(window_index: int, turn: int) -> bool:
        nonlocal states
        if window_index == len(windows):
            return True
        states += 1
        check_budget()
        # Prefer frequent cuts. Longer dialogue can consume several neighboring
        # windows, including the full remainder when shorter choices cannot fit.
        for next_window in range(window_index + 1, len(windows) + 1):
            check_budget()
            duration = prefix[next_window] - prefix[window_index]
            for offset in range(len(sources)):
                position = (turn + offset) % len(sources)
                source = sources[position]
                for start, end in _candidates(source, duration, used[source.path]):
                    try:
                        reason, frames = guard.check(jdir / source.path, start / 1000, duration / 1000)
                    except RuntimeError as exc:
                        report["checked"] = guard.checked
                        raise BeatDialogueError(str(exc), report) from exc
                    if reason != "accepted":
                        if len(report["rejected"]) < 256:
                            report["rejected"].append({"src": source.path, "start": start / 1000,
                                                       "end": end / 1000, "reason": reason})
                        continue
                    used[source.path].append((start, end))
                    guard.accepted.append(frames)
                    selected.append({"src": source.path, "start": start / 1000,
                                     "duration": duration / 1000, "ost": 1, "narration_text": None,
                                     "beat_windows": next_window - window_index})
                    if search(next_window, (position + 1) % len(sources)):
                        return True
                    selected.pop()
                    guard.accepted.pop()
                    used[source.path].pop()
        return False

    if not search(0, 0):
        raise BeatDialogueError(
            "完整对白无法在目标时长内组成不重复的安全卡点片段，请调整时长或增加素材；未截断对白", report)
    report["selected"] = [{"src": item["src"], "start": item["start"],
                           "end": round(item["start"] + item["duration"], 3),
                           "duration": item["duration"], "beat_windows": item["beat_windows"]}
                          for item in selected]
    report["checked"] = guard.checked
    report["search_states"] = states
    report["grouped_windows"] = sum(item["beat_windows"] - 1 for item in selected)
    return selected, report
