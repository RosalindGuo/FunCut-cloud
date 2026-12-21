"""Offline regressions for dialogue-bearing beat-mode source cuts."""
import json
from pathlib import Path
import shutil
from unittest.mock import patch
import wave

import numpy as np
import pytest

from app.stages import beat_dialogue, beat_selection, script
from app import ffmpeg_util, jobstore
from app.stages import render


class Guard:
    def __init__(self, verdict=None):
        self.accepted = []
        self.checked = 0
        self.calls = []
        self.verdict = verdict or (lambda *_args: "accepted")

    def check(self, path, start, duration):
        self.checked += 1
        self.calls.append((str(path), start, duration))
        return self.verdict(path, start, duration), np.ones((3, 1024))


def select(cues, *, windows=(2, 2, 2, 2), duration=24, regions=None, shots=None, guard=None):
    media = [{"path": "v0.mp4", "duration": duration, "has_audio": True}]
    highlights = [{"video_index": 0, "segments": shots or [{"start": 0, "end": duration}]}]
    guard = guard or Guard()
    result, report = beat_dialogue.select_segments(
        {"media": media}, highlights, list(windows), {"v0.mp4": cues},
        {"v0.mp4": regions or [(0, duration)]}, guard, Path("."),
    )
    return result, report, guard


def assert_whole_cues(segments, cues_by_src):
    for segment in segments:
        start = round(segment["start"] * 1000)
        end = start + round(segment["duration"] * 1000)
        cues = cues_by_src[segment["src"]]
        for a, b in cues:
            a, b = round(a * 1000), round(b * 1000)
            assert not a < start < b
            assert not a < end < b
            if a < end and b > start:
                assert start <= a and end >= b


def test_long_dialogue_joins_windows_and_can_cross_scene_boundaries():
    cues = [(0.4, 6.7)]
    segments, report, _guard = select(cues, duration=8,
        shots=[{"start": 0, "end": 3}, {"start": 3, "end": 5}, {"start": 5, "end": 8}])
    assert len(segments) == 1
    assert segments[0]["duration"] == 8
    assert segments[0]["beat_windows"] == 4
    assert report["grouped_windows"] == 3
    assert_whole_cues(segments, {"v0.mp4": cues})


def test_remainder_cannot_cut_a_long_line_to_fill_target():
    cues = [(0, 2), (3, 8)]
    segments, _report, _guard = select(cues, windows=(2, 2, 2), duration=8)
    assert sum(item["duration"] for item in segments) == 6
    assert_whole_cues(segments, {"v0.mp4": cues})
    assert not any(item["start"] == 3 and item["duration"] < 5 for item in segments)


def test_impossible_target_fails_instead_of_dropping_or_truncating_voice():
    with pytest.raises(beat_dialogue.BeatDialogueError, match="完整对白无法"):
        select([(0, 7)], windows=(2, 2, 2), duration=7)


def test_overlapping_cues_are_protected_as_one_union():
    cues = [(0, 3), (2, 5)]
    segments, _report, _guard = select(cues, windows=(2, 2, 2), duration=6)
    assert len(segments) == 1
    assert_whole_cues(segments, {"v0.mp4": cues})


def test_touching_cues_can_cut_at_the_shared_boundary():
    cues = [(0, 2), (2, 4), (4, 6)]
    segments, _report, _guard = select(cues, windows=(2, 2, 2), duration=6)
    assert [item["duration"] for item in segments] == [2, 2, 2]
    assert_whole_cues(segments, {"v0.mp4": cues})


def test_dense_short_cues_keep_speech_and_exact_noninteger_duration():
    cues = [(index * 0.71, index * 0.71 + 0.65) for index in range(140)]
    windows = [1.419] * 8 + [1.448]
    segments, _report, _guard = select(cues, windows=windows, duration=100)
    assert sum(item["duration"] for item in segments) == pytest.approx(sum(windows), abs=0.001)
    assert_whole_cues(segments, {"v0.mp4": cues})
    for item in segments:
        assert any(a < item["start"] + item["duration"] and b > item["start"] for a, b in cues)


