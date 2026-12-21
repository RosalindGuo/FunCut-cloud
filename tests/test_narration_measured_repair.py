"""Offline duration repair, explicit speed and paid-synthesis reuse regressions."""
import copy
import json
import shutil
import wave
from pathlib import Path
from unittest import mock

import pytest

from app.stages import narration_script, tts


def job_plan(directory, *, target=60, language="en-US", speed=1.0):
    (directory / "work").mkdir(parents=True, exist_ok=True)
    job = {"options": {"mode": "narration", "target_duration": target,
                       "target_narration_language": language, "narration_speed": speed},
           "media": [{"path": "offline-source.mp4", "duration": 1800}], "inputs": {},
           "artifacts": {"narration_script": "work/narration_script.json", "subtitles": {"0": "work/source.srt"}},
           "stages": {"tts": {}, "narration_script": {}}}
    text = "真相终于揭晓结局仍有悬念" if language in {"zh-CN", "ja-JP", "ko-KR"} else "The truth emerges but the ending remains unresolved"
    plan = {"language": language, "summary": "A supported mystery.", "lines": [
        {"video": 0, "source_start": 0, "source_end": 20, "text": text}]}
    (directory / "work/narration_script.json").write_text(json.dumps(plan), encoding="utf-8")
    (directory / "work/source.srt").write_text("1\n00:00:00,000 --> 00:00:20,000\nThe truth emerges.\n", encoding="utf-8")
    return job, plan


@pytest.mark.parametrize("actual", [48.32, 48.64])
def test_reported_sixty_second_shortfall_expands_from_measured_audio(tmp_path, actual):
    job, plan = job_plan(tmp_path)
    error = tts._length_error(actual, 60, 1)
    with (mock.patch.object(tts, "_run", side_effect=[error, None]),
          mock.patch.object(narration_script, "run") as repair,
          mock.patch.object(tts.jobstore, "save")):
        tts.run(job, tmp_path)
    feedback = repair.call_args.kwargs["length_feedback"]
    units = narration_script._plan_spoken_units(plan, "en-US")
    assert repair.call_args.kwargs["spoken_units_target"] == pytest.approx(units * 60 / actual)
    assert f"{actual:.3f}s" in feedback
    assert "Expand/add supported narration" in feedback
    assert "complete ending" in feedback
    assert "Shorten/compress" not in feedback


@pytest.mark.parametrize("language", list(tts.LANGUAGE_TYPES))
@pytest.mark.parametrize("target,ratio", [(5, .8), (30, 1.3), (60, .8053), (120, 1.3), (300, .8), (600, 1.3)])
def test_measured_repair_adapts_all_durations_and_languages(tmp_path, language, target, ratio):
    job, plan = job_plan(tmp_path, target=target, language=language, speed=1.25)
    error = tts._length_error(target * ratio, target, 1.25)
    with (mock.patch.object(tts, "_run", side_effect=[error, None]),
          mock.patch.object(narration_script, "run") as repair,
          mock.patch.object(tts.jobstore, "save")):
        tts.run(job, tmp_path)
    units = narration_script._plan_spoken_units(plan, language)
    assert repair.call_args.kwargs["spoken_units_target"] == pytest.approx(units / ratio)
    assert ("Expand/add" if ratio < 1 else "Shorten/compress") in repair.call_args.kwargs["length_feedback"]
    assert "selected 1.25x speed" in repair.call_args.kwargs["length_feedback"]
    assert "preceding accepted plan" in repair.call_args.kwargs["length_feedback"]


@pytest.mark.parametrize("actual,direction", [(48.32, "配音偏短"), (79.4, "配音偏长")])
def test_failed_rewrite_retains_last_measurement_and_correct_direction(tmp_path, actual, direction):
    job, _ = job_plan(tmp_path)
    with (mock.patch.object(tts, "_run", side_effect=tts._length_error(actual, 60, 1)),
          mock.patch.object(narration_script, "run", side_effect=RuntimeError("provider unavailable")),
          mock.patch.object(tts.jobstore, "save")):
        with pytest.raises(RuntimeError) as raised:
            tts.run(job, tmp_path)
    message = str(raised.value)
    assert f"实测{actual:.2f}秒，目标60.00秒" in message
    assert direction in message
    assert "保留完整结尾" in message
    assert "provider unavailable" not in message
    assert "增加相关素材" not in message


