import json
import os
import shutil
import subprocess
from copy import deepcopy
from unittest.mock import Mock, patch

import numpy as np
import pytest

from app import ffmpeg_util
from app.stages import concat_copy, concat_render, render


def render_kwargs():
    return {
        "x264_args": render._x264_args,
        "mask_filter": render._mask_filter,
        "dedupe_filters": render._dedupe_base_filters,
        "intermediate_audio": render.INTERMEDIATE_AUDIO,
    }


def make_job(audio="original"):
    return {
        "options": {
            "mode": "concat", "source_audio": audio, "dedupe_enabled": True,
            "dedupe_frame_sample": "medium", "dedupe_mirror": True,
            "dedupe_effect": "grain", "mask_enabled": True,
        },
        "inputs": {},
        "media": [
            {"path": "sources/a.mp4", "has_audio": True},
            {"path": "sources/b.mp4", "has_audio": False},
        ],
        "artifacts": {
            "vocals": {"0": "sources/vocals.wav"},
            "outro_info": {"has_audio": True},
        },
        "stages": {"render": {}},
    }


def make_script(durations):
    segments = [
        {"src": f"sources/{'a' if index % 2 == 0 else 'b'}.mp4", "start": 0.217, "duration": duration}
        for index, duration in enumerate(durations)
    ]
    segments.append({"src": "sources/outro.mp4", "start": 0.1, "duration": 0.619, "outro": True})
    return {
        "mode": "concat", "target": {"w": 160, "h": 90, "fps": 24},
        "segments": segments, "total_duration": sum(segment["duration"] for segment in segments),
    }


@pytest.mark.parametrize("cpu_count,limited,expected", [(64, False, 4), (1, False, 1), (64, True, 1)])
def test_filter_threads_are_bounded_and_keep_the_low_resource_limit(tmp_path, monkeypatch, cpu_count, limited, expected):
    monkeypatch.setattr(concat_render.os, "cpu_count", lambda: cpu_count)
    command = Mock()
    monkeypatch.setattr(ffmpeg_util, "run", command)
    encoder = ["-c:v", "libx264"] + (["-threads", "1"] if limited else [])
    concat_render.run_timeline(make_job(), tmp_path, make_script([1]),
                               **{**render_kwargs(), "x264_args": lambda: encoder})
    args = command.call_args.args[0]
    assert args[args.index("-filter_complex_threads") + 1] == str(expected)


@pytest.fixture(autouse=True)
def isolated_job_updates(monkeypatch):
    monkeypatch.setattr(concat_render.jobstore, "save", Mock())


@pytest.fixture
def sources(tmp_path):
    if not shutil.which(ffmpeg_util.ffmpeg_exe()) or not shutil.which(ffmpeg_util.ffprobe_exe()):
        pytest.skip("FFmpeg and FFprobe are required for the synthetic media regression")
    directory = tmp_path / "sources"
    directory.mkdir()
    fixtures = [
        ("a", "blue", "160x90", 24, 440),
        ("b", "blue", "90x160", 30, None),
        ("outro", "lime", "160x90", 25, 880),
    ]
    for name, color, size, fps, frequency in fixtures:
        video = (f"color=c={color}:s={size}:r={fps}:d=3,"
                 "drawbox=x=0:y=0:w=iw:h=ih:color=red:t=fill:enable=gte(t\\,2.5)")
        args = ["-f", "lavfi", "-i", video]
        if frequency:
            args += ["-f", "lavfi", "-i", f"sine=frequency={frequency}:duration=3",
                     "-c:a", "aac", "-shortest"]
        args += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(directory / f"{name}.mp4")]
        ffmpeg_util.run(args, desc="synthetic concat regression source")
    ffmpeg_util.run(["-f", "lavfi", "-i", "sine=frequency=660:duration=3", str(directory / "vocals.wav")])
    return tmp_path


def stream_info(path):
    raw = subprocess.check_output([
        ffmpeg_util.ffprobe_exe(), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path),
    ])
    return json.loads(raw)


def samples(path):
    raw = subprocess.check_output([
        ffmpeg_util.ffmpeg_exe(), "-v", "error", "-i", str(path),
        "-map", "0:a:0", "-ac", "1", "-ar", "44100", "-f", "f32le", "-",
    ])
    return np.frombuffer(raw, dtype="<f4")


def amplitude(pcm, center, frequency):
    window = pcm[int((center - 0.025) * 44100):int((center + 0.025) * 44100)]
    clock = np.arange(len(window)) / 44100
    return abs(np.sum(window * np.exp(-2j * np.pi * frequency * clock))) * 2 / len(window)