def test_risk_inside_a_line_discards_the_whole_line():
    cues = [(0, 5), (7, 9)]
    segments, _report, _guard = select(cues, windows=(2,), duration=10, regions=[(0, 2), (4, 10)])
    assert len(segments) == 1
    assert segments[0]["start"] == 7
    assert segments[0]["duration"] == 2
    assert_whole_cues(segments, {"v0.mp4": cues})


def test_visual_rejection_uses_a_different_whole_line():
    guard = Guard(lambda _path, start, _duration: "blank" if start < 4 else "accepted")
    cues = [(0, 2), (4, 6)]
    segments, report, _guard = select(cues, windows=(2,), duration=6, guard=guard)
    assert segments[0]["start"] == 4
    assert report["rejected"][0]["reason"] == "blank"
    assert_whole_cues(segments, {"v0.mp4": cues})


def test_selected_source_ranges_never_overlap_even_with_one_long_shot():
    cues = [(index, index + 0.8) for index in range(20)]
    segments, _report, _guard = select(cues, windows=(2, 2, 2, 2), duration=20)
    for index, first in enumerate(segments):
        for second in segments[index + 1:]:
            assert first["start"] + first["duration"] <= second["start"] or second["start"] + second["duration"] <= first["start"]
    assert_whole_cues(segments, {"v0.mp4": cues})


def test_missing_subtitles_fail_clearly_without_visual_decoding():
    guard = Guard()
    with pytest.raises(beat_dialogue.BeatDialogueError, match="缺少有效字幕") as caught:
        select([], guard=guard)
    assert caught.value.report["missing_subtitle_videos"] == [1]
    assert guard.checked == 0


def test_missing_subtitles_skip_only_the_unverified_source():
    media = [{"path": "unknown.mp4", "duration": 6, "has_audio": True},
             {"path": "known.mp4", "duration": 6, "has_audio": True}]
    segments, report = beat_dialogue.select_segments(
        {"media": media}, [{"video_index": i, "segments": [{"start": 0, "end": 6}]} for i in range(2)],
        [2, 2, 2], {"known.mp4": [(0, 2), (2, 4), (4, 6)]},
        {item["path"]: [(0, 6)] for item in media}, Guard(), Path("."),
    )
    assert {item["src"] for item in segments} == {"known.mp4"}
    assert report["skipped_unverified_videos"] == [1]


def test_visual_rejections_can_reach_the_thirteenth_admissible_shot():
    cues = [(index * 4 + 0.1, index * 4 + 1.9) for index in range(13)]
    shots = [{"start": index * 4, "end": index * 4 + 2} for index in range(13)]
    guard = Guard(lambda _path, start, _duration: "accepted" if start >= 48 else "blank")
    segments, _report, _guard = select(cues, windows=(2,), duration=50, shots=shots, guard=guard)
    assert segments[0]["start"] == 48
    assert guard.checked > 12


def test_adjacent_unfinished_asr_chunks_are_kept_as_a_whole_phrase():
    job = {"media": [{"path": "v0.mp4", "duration": 6, "has_audio": True}]}
    cues = [(0, 2), (2.04, 4), (4, 6)]
    segments, report = beat_dialogue.select_segments(
        job, [{"video_index": 0, "segments": [{"start": 0, "end": 6}]}], [2, 2, 2],
        {"v0.mp4": cues}, {"v0.mp4": [(0, 6)]}, Guard(), Path("."),
        entries_by_src={"v0.mp4": [(0, 2, "When she came home"), (2.04, 4, "he was gone."), (4, 6, "She called him.")]},
    )
    assert any(item["duration"] == 4 for item in segments)
    assert report["text_continuations_merged"] == 1
    assert report["subtitle_boundary_basis"]["v0.mp4"] == "text_and_timing"
    assert_whole_cues(segments, {"v0.mp4": [(0, 4), (4, 6)]})


def test_completed_punctuated_cues_do_not_merge_across_a_shared_boundary():
    assert beat_dialogue._continued_cues([(0, 2, 'Finished.”'), (2, 4, "Next sentence.")]) == []


