"""Offline copy eligibility and real FFmpeg continuity checks; no providers."""
from copy import deepcopy
from fractions import Fraction
import shutil
import subprocess
from unittest.mock import Mock

import pytest
import numpy as np

from app import ffmpeg_util
from app.stages import concat_copy


def _metadata():
    video = {
        "index": 0, "codec_type": "video", "codec_name": "h264", "codec_tag_string": "avc1",
        "profile": "High", "level": 10, "width": 160, "height": 90,
        "pix_fmt": "yuv420p", "sample_aspect_ratio": "1:1", "r_frame_rate": "25/1",
        "avg_frame_rate": "25/1", "time_base": "1/12800", "duration_ts": 25600,
        "start_time": "0.000000", "duration": "2.000000", "extradata_size": 45,
        "extradata_hash": "SHA256:" + "1" * 64, "field_order": "progressive",
        "has_b_frames": 2, "disposition": {"default": 1, "attached_pic": 0},
    }
    audio = {
        "index": 1, "codec_type": "audio", "codec_name": "aac", "codec_tag_string": "mp4a",
        "profile": "LC", "sample_fmt": "fltp", "sample_rate": "44100", "channels": 2,
        "channel_layout": "stereo", "time_base": "1/44100", "duration": "2.000000",
        "start_time": "0.000000", "extradata_size": 5, "extradata_hash": "SHA256:" + "2" * 64,
        "disposition": {"default": 1},
    }
    return {"streams": [video, audio], "format": {
        "format_name": "mov,mp4,m4a,3gp,3g2,mj2", "start_time": "0.000000", "duration": "2.000000"}}


def _packets():
    # Decode order differs from presentation order; negative initial DTS is valid.
    pts = [0, 1536, 512, 1024] + [index * 512 for index in range(4, 50)]
    return {"packets": [{"pts": point, "dts": (index - 2) * 512,
                         "duration": 512, "flags": "K_" if index == 0 else "__"}
                        for index, point in enumerate(pts)]}


def _job_script(tmp_path, *, audio="original", fps=25):
    (tmp_path / "work").mkdir(exist_ok=True)
    (tmp_path / "input").mkdir(exist_ok=True)
    for name in ("a.mp4", "b.mp4"):
        (tmp_path / "input" / name).touch()
    media = [{"path": f"input/{name}", "duration": 2.0} for name in ("a.mp4", "b.mp4")]
    job = {"options": {"mode": "concat", "source_audio": audio}, "media": media,
           "inputs": {"videos": [row["path"] for row in media]}}
    script = {"mode": "concat", "segments": [{"src": row["path"], "start": 0, "duration": 2}
                                                for row in media],
              "target": {"w": 160, "h": 90, "fps": fps}, "total_duration": 4}
    return job, script


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    job, script = _job_script(tmp_path)
    metadata = [_metadata(), _metadata()]
    packets = [_packets(), _packets()]

    def probe(path, *, packets=False):
        index = 0 if path.name == "a.mp4" else 1
        return deepcopy(packet_rows[index] if packets else metadata[index])

    packet_rows = packets
    monkeypatch.setattr(concat_copy, "_probe", probe)
    return job, script, metadata, packets


def test_valid_plan_uses_fresh_metadata_and_never_changes_job(candidate, tmp_path):
    job, script, metadata, _ = candidate
    before = deepcopy((job, script))
    result = concat_copy.plan(job, tmp_path, script)
    assert result.source_fps == Fraction(25)
    assert result.with_audio is True
    assert [path.name for path in result.sources] == ["a.mp4", "b.mp4"]
    assert (job, script) == before
    metadata[1]["streams"][0]["extradata_hash"] = "SHA256:" + "3" * 64
    assert concat_copy.plan(job, tmp_path, script) is None