def video_frames(path):
    raw = subprocess.check_output([
        ffmpeg_util.ffmpeg_exe(), "-v", "error", "-i", str(path),
        "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ])
    return np.frombuffer(raw, dtype=np.uint8).reshape(-1, 90, 160, 3)


def assert_no_trimmed_red_tail(frames):
    red = (frames[..., 0] > 160) & (frames[..., 1] < 70) & (frames[..., 2] < 70)
    assert not red.any(), "Red frames from excluded source tails reached the timeline"


def test_many_fractional_segments_keep_global_sampling_and_outro_boundaries(sources):
    script = make_script([0.137, 0.211, 0.373, 0.481] * 6)
    job = make_job()
    original_script = deepcopy(script)
    real_run = ffmpeg_util.run
    with patch.object(concat_render.ffmpeg_util, "run", wraps=real_run) as run:
        timeline = concat_render.run_timeline(job, sources, script, **render_kwargs())
    assert run.call_count == 1
    command = run.call_args.args[0]
    assert command.count("libx264") == 1
    assert not any("qsv" in argument.lower() for argument in command)
    graph = command[command.index("-filter_complex") + 1]
    assert graph.count("noise=") == 1
    assert graph.index("noise=") > graph.index("concat=n=25:v=1:a=0")
    assert "concat=n=25:v=0:a=1" in graph
    assert script == original_script
    info = stream_info(timeline)
    video = next(stream for stream in info["streams"] if stream["codec_type"] == "video")
    audio = next(stream for stream in info["streams"] if stream["codec_type"] == "audio")
    assert video["avg_frame_rate"] == "24/1"
    assert (video["width"], video["height"]) == (160, 90)
    assert abs(float(info["format"]["duration"]) - script["total_duration"]) <= 1 / 24 + 0.002
    assert abs(float(video["start_time"])) < 0.001
    assert abs(float(audio["start_time"])) < 0.001
    assert abs(float(video["duration"]) - float(audio["duration"])) <= 1 / 24 + 0.002
    outro_start = script["total_duration"] - 0.619
    pcm = samples(timeline)
    assert amplitude(pcm, outro_start + 0.1, 880) > 0.02
    assert amplitude(pcm, outro_start - 0.1, 880) < 0.002
    assert amplitude(pcm, script["total_duration"] - 0.1, 880) > 0.02
    frames = video_frames(timeline)
    assert_no_trimmed_red_tail(frames)
    green = (frames[..., 1].mean(axis=(1, 2)) > 150) & (frames[..., 2].mean(axis=(1, 2)) < 100)
    first_outro_frame = np.flatnonzero(green)[0] / 24
    assert abs(first_outro_frame - outro_start) <= 2 / 24


@pytest.mark.parametrize("mode,source_frequency", [("original", 440), ("vocals", 660), ("none", None)])
def test_source_audio_modes_silent_input_and_original_outro(sources, mode, source_frequency):
    script = make_script([0.731, 0.613, 0.499])
    job = make_job(mode)
    timeline = concat_render.run_timeline(job, sources, script, **render_kwargs())
    info = ffmpeg_util.probe(timeline)
    assert info["has_audio"] == (mode != "none")
    assert abs(info["duration"] - script["total_duration"]) <= 1 / 24 + 0.002
    assert_no_trimmed_red_tail(video_frames(timeline))
    if mode == "none":
        return
    pcm = samples(timeline)
    assert amplitude(pcm, 0.3, source_frequency) > 0.02
    assert amplitude(pcm, 1.0, 440) < 0.002
    assert amplitude(pcm, 1.0, 660) < 0.002
    assert amplitude(pcm, 2.12, 880) > 0.02


@pytest.mark.parametrize("mode", ["original", "vocals"])
def test_outro_without_audio_gets_silence_instead_of_a_missing_stream(sources, mode):
    script = make_script([0.731, 0.613, 0.499])
    script["segments"][-1]["src"] = "sources/b.mp4"
    job = make_job(mode)
    job["artifacts"]["outro_info"]["has_audio"] = False
    timeline = concat_render.run_timeline(job, sources, script, **render_kwargs())
    assert ffmpeg_util.probe(timeline)["has_audio"]
    pcm = samples(timeline)
    last_section = pcm[int((script["total_duration"] - 0.4) * 44100):]
    assert np.max(np.abs(last_section)) < 0.0001
    assert amplitude(pcm, 0.3, 440 if mode == "original" else 660) > 0.02


@pytest.mark.parametrize("kind", ["captions", "text", "overlay"])
def test_global_visual_effects_explicitly_use_the_generic_path(tmp_path, kind):
    job, script = make_job(), make_script([0.5])
    if kind == "captions":
        script["narration_subtitles"] = "captions.srt"
    elif kind == "text":
        job["options"]["text_overlay_enabled"] = True
    else:
        job["options"]["overlay_enabled"] = True
        job["inputs"]["dedupe_overlay"] = "overlay.mp4"
    assert not concat_render.can_render(job, script)
    assert concat_render.fallback_reason(job, script)
    with patch.object(concat_render.ffmpeg_util, "run") as run:
        with pytest.raises(concat_render.ConcatRenderUnsupported):
            concat_render.run_timeline(job, tmp_path, script, **render_kwargs())
    run.assert_not_called()


def test_mask_without_dedupe_falls_back_before_ffmpeg_or_progress_updates(tmp_path):
    job, script = make_job(), make_script([0.5])
    job["options"]["dedupe_enabled"] = False
    assert not concat_render.can_render(job, script)
    assert "遮罩" in concat_render.fallback_reason(job, script)
    with patch.object(concat_render.ffmpeg_util, "run") as run:
        with pytest.raises(concat_render.ConcatRenderUnsupported, match="遮罩"):
            concat_render.run_timeline(job, tmp_path, script, **render_kwargs())
    run.assert_not_called()
    concat_render.jobstore.save.assert_not_called()


@pytest.mark.parametrize("dedupe", [False, True])
def test_mask_dispatch_uses_standard_only_when_no_dedupe_is_requested(tmp_path, monkeypatch, dedupe):
    job, script = make_job(), make_script([0.5])
    job["options"]["dedupe_enabled"] = dedupe
    job["artifacts"]["script"] = "work/script.json"
    work = tmp_path / "work"
    work.mkdir()
    (work / "script.json").write_text(json.dumps(script), encoding="utf-8")
    monkeypatch.setattr(concat_copy, "plan", Mock(return_value=None))
    single = Mock(return_value=work / "single.mov")
    standard = Mock(return_value=work / "standard.mov")
    monkeypatch.setattr(concat_render, "run_timeline", single)
    monkeypatch.setattr(render, "_render_standard_timeline", standard)
    command = Mock()
    monkeypatch.setattr(ffmpeg_util, "run", command)
    monkeypatch.setattr(ffmpeg_util, "probe", lambda _: {"duration": script["total_duration"], "width": 160, "height": 90})
    assert concat_render.can_render(job, script) is dedupe
    if not dedupe:
        assert not render._needs_visual_postprocess(job, script)
        assert render._postprocess_timeline(job, tmp_path, work / "standard.mov", script) == work / "standard.mov"
        command.assert_not_called()
    render.run(job, tmp_path)
    if dedupe:
        single.assert_called_once()
        standard.assert_not_called()
    else:
        standard.assert_called_once()
        single.assert_not_called()
    saved = json.loads((work / "script.json").read_text(encoding="utf-8"))
    assert saved["render"]["strategy"] == ("single_encode" if dedupe else "standard")
    assert saved["render"]["video_encoding_passes"] == 1
    assert saved["segments"] == script["segments"]
    final_command = command.call_args.args[0]
    assert final_command[final_command.index("-c:v") + 1] == "copy"


def test_maximum_32_segments_encode_once_and_33_are_rejected_before_ffmpeg(tmp_path):
    job, script = make_job(), make_script([0.1] * 31)
    assert len(script["segments"]) == 32
    assert concat_render.can_render(job, script)
    with patch.object(concat_render.ffmpeg_util, "run") as run:
        concat_render.run_timeline(job, tmp_path, script, **render_kwargs())
    run.assert_called_once()
    script["segments"].append(dict(script["segments"][0]))
    assert not concat_render.can_render(job, script)
    with patch.object(concat_render.ffmpeg_util, "run") as run:
        with pytest.raises(concat_render.ConcatRenderUnsupported):
            concat_render.run_timeline(job, tmp_path, script, **render_kwargs())
    run.assert_not_called()


@pytest.mark.skipif(os.name != "nt", reason="The command-length limit is specific to Windows")
def test_windows_long_command_is_rejected_before_ffmpeg_or_progress_updates(tmp_path):
    job, script = make_job(), make_script([0.5])
    kwargs = {**render_kwargs(), "x264_args": lambda: ["-c:v", "libx264", "-metadata", "synthetic=" + "a" * 31000]}
    with patch.object(concat_render.ffmpeg_util, "run") as run:
        with pytest.raises(concat_render.ConcatRenderUnsupported, match="Windows"):
            concat_render.run_timeline(job, tmp_path, script, **kwargs)
    run.assert_not_called()
    concat_render.jobstore.save.assert_not_called()
    assert job["stages"]["render"] == {}


def test_real_encoding_errors_propagate_without_becoming_unsupported(tmp_path):
    job, script = make_job(), make_script([0.5])
    with patch.object(concat_render.ffmpeg_util, "run", side_effect=ffmpeg_util.FFmpegError("fixture failure")):
        with pytest.raises(ffmpeg_util.FFmpegError, match="fixture failure"):
            concat_render.run_timeline(job, tmp_path, script, **render_kwargs())


def test_unrepresentable_fragment_falls_back_and_missing_vocals_fails_before_ffmpeg(tmp_path):
    job, script = make_job(), make_script([0.001])
    with patch.object(concat_render.ffmpeg_util, "run") as run:
        with pytest.raises(concat_render.ConcatRenderUnsupported):
            concat_render.run_timeline(job, tmp_path, script, **render_kwargs())
    run.assert_not_called()
    job, script = make_job("vocals"), make_script([0.5])
    job["artifacts"]["vocals"] = {}
    with patch.object(concat_render.ffmpeg_util, "run") as run:
        with pytest.raises(RuntimeError, match="人声分离"):
            concat_render.run_timeline(job, tmp_path, script, **render_kwargs())
    run.assert_not_called()
