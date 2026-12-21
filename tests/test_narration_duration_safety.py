import copy
import json
import shutil
from pathlib import Path
from unittest import mock

import pytest

from app.stages import narration_script, script, tts


def make_job(tmp_path):
    (tmp_path / "work").mkdir()
    job = {
        "options": {"mode": "narration", "target_duration": 10,
                    "enable_safety_audit": True, "safety_action": "auto_remove"},
        "media": [{"path": "video.mp4", "duration": 30}],
        "inputs": {},
        "artifacts": {"tts": "work/tts.json", "safety_audit": "work/safety.json",
                      "narration_script": "work/narration_script.json"},
        "stages": {"tts": {}, "script": {}, "narration_script": {}},
    }
    (tmp_path / "work/safety.json").write_text(json.dumps({"items": [
        {"video": 0, "start": 10, "end": 15, "severity": "block"}
    ]}))
    plan = {"audio_duration": 5, "audio": "work/full.wav", "language": "en-US",
            "lines": [{"video": 0, "source_start": 7, "source_end": 9,
                       "duration": 5, "text": "The truth has finally been revealed."}]}
    (tmp_path / "work/tts.json").write_text(json.dumps(plan))
    (tmp_path / "work/narration_script.json").write_text(json.dumps(plan))
    return job, plan


def test_longer_audio_is_shifted_inside_same_safe_scene(tmp_path):
    job, _ = make_job(tmp_path)
    segments, *_ = script._narration_segments(job, tmp_path)
    assert segments[0]["start"] == 5
    assert segments[0]["duration"] == 5
    assert segments[0]["start"] + segments[0]["duration"] == 10


def test_no_safe_scene_long_enough_requests_replanning(tmp_path):
    job, plan = make_job(tmp_path)
    plan["lines"][0]["duration"] = 11
    plan["audio_duration"] = 11
    (tmp_path / "work/tts.json").write_text(json.dumps(plan))
    with pytest.raises(script.NarrationFootageError):
        script._narration_segments(job, tmp_path)


def test_review_mode_keeps_original_planned_start(tmp_path):
    job, _ = make_job(tmp_path)
    job["options"]["safety_action"] = "review"
    segments, *_ = script._narration_segments(job, tmp_path)
    assert segments[0]["start"] == 7


def test_missing_audio_video_coverage_fails_before_render(tmp_path):
    job, plan = make_job(tmp_path)
    plan["audio_duration"] = 8
    (tmp_path / "work/tts.json").write_text(json.dumps(plan))
    with pytest.raises(RuntimeError, match="音画时长不一致"):
        script._narration_segments(job, tmp_path)


def test_short_audio_rewrites_once_using_measured_length(tmp_path):
    job, _ = make_job(tmp_path)
    with (mock.patch.object(tts, "_run", side_effect=[tts.NarrationLengthError("too short", .7), None]) as run,
          mock.patch.object(narration_script, "run") as rewrite,
          mock.patch.object(tts.jobstore, "save")):
        tts.run(job, tmp_path)
    assert run.call_count == 2
    assert rewrite.call_count == 1
    assert rewrite.call_args.kwargs["spoken_units_target"] == pytest.approx(6 / .7)


def test_all_synthesized_lines_are_counted_before_rewrite(tmp_path):
    job, plan = make_job(tmp_path)
    plan["lines"] = [dict(plan["lines"][0], text=f"Supported story beat {index}.") for index in range(3)]
    (tmp_path / "work/narration_script.json").write_text(json.dumps(plan))
    def synth(_text, _language, _voice, path, *_args):
        path.write_bytes(b"original")
        return {"characters": 20}
    with (mock.patch.object(tts.settings.tts, "provider", "zhuque"),
          mock.patch.object(tts.zhuque_client, "configured", return_value=True),
          mock.patch.object(tts, "_voice_id", return_value="test"),
          mock.patch.object(tts, "_synthesize", side_effect=synth) as synth,
          mock.patch.object(tts.ffmpeg_util, "probe", return_value={"duration": 6}),
          mock.patch.object(tts.jobstore, "save")):
        with pytest.raises(tts.NarrationLengthError):
            tts._run(job, tmp_path)
    assert synth.call_count == 3
    assert job["usage"]["zhuque_tts_requests"] == 3
    assert job["usage"]["zhuque_tts_characters"] == 60
    assert job["usage"]["zhuque_tts_audio_seconds"] == 18


