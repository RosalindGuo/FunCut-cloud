import json
from unittest import mock

from app.stages import script


def test_concat_trims_only_partial_boundary_dialogue_and_keeps_order(tmp_path):
    (tmp_path / "work").mkdir()
    (tmp_path / "work/subtitle.srt").write_text(
        "1\n00:00:08,000 --> 00:00:11,000\nFirst sentence.\n\n"
        "2\n00:00:12,000 --> 00:00:15,000\nSecond sentence.\n", encoding="utf-8")
    job = {"media": [{"path": "ep.mp4"}], "artifacts": {"subtitles": {"0": "work/subtitle.srt"}}}
    segments = [{"src": "ep.mp4", "start": 0, "duration": 10, "_safe_start": 0},
                {"src": "ep.mp4", "start": 13, "duration": 17, "_safe_start": 13}]
    note = script._trim_concat_dialogue(job, tmp_path, segments)
    assert [(s["start"], s["duration"]) for s in segments] == [(0, 8), (15, 15)]
    assert "半句对白" in note


def test_concat_without_subtitles_discloses_unverified_dialogue(tmp_path):
    job = {"media": [{"path": "ep.mp4"}], "artifacts": {}}
    segments = [{"src": "ep.mp4", "start": 0, "duration": 10, "_safe_start": 0}]
    note = script._trim_concat_dialogue(job, tmp_path, segments)
    assert "无对白时间轴" in note
    assert segments[0]["duration"] == 10


def test_concat_applies_blocked_range_filter(tmp_path, monkeypatch):
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "tail_analysis.json").write_text(
        json.dumps({
            "items": [{
                "video": 0,
                "cut_at": 30.0,
                "trimmed": False,
                "reason": "preserve story",
            }],
        }),
        encoding="utf-8",
    )
    job = {
        "options": {
            "mode": "concat",
            "enable_safety_audit": True,
            "safety_action": "auto_remove",
        },
        "media": [{"path": "input/episode.mp4", "duration": 30.0}],
        "artifacts": {"tail_analysis": "work/tail_analysis.json"},
        "stages": {"script": {"message": ""}},
    }
    monkeypatch.setattr(
        script.safety_audit,
        "safe_fragments",
        lambda *_args: [(0.0, 10.0), (12.0, 30.0)],
    )
    monkeypatch.setattr(script, "_append_outro", lambda *_args: None)
    finalize = mock.Mock()
    monkeypatch.setattr(script, "_finalize", finalize)

    script.run(job, tmp_path)

    segments = finalize.call_args.args[2]
    assert [(segment["start"], segment["duration"]) for segment in segments] == [
        (0.0, 10.0),
        (12.0, 18.0),
    ]
    assert "发布安全审核已处理 1 个风险片段" in job["stages"]["script"]["message"]