def test_search_backtracks_an_early_clip_that_strands_the_remaining_windows():
    guard = Guard()
    cues = [(index, index + 1) for index in range(7)]
    segments, report, _guard = select(cues, windows=(2, 4, 1), duration=7,
        shots=[{"start": 2, "end": 4}, {"start": 0, "end": 7}], guard=guard)
    assert guard.calls[0][1:] == (2, 2)
    assert report["search_states"] > len(segments)
    assert len(guard.accepted) == len(segments)
    assert sum(item["duration"] for item in segments) == 7
    assert_whole_cues(segments, {"v0.mp4": cues})


def test_candidate_cannot_bridge_a_safety_hole_even_when_both_cuts_are_safe():
    with pytest.raises(beat_dialogue.BeatDialogueError, match="完整对白无法"):
        select([(1, 7)], windows=(2, 2, 2), duration=8, regions=[(0, 4), (5, 8)])


def test_planning_without_admissible_candidates_is_time_bounded():
    guard = Guard()
    with patch.object(beat_dialogue.time, "monotonic", side_effect=[0, 0, 61]):
        with pytest.raises(beat_dialogue.BeatDialogueError, match="处理上限"):
            select([(0, 7)], windows=(2,), duration=7, guard=guard)
    assert guard.checked == 0


@pytest.mark.parametrize("source,asr,audio,expected", [
    ("vocals", True, True, True), ("original", True, True, True),
    ("none", True, True, False), ("vocals", False, True, False),
    ("vocals", True, False, False),
])
def test_only_requested_audible_beat_inputs_use_dialogue_selection(source, asr, audio, expected):
    job = {"options": {"mode": "beat", "source_audio": source, "enable_asr": asr},
           "media": [{"has_audio": audio}]}
    assert beat_dialogue.required(job) is expected


@pytest.fixture
def job_files(tmp_path):
    (tmp_path / "work").mkdir()
    job = {"options": {"mode": "beat", "target_duration": 8, "source_audio": "vocals", "enable_asr": True},
           "inputs": {"bgm": "bgm.mp3"}, "media": [{"path": "v0.mp4", "duration": 8, "has_audio": True}],
           "artifacts": {"highlights": "work/highlights.json", "beats": "work/beats.json", "bgm_duration": 10,
                         "subtitles": {"0": "work/subtitle_0.srt"}}, "stages": {"script": {}}}
    (tmp_path / "work/highlights.json").write_text(json.dumps([{"video_index": 0,
        "segments": [{"start": 0, "end": 3}, {"start": 3, "end": 8}]}]))
    (tmp_path / "work/beats.json").write_text(json.dumps({"beats": list(range(12))}))
    (tmp_path / "work/subtitle_0.srt").write_text("1\n00:00:00,400 --> 00:00:06,700\nA complete spoken line.\n")
    return job, tmp_path


def test_script_uses_asr_boundaries_then_appends_unchanged_outro(job_files):
    job, root = job_files
    job["inputs"]["outro"] = "outro.mp4"
    job["artifacts"]["outro_info"] = {"duration": 2}
    with patch.object(beat_selection, "VisualGuard", return_value=Guard()):
        script.run(job, root)
    out = json.loads((root / job["artifacts"]["script"]).read_text())
    assert [item["duration"] for item in out["segments"]] == [8, 2]
    assert out["segments"][-1]["outro"] is True
    assert out["total_duration"] == 10
    report = json.loads((root / job["artifacts"]["beat_selection"]).read_text())
    assert report["dialogue_protection"] is True and report["grouped_windows"] == 3


def test_script_stores_a_failure_report_instead_of_successful_partial_output(job_files):
    job, root = job_files
    job["artifacts"]["subtitles"] = {}
    with patch.object(beat_selection, "VisualGuard", return_value=Guard()):
        with pytest.raises(beat_dialogue.BeatDialogueError, match="缺少有效字幕"):
            script.run(job, root)
    report = json.loads((root / job["artifacts"]["beat_selection"]).read_text())
    assert report["missing_subtitle_videos"] == [1]
    assert "script" not in job["artifacts"]