def test_preserving_source_fps_requires_explicit_opt_in(candidate, tmp_path):
    job, script, _, _ = candidate
    script["target"]["fps"] = 30
    assert concat_copy.plan(job, tmp_path, script) is None
    result = concat_copy.plan(job, tmp_path, script, allow_source_fps=True)
    assert result.source_fps == 25
    assert script["target"]["fps"] == 30


@pytest.mark.parametrize("flag", ["concat_trim_enabled", "mask_enabled", "dedupe_enabled",
                                  "overlay_enabled", "text_overlay_enabled"])
def test_visual_and_manual_trim_options_fall_back(candidate, tmp_path, flag):
    job, script, _, _ = candidate
    job["options"][flag] = True
    assert concat_copy.plan(job, tmp_path, script, allow_source_fps=True) is None


@pytest.mark.parametrize("change", ["partial", "safety", "omitted", "duplicate", "outro", "narration", "vocals"])
def test_final_edit_ranges_and_source_audio_are_not_bypassed(candidate, tmp_path, change):
    job, script, _, _ = candidate
    if change == "partial":
        script["segments"][0].update(start=0.04, duration=1.96)
    elif change == "safety":
        script["segments"][0]["_safe_start"] = 0
    elif change == "omitted":
        script["segments"].pop()
    elif change == "duplicate":
        script["segments"][1]["src"] = script["segments"][0]["src"]
    elif change == "outro":
        job["inputs"]["outro"] = "input/outro.mp4"
    elif change == "narration":
        script["narration_subtitles"] = "work/narration.srt"
    elif change == "vocals":
        job["options"]["source_audio"] = "vocals"
    assert concat_copy.plan(job, tmp_path, script) is None


@pytest.mark.parametrize("key,value", [
    ("codec_name", "hevc"), ("profile", "Main"), ("extradata_hash", "SHA256:" + "9" * 64),
    ("width", 162), ("sample_aspect_ratio", "4:3"), ("pix_fmt", "yuv422p"),
    ("avg_frame_rate", "30000/1001"), ("time_base", "1/90000"),
    ("field_order", "tt"), ("color_range", "pc"), ("extradata_hash", None),
])
def test_incompatible_video_metadata_falls_back(candidate, tmp_path, key, value):
    job, script, metadata, _ = candidate
    metadata[1]["streams"][0][key] = value
    assert concat_copy.plan(job, tmp_path, script) is None


@pytest.mark.parametrize("change", ["rotation", "matrix", "extra_video", "subtitle", "no_audio",
                                     "sample_rate", "audio_duration", "audio_extra", "nonzero_start"])
def test_rotation_stream_structure_and_audio_are_checked(candidate, tmp_path, change):
    job, script, metadata, _ = candidate
    info = metadata[1]
    if change == "rotation":
        info["streams"][0]["tags"] = {"rotate": "90"}
    elif change == "matrix":
        info["streams"][0]["side_data_list"] = [{"rotation": 0, "displaymatrix": "flip"}]
    elif change == "extra_video":
        info["streams"].append(deepcopy(info["streams"][0]))
    elif change == "subtitle":
        info["streams"].append({"codec_type": "subtitle"})
    elif change == "no_audio":
        info["streams"].pop()
    elif change == "sample_rate":
        info["streams"][1]["sample_rate"] = "48000"
    elif change == "audio_duration":
        info["streams"][1]["duration"] = "1.9"
    elif change == "audio_extra":
        info["streams"][1]["extradata_hash"] = "SHA256:" + "8" * 64
    elif change == "nonzero_start":
        info["format"]["start_time"] = "0.04"
    assert concat_copy.plan(job, tmp_path, script) is None


@pytest.mark.parametrize("change", ["vfr", "dts_gap", "pts_gap", "not_key", "missing", "short_duration"])
def test_packet_timestamps_prove_complete_cfr_not_just_equal_summary_fps(candidate, tmp_path, change):
    job, script, _, packets = candidate
    row = packets[1]["packets"]
    if change == "vfr":
        row[2]["duration"] = 256
    elif change == "dts_gap":
        row[3]["dts"] += 1
    elif change == "pts_gap":
        row[3]["pts"] += 1
    elif change == "not_key":
        row[0]["flags"] = "__"
    elif change == "missing":
        row[3].pop("dts")
    elif change == "short_duration":
        row.pop()
    assert concat_copy.plan(job, tmp_path, script) is None


