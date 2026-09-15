import json
from unittest import mock

from app.stages import script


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