@pytest.mark.parametrize("language", list(tts.LANGUAGE_TYPES))
def test_previous_accepted_plan_reaches_model_for_every_language(tmp_path, language):
    job, plan = job_plan(tmp_path, language=language)
    units = narration_script._plan_spoken_units(plan, language)
    with (mock.patch.object(narration_script.zhuque_client, "configured", return_value=True),
          mock.patch.object(narration_script, "_call_zhuque", return_value=copy.deepcopy(plan)) as gateway,
          mock.patch.object(narration_script, "_validate", return_value=[]),
          mock.patch.object(narration_script.jobstore, "save")):
        narration_script.run(job, tmp_path, length_feedback="Measured audio is short; expand without losing the ending.",
                             spoken_units_target=units * 1.25)
    variables = gateway.call_args.args[0]
    assert json.dumps(plan, ensure_ascii=False) in variables["subtitle_timeline"]
    assert "Expand" in variables["revision_instructions"]
    assert "ending" in variables["revision_instructions"] or "final story hook" in variables["revision_instructions"]


@pytest.mark.parametrize("speed", [.5, 1, 2])
@pytest.mark.parametrize("language", list(tts.LANGUAGE_TYPES))
def test_initial_budget_accounts_for_selected_speed(tmp_path, language, speed):
    job, plan = job_plan(tmp_path, language=language, speed=speed)
    rate = narration_script._language_settings(language)["words_per_second"]
    with (mock.patch.object(narration_script.zhuque_client, "configured", return_value=True),
          mock.patch.object(narration_script, "_call_zhuque", return_value=copy.deepcopy(plan)) as gateway,
          mock.patch.object(narration_script, "_validate", return_value=[]),
          mock.patch.object(narration_script.jobstore, "save")):
        narration_script.run(job, tmp_path)
    assert gateway.call_args.args[0]["target_spoken_units"] == round(60 * rate * speed)
    assert narration_script._language_settings(language)["words_per_second"] == rate


@pytest.mark.parametrize("speed", [.5, 2])
def test_explicit_speed_is_not_inverted_to_force_target(tmp_path, speed):
    lines = [{"text": "Keep the full ending.", "duration": 58}]
    with mock.patch.object(tts, "_adjust_lines") as adjust:
        tts._fit_audio_duration(lines, [tmp_path / "line.wav"], 60, selected_speed=speed)
    adjust.assert_not_called()
    assert lines[0]["duration"] == 58


@pytest.mark.parametrize("duration", [54, 56, 64, 69])
def test_custom_speed_outside_five_percent_rewrites_instead_of_changing_speed(tmp_path, duration):
    with mock.patch.object(tts, "_adjust_lines") as adjust:
        with pytest.raises(tts.NarrationLengthError):
            tts._fit_audio_duration([{"duration": duration}], [tmp_path / "line.wav"], 60, selected_speed=1.25)
    adjust.assert_not_called()


def test_only_small_shortfall_can_use_bounded_pauses(tmp_path):
    lines = [{"text": "Complete ending", "duration": 8.49}]
    def adjust(kept, _files, *, rate=1, pause=0):
        for line in kept:
            line["duration"] = line["duration"] / rate + pause
    with mock.patch.object(tts, "_adjust_lines", side_effect=adjust) as fitting:
        tts._fit_audio_duration(lines, [tmp_path / "line.wav"], 10)
    assert fitting.call_count == 2
    assert fitting.call_args_list[0].kwargs["pause"] == pytest.approx(.01)
    assert lines[0]["duration"] == pytest.approx(10)
    with mock.patch.object(tts, "_adjust_lines") as fitting:
        with pytest.raises(tts.NarrationLengthError, match="Expand"):
            tts._fit_audio_duration([{"duration": 48.32}], [tmp_path / "line.wav"], 60)
        fitting.assert_not_called()