def test_bgm_and_user_audio_controls_remain_for_final_export(candidate, tmp_path, monkeypatch):
    job, script, _, _ = candidate
    job["options"].update(source_volume=0.2, bgm_volume=0.8)
    job["inputs"]["bgm"] = script["bgm"] = "input/bgm.mp3"
    result = concat_copy.plan(job, tmp_path, script)
    run = Mock()
    monkeypatch.setattr(ffmpeg_util, "run", run)
    assert concat_copy.render_timeline(result, tmp_path) == tmp_path / "work/timeline.mov"
    assert len(run.call_args_list) == 3
    for call in run.call_args_list[:2]:
        args = call.args[0]
        assert args[args.index("-c:v") + 1] == "copy"
        assert "alac" in args
        assert "volume=" not in args[args.index("-af") + 1] and "-filter_complex" not in args
    assert run.call_args_list[-1].args[0][-3:-1] == ["-c", "copy"]
    assert job["options"]["source_volume"] == 0.2 and script["bgm"] == "input/bgm.mp3"


def test_none_mode_explicitly_drops_source_audio(candidate, tmp_path, monkeypatch):
    job, script, _, _ = candidate
    job["options"]["source_audio"] = "none"
    result = concat_copy.plan(job, tmp_path, script)
    run = Mock()
    monkeypatch.setattr(ffmpeg_util, "run", run)
    concat_copy.render_timeline(result, tmp_path)
    assert result.with_audio is False
    assert all("-an" in call.args[0] and "alac" not in call.args[0] for call in run.call_args_list[:2])


def test_probe_failure_is_ineligible_but_copy_failure_is_not_silently_success(candidate, tmp_path, monkeypatch):
    job, script, _, _ = candidate
    result = concat_copy.plan(job, tmp_path, script)
    monkeypatch.setattr(concat_copy, "_probe", Mock(side_effect=subprocess.TimeoutExpired("ffprobe", 120)))
    assert concat_copy.plan(job, tmp_path, script) is None
    monkeypatch.setattr(ffmpeg_util, "run", Mock(side_effect=ffmpeg_util.FFmpegError("copy failed")))
    with pytest.raises(ffmpeg_util.FFmpegError, match="copy failed"):
        concat_copy.render_timeline(result, tmp_path)


@pytest.mark.parametrize("metadata", [None, [], {"streams": None}, {"streams": [None]},
                                      {"streams": [], "format": {}}])
def test_malformed_probe_metadata_is_ineligible(candidate, tmp_path, monkeypatch, metadata):
    job, script, _, _ = candidate
    monkeypatch.setattr(concat_copy, "_probe", lambda *args, **kwargs: metadata)
    assert concat_copy.plan(job, tmp_path, script) is None


@pytest.mark.parametrize("field,value", [("w", 90), ("h", 160), ("fps", 24)])
def test_requested_target_is_not_silently_changed(candidate, tmp_path, field, value):
    job, script, _, _ = candidate
    script["target"][field] = value
    assert concat_copy.plan(job, tmp_path, script) is None


def test_none_without_audio_is_supported_but_mixed_stream_structure_falls_back(candidate, tmp_path):
    job, script, metadata, _ = candidate
    job["options"]["source_audio"] = "none"
    metadata[0]["streams"].pop()
    assert concat_copy.plan(job, tmp_path, script) is None
    metadata[1]["streams"].pop()
    assert concat_copy.plan(job, tmp_path, script).with_audio is False