def test_visual_budget_failure_is_recorded_as_a_controlled_dialogue_failure(job_files):
    job, root = job_files
    guard = Guard()
    guard.check = lambda *_args: (_ for _ in ()).throw(RuntimeError("卡点画面筛选达到处理上限"))
    with patch.object(beat_selection, "VisualGuard", return_value=guard):
        with pytest.raises(beat_dialogue.BeatDialogueError, match="处理上限"):
            script.run(job, root)
    assert (root / job["artifacts"]["beat_selection"]).is_file()
    assert "script" not in job["artifacts"]


@pytest.mark.parametrize("options,audio", [({"source_audio": "none"}, True),
    ({"enable_asr": False}, True), ({}, False)])
def test_legacy_selection_does_not_read_subtitles_or_call_dialogue_helper(job_files, options, audio):
    job, root = job_files
    job["options"].update(options)
    job["media"][0]["has_audio"] = audio
    (root / "work/highlights.json").write_text(json.dumps([{"video_index": 0,
        "segments": [{"start": index, "end": index + 2} for index in (0, 2, 4, 6)]}]))
    with patch.object(beat_selection, "VisualGuard", return_value=Guard()), \
         patch.object(script, "_subtitle_cues_by_src", side_effect=AssertionError("legacy path")), \
         patch.object(beat_dialogue, "select_segments", side_effect=AssertionError("legacy path")):
        script.run(job, root)
    out = json.loads((root / job["artifacts"]["script"]).read_text())
    assert [item["duration"] for item in out["segments"]] == [2, 2, 2, 2]
    assert out["total_duration"] == 8


def test_actual_report_timing_fixture_has_no_internal_speech_cuts_and_keeps_speech():
    fixture = Path(__file__).parent / "fixtures" / "beat_dialogue_report_timings.json"
    data = json.loads(fixture.read_text(encoding="utf-8"))
    windows = script._beat_windows(script._loop_beats_for_target(
        data["beats"], data["bgm_duration"], data["options"]["target_duration"]), data["options"]["target_duration"])
    segments, report = beat_dialogue.select_segments(
        data, data["highlights"], windows, data["cues"],
        {media["path"]: [(0, media["duration"])] for media in data["media"]}, Guard(), Path("."),
    )
    assert len(segments) > 1
    assert sum(item["duration"] for item in segments) == pytest.approx(40, abs=0.001)
    assert_whole_cues(segments, data["cues"])
    assert all(any(a < item["start"] + item["duration"] and b > item["start"] for a, b in data["cues"][item["src"]])
               for item in segments)
    assert report["search_states"] < 100


def test_synthetic_vocal_track_keeps_the_full_utterance_through_real_render(job_files, monkeypatch):
    executable = ffmpeg_util.ffmpeg_exe()
    if not (Path(executable).is_file() or shutil.which(executable)):
        pytest.skip("Local FFmpeg is unavailable")
    job, root = job_files
    (root / "output").mkdir()
    job["inputs"]["bgm"] = None
    job["stages"]["render"] = {}
    job["artifacts"]["vocals"] = {"0": "work/vocals_0.wav"}
    # The source audio is silent. Only the separate vocal stem contains the
    # utterance marker, from 0.4 to 6.7 seconds, matching the subtitle fixture.
    ffmpeg_util.run(["-f", "lavfi", "-i", "color=c=blue:s=160x90:r=24:d=8",
                     "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                     "-t", "8", "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
                     "-c:a", "aac", str(root / "v0.mp4")], desc="Synthetic dialogue video", timeout=30)
    ffmpeg_util.run(["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=6.3",
                     "-af", "adelay=400,apad=whole_dur=8", "-t", "8", "-ac", "2",
                     "-c:a", "pcm_s16le", str(root / "work/vocals_0.wav")],
                    desc="Synthetic vocal marker", timeout=30)
    with patch.object(beat_selection, "VisualGuard", return_value=Guard()):
        script.run(job, root)
    script_path = root / job["artifacts"]["script"]
    plan = json.loads(script_path.read_text())
    plan["target"] = {"w": 160, "h": 90, "fps": 24}
    script_path.write_text(json.dumps(plan))
    monkeypatch.setenv("CLIPFLOW_RENDER_PROFILE", "low_resource")
    with patch.object(jobstore, "save"):
        render.run(job, root)
    final = root / job["artifacts"]["final"]
    assert ffmpeg_util.probe(final)["duration"] == pytest.approx(8, abs=1 / 24 + 0.02)
    decoded = root / "work/decoded.wav"
    ffmpeg_util.run(["-i", str(final), "-vn", "-c:a", "pcm_s16le", str(decoded)],
                    desc="Decode synthetic vocal result", timeout=30)
    with wave.open(str(decoded), "rb") as audio:
        rate = audio.getframerate()
        samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2").reshape(-1, audio.getnchannels()) / 32768

    def rms(start, end):
        return float(np.sqrt(np.mean(samples[round(start * rate):round(end * rate)] ** 2)))

    assert rms(0.5, 0.65) > 0.005
    assert rms(6.55, 6.65) > 0.005
    assert rms(0, 0.2) < 0.0005
    assert rms(7.2, 7.6) < 0.0005