def test_same_job_reuses_unchanged_raw_audio_without_counting_another_paid_call(tmp_path):
    job, plan = job_plan(tmp_path, target=6)
    plan["lines"] = [dict(plan["lines"][0], text=text) for text in ("The supported setup.", "The complete ending.")]
    (tmp_path / "work/narration_script.json").write_text(json.dumps(plan), encoding="utf-8")
    def synth(text, _language, _voice, path, *_args):
        path.write_bytes(b"native")
        return {"characters": len(text), "provider": "zhuque", "model": "offline"}
    def probe(path):
        return {"duration": 6 if Path(path).stem == "narration_full" else 3}
    with (mock.patch.object(tts.settings.tts, "provider", "zhuque"),
          mock.patch.object(tts.zhuque_client, "configured", return_value=True),
          mock.patch.object(tts, "_synthesize", side_effect=synth) as synthesis,
          mock.patch.object(tts.ffmpeg_util, "probe", side_effect=probe),
          mock.patch.object(tts, "_concat_audio"),
          mock.patch("app.stages.script._narration_segments"),
          mock.patch.object(tts.jobstore, "save")):
        tts._run(job, tmp_path)
        first_usage = dict(job["usage"])
        tts._run(job, tmp_path)
        assert synthesis.call_count == 2
        assert job["usage"]["zhuque_tts_requests"] == first_usage["zhuque_tts_requests"] == 2
        assert job["usage"]["zhuque_tts_audio_seconds"] == first_usage["zhuque_tts_audio_seconds"] == 6
        assert job["usage"]["narration_tts_cache_hits"] == 2
        result = json.loads((tmp_path / "work/narration_tts.json").read_text(encoding="utf-8"))
        assert result["tts_requests"] == 0
        assert all(line["text"] == previous["text"] for line, previous in zip(result["lines"], plan["lines"]))
        assert all(path.read_bytes() == b"native" for path in (tmp_path / "work").glob("narration_raw_*.wav"))
        job["options"]["narration_style"] = "romance"
        tts._run(job, tmp_path)
        assert synthesis.call_count == 4


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg unavailable")
@pytest.mark.parametrize("speed", [.5, 1, 2])
def test_local_selected_speed_preserves_pitch_and_all_audio(tmp_path, speed):
    original, output = tmp_path / "original.wav", tmp_path / "selected.wav"
    tts.ffmpeg_util.run(["-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-ar", "44100", "-ac", "1", str(original)])
    tts._apply_selected_speed(original, output, speed)
    actual = tts.ffmpeg_util.probe(output)["duration"]
    assert actual == pytest.approx(2 / speed, abs=.055)
    assert tts.ffmpeg_util.probe(original)["duration"] == pytest.approx(2, abs=.001)
    import array
    with wave.open(str(output), "rb") as audio:
        sample_rate, channels = audio.getframerate(), audio.getnchannels()
        samples = array.array("h", audio.readframes(audio.getnframes()))[::channels]
    middle = samples[int(.2 * sample_rate):int((actual - .2) * sample_rate)]
    crossings = sum(left <= 0 < right for left, right in zip(middle, middle[1:]))
    estimated_hz = crossings / (len(middle) / sample_rate)
    assert estimated_hz == pytest.approx(440, abs=4)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg unavailable")
@pytest.mark.parametrize("first_duration", [48.32, 48.64])
def test_full_measured_shortfall_rewrites_and_resynthesizes_without_losing_ending(tmp_path, first_duration):
    job, plan = job_plan(tmp_path)
    def draft(total):
        half = total // 2
        return {"language": "en-US", "summary": "The truth emerges, preserving the supported ending.", "lines": [
            {"video": 0, "source_start": 0, "source_end": 100, "text": "setup " * half},
            {"video": 0, "source_start": 150, "source_end": 250,
             "text": "supported " * (total - half - 4) + "The ending remains unresolved"}]}
    plan = draft(156)
    (tmp_path / "work/narration_script.json").write_text(json.dumps(plan), encoding="utf-8")
    expected_units = round(156 * 60 / first_duration)
    def synth(text, _language, _voice, path, *_args):
        duration = narration_script._spoken_units(text, "en-US") * first_duration / 156
        tts.ffmpeg_util.run(["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration:.8f}",
                             "-ar", "44100", "-ac", "2", str(path)])
        return {"characters": len(text), "provider": "zhuque", "model": "offline-tone"}
    with (mock.patch.object(tts.settings.tts, "provider", "zhuque"),
          mock.patch.object(tts.zhuque_client, "configured", return_value=True),
          mock.patch.object(tts, "_synthesize", side_effect=synth) as synthesis,
          mock.patch.object(narration_script, "_call_zhuque", return_value=draft(expected_units)) as rewrite,
          mock.patch.object(tts.jobstore, "save")):
        tts.run(job, tmp_path)
    result = json.loads((tmp_path / "work/narration_tts.json").read_text(encoding="utf-8"))
    assert rewrite.call_count == 1
    assert synthesis.call_count == 4
    assert result["audio_duration"] == pytest.approx(60, abs=.1)
    assert result["lines"][-1]["text"].endswith("The ending remains unresolved")
    assert result["lines"][-1]["subtitle_end"] == pytest.approx(result["audio_duration"], abs=.02)
    assert "Expand/add supported narration" in rewrite.call_args.args[0]["subtitle_timeline"]
    assert rewrite.call_args.args[0]["target_spoken_units"] == expected_units