@pytest.fixture(scope="module")
def real_media(tmp_path_factory):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("Real FFmpeg and FFprobe are required for offline media integration")
    root = tmp_path_factory.mktemp("concat-copy-real")
    (root / "input").mkdir()
    (root / "work").mkdir()
    for name, color, frequency in (("a", "red", 440), ("b", "blue", 880)):
        result = subprocess.run([
            ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=25:d=2",
            "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=44100:duration=2",
            "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast",
            "-pix_fmt", "yuv420p", "-g", "50", "-video_track_timescale", "12800",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", str(root / "input" / f"{name}.mp4"),
        ], capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr[-1000:]
    return root, ffmpeg, ffprobe


def _decoded_frames(ffmpeg, path):
    result = subprocess.run([ffmpeg, "-v", "error", "-i", str(path), "-map", "0:v:0", "-an",
                             "-f", "framemd5", "-"], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-1000:]
    return [line.rsplit(",", 1)[-1].strip() for line in result.stdout.splitlines()
            if line and not line.startswith("#")]


def _decoded_audio(ffmpeg, path, duration=None):
    args = [ffmpeg, "-v", "error", "-i", str(path)]
    if duration is not None:
        args += ["-t", str(duration)]
    result = subprocess.run([*args, "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "44100",
                             "-f", "f32le", "-"], capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr[-1000:]
    return np.frombuffer(result.stdout, dtype="<f4")


@pytest.mark.parametrize("audio", ["original", "none"])
def test_real_25fps_sources_copy_with_every_frame_and_audio_semantics(real_media, monkeypatch, audio):
    root, ffmpeg, ffprobe = real_media
    monkeypatch.setattr(ffmpeg_util, "ffprobe_exe", lambda: ffprobe)
    monkeypatch.setattr(ffmpeg_util, "ffmpeg_exe", lambda: ffmpeg)
    job, script = _job_script(root, audio=audio, fps=30)
    result = concat_copy.plan(job, root, script, allow_source_fps=True)
    assert result is not None
    assert result.source_fps == 25
    timeline = concat_copy.render_timeline(result, root)
    actual = concat_copy._probe(timeline)
    video = next(row for row in actual["streams"] if row["codec_type"] == "video")
    assert video["avg_frame_rate"] == "25/1"
    assert int(video["nb_frames"]) == 100
    expected = _decoded_frames(ffmpeg, root / "input/a.mp4") + _decoded_frames(ffmpeg, root / "input/b.mp4")
    assert _decoded_frames(ffmpeg, timeline) == expected
    audios = [row for row in actual["streams"] if row["codec_type"] == "audio"]
    if audio == "original":
        assert len(audios) == 1 and audios[0]["codec_name"] == "alac"
        assert audios[0]["sample_rate"] == "44100" and audios[0]["channels"] == 2
        assert abs(float(audios[0]["duration"]) - 4) <= 1 / 44100
        expected_audio = np.concatenate([_decoded_audio(ffmpeg, root / "input/a.mp4", 2),
                                         _decoded_audio(ffmpeg, root / "input/b.mp4", 2)])
        actual_audio = _decoded_audio(ffmpeg, timeline)
        assert len(actual_audio) == len(expected_audio)
        np.testing.assert_allclose(actual_audio, expected_audio, atol=1e-6, rtol=0)
    else:
        assert audios == []


def test_real_probe_detects_different_h264_extradata(real_media, monkeypatch):
    root, ffmpeg, ffprobe = real_media
    monkeypatch.setattr(ffmpeg_util, "ffprobe_exe", lambda: ffprobe)
    alternate = root / "input/alternate.mp4"
    result = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(root / "input/b.mp4"),
                             "-c:v", "libx264", "-profile:v", "baseline", "-pix_fmt", "yuv420p",
                             "-c:a", "copy", str(alternate)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-1000:]
    job, script = _job_script(root)
    job["media"][1]["path"] = script["segments"][1]["src"] = "input/alternate.mp4"
    assert concat_copy.plan(job, root, script) is None