@pytest.mark.parametrize("dedupe", [False, True])
def test_fractional_beat_windows_preserve_final_voice_marker_through_render(tmp_path, dedupe):
    executable = ffmpeg_util.ffmpeg_exe()
    if not (Path(executable).is_file() or shutil.which(executable)):
        pytest.skip("Local FFmpeg is unavailable")
    root = tmp_path
    (root / "work").mkdir()
    (root / "output").mkdir()
    ffmpeg_util.run(["-f", "lavfi", "-i", "color=c=blue:s=160x90:r=24:d=80",
                     "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "80",
                     "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast", "-c:a", "aac",
                     str(root / "v0.mp4")], desc="Fractional beat video", timeout=30)
    # Only the final 0.219 seconds of the last selected source range have sound.
    # Per-clip frame rounding used to extend the timeline by 1.062 seconds;
    # the final target-duration cap then removed this marker completely.
    ffmpeg_util.run(["-f", "lavfi", "-i", "sine=frequency=880:sample_rate=44100:duration=0.219",
                     "-af", "adelay=79200,apad=whole_dur=80", "-t", "80", "-ac", "2",
                     "-c:a", "pcm_s16le", str(root / "work/vocals.wav")],
                    desc="Final spoken marker", timeout=30)
    segments = [{"src": "v0.mp4", "start": index * 3, "duration": 1.419, "ost": 1, "beat_windows": 1}
                for index in range(27)]
    plan = {"mode": "beat", "target": {"w": 160, "h": 90, "fps": 24}, "segments": segments,
            "total_duration": 38.313, "bgm": None}
    (root / "work/script.json").write_text(json.dumps(plan))
    job = {"options": {"mode": "beat", "source_audio": "vocals", "dedupe_enabled": dedupe,
                       "dedupe_frame_sample": "medium"}, "inputs": {"bgm": None},
           "media": [{"path": "v0.mp4", "duration": 80, "has_audio": True}],
           "artifacts": {"script": "work/script.json", "vocals": {"0": "work/vocals.wav"}},
           "stages": {"render": {}}}
    with patch.object(jobstore, "save"), patch.object(render, "_x264_args", return_value=[
            "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]):
        render.run(job, root)
    final = root / job["artifacts"]["final"]
    assert ffmpeg_util.probe(final)["duration"] == pytest.approx(38.313, abs=1 / 24 + 0.02)
    decoded = root / "work/decoded.wav"
    ffmpeg_util.run(["-i", str(final), "-vn", "-c:a", "pcm_s16le", str(decoded)], timeout=30)
    with wave.open(str(decoded), "rb") as audio:
        rate, channels = audio.getframerate(), audio.getnchannels()
        samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2").reshape(-1, channels) / 32768
    assert float(np.max(np.abs(samples))) > 0.01
    assert float(np.sqrt(np.mean(samples[round(38.15 * rate):round(38.25 * rate)] ** 2))) > 0.005