def test_repeated_short_audio_has_bounded_retry(tmp_path):
    job, _ = make_job(tmp_path)
    with (mock.patch.object(tts, "_run", side_effect=tts.NarrationLengthError("short", .7)) as run,
          mock.patch.object(narration_script, "run"), mock.patch.object(tts.jobstore, "save")):
        with pytest.raises(RuntimeError, match="有限次自动调整后"):
            tts.run(job, tmp_path)
    assert run.call_count == tts.MAX_DURATION_REPAIRS + 1


def test_footage_recovery_does_not_change_word_count_target(tmp_path):
    job, _ = make_job(tmp_path)
    with (mock.patch.object(tts, "_run", side_effect=[script.NarrationFootageError("video 0 too short"), None]),
          mock.patch.object(narration_script, "run") as rewrite, mock.patch.object(tts.jobstore, "save")):
        tts.run(job, tmp_path)
    assert rewrite.call_args.kwargs["spoken_units_target"] == 6
    assert "video 0" in rewrite.call_args.kwargs["length_feedback"]
    assert "Keep the accepted spoken text and ending unchanged" in rewrite.call_args.kwargs["length_feedback"]


def test_transport_failure_is_not_retried_as_bad_length(tmp_path):
    job, _ = make_job(tmp_path)
    with (mock.patch.object(tts, "_run", side_effect=RuntimeError("timeout")) as run,
          mock.patch.object(narration_script, "run") as rewrite):
        with pytest.raises(RuntimeError, match="timeout"):
            tts.run(job, tmp_path)
    assert run.call_count == 1
    rewrite.assert_not_called()


def test_tempo_fit_keeps_all_lines_and_resynchronizes_durations(tmp_path):
    lines = [{"text": "setup", "duration": 4.5}, {"text": "ending", "duration": 4.5}]
    files = [tmp_path / "a.wav", tmp_path / "b.wav"]
    for p in files:
        p.write_bytes(b"original")
    def adjust(args, **_kwargs):
        Path(args[-1]).write_bytes(b"adjusted")
        assert args[args.index("-af") + 1] == "atempo=0.90000000"
    with (mock.patch.object(tts.ffmpeg_util, "run", side_effect=adjust),
          mock.patch.object(tts.ffmpeg_util, "probe", return_value={"duration": 5})):
        tts._fit_audio_duration(lines, files, 10)
    assert [line["text"] for line in lines] == ["setup", "ending"]
    assert sum(line["duration"] for line in lines) == 10


def test_large_tempo_correction_replans_instead_of_dropping_ending(tmp_path):
    with pytest.raises(tts.NarrationLengthError):
        tts._fit_audio_duration([{"duration": 15}], [tmp_path / "a.wav"], 10)


def test_calibrated_word_count_accepts_real_voice_rate():
    plan = {"summary": "A mystery", "lines": [
        {"video": 0, "source_start": 0, "source_end": 20, "text": "word " * 120}
    ]}
    media = [{"duration": 30}]
    normal = narration_script._validate(plan, media, 30)
    adjusted = narration_script._validate(plan, media, 30, spoken_units_target=120)
    assert any("too long" in p for p in normal)
    assert not any("too long" in p for p in adjusted)


def test_zhuque_retry_receives_validation_feedback(tmp_path):
    job, _ = make_job(tmp_path)
    job["artifacts"]["subtitles"] = {"0": "work/subtitle.srt"}
    (tmp_path / "work/subtitle.srt").write_text("1\n00:00:00,000 --> 00:00:08,000\nThe truth is out.\n")
    plan = {"summary": "mystery", "lines": [{"video": 0, "source_start": 0, "source_end": 8, "text": "A mystery."}]}
    with (mock.patch.object(narration_script.zhuque_client, "configured", return_value=True),
          mock.patch.object(narration_script, "_call_zhuque", side_effect=lambda _: copy.deepcopy(plan)) as call,
          mock.patch.object(narration_script, "_validate", side_effect=[["narration is too short"], []]),
          mock.patch.object(narration_script.jobstore, "save"), mock.patch.object(narration_script.jobstore, "add_usage")):
        narration_script.run(job, tmp_path)
    assert call.call_count == 2
    assert "narration is too short" in call.call_args.args[0]["subtitle_timeline"]
    assert "Previous draft to revise" in call.call_args.args[0]["subtitle_timeline"]


def test_narration_request_bounds_provider_generation():
    with mock.patch.object(narration_script.zhuque_client, "call_text_task", return_value={}) as call:
        narration_script._call_zhuque({"subtitle_timeline": "story and feedback"})
    assert call.call_args.kwargs["thinking"] == "disabled"
    assert call.call_args.kwargs["max_tokens"] == 4000
    assert call.call_args.kwargs["prompt"] == "story and feedback"


def test_word_budget_reaches_provider_prompt_not_only_template_variables():
    with mock.patch.object(narration_script.zhuque_client, "call_text_task", return_value={}) as call:
        narration_script._call_zhuque({"subtitle_timeline": "story", "min_spoken_units": 82,
                                      "max_spoken_units": 98, "target_duration_seconds": 30,
                                      "target_language_name": "English"})
    prompt = call.call_args.kwargs["prompt"]
    assert "82-98" in prompt
    assert "TOTAL spoken text across ALL lines" in prompt


def test_final_safety_check_rejects_risky_narration(tmp_path):
    job, _ = make_job(tmp_path)
    with pytest.raises(RuntimeError, match="成片安全复查"):
        script._finalize(job, tmp_path, [{"src": "video.mp4", "start": 9, "duration": 3}], "narration")


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg integration test")
def test_real_audio_tempo_keeps_ending_and_matches_video_and_captions(tmp_path):
    job, plan = make_job(tmp_path)
    job["options"]["target_duration"] = 4
    plan["lines"] = [
        {"video": 0, "source_start": 8.5, "source_end": 9.5, "text": "The setup."},
        {"video": 0, "source_start": 18, "source_end": 20, "text": "The ending remains."},
    ]
    (tmp_path / "work/narration_script.json").write_text(json.dumps(plan))
    def synth(text, language, voice, path, *_args):
        tts.ffmpeg_util.run(["-f", "lavfi", "-i", "sine=frequency=440:duration=1.8", "-ar", "24000", str(path)])
        return {"characters": len(text), "provider": "zhuque", "model": "test-tone"}
    with (mock.patch.object(tts.settings.tts, "provider", "zhuque"),
          mock.patch.object(tts.zhuque_client, "configured", return_value=True),
          mock.patch.object(tts, "_voice_id", return_value="test"),
          mock.patch.object(tts, "_synthesize", side_effect=synth),
          mock.patch.object(tts.jobstore, "save")):
        tts.run(job, tmp_path)
    result = json.loads((tmp_path / "work/narration_tts.json").read_text())
    assert len(result["lines"]) == 2
    assert result["lines"][-1]["text"] == "The ending remains."
    assert result["audio_duration"] == pytest.approx(4, abs=.1)
    segments, *_ = script._narration_segments(job, tmp_path)
    assert sum(s["duration"] for s in segments) == pytest.approx(result["audio_duration"], abs=.02)
    assert segments[0]["start"] + segments[0]["duration"] <= 10.001
    assert result["lines"][-1]["subtitle_end"] == pytest.approx(result["audio_duration"], abs=.02)
    assert job["usage"]["zhuque_tts_audio_seconds"] == pytest.approx(3.6, abs=.02)
