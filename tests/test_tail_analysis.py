from pathlib import Path
from unittest import mock

from app.stages import tail_analysis


def test_signal_decision_preserves_normal_tail(monkeypatch):
    monkeypatch.setattr(tail_analysis.ffmpeg_util, "run", lambda *args, **kwargs: "")

    result = tail_analysis._signal_decision(Path("episode.mp4"), 120.0)

    assert result["trimmed"] is False
    assert result["cut_at"] == 120.0


def test_signal_decision_trims_freeze_that_reaches_end(monkeypatch):
    monkeypatch.setattr(
        tail_analysis.ffmpeg_util,
        "run",
        lambda *args, **kwargs: "freeze_start: 8.200\nfreeze_duration: 3.800",
    )

    result = tail_analysis._signal_decision(Path("episode.mp4"), 120.0)

    assert result["trimmed"] is True
    assert result["type"] == "freeze"
    assert result["cut_at"] == 116.2


def test_signal_decision_trims_black_tail(monkeypatch):
    monkeypatch.setattr(
        tail_analysis.ffmpeg_util,
        "run",
        lambda *args, **kwargs: "black_start:9.000 black_end:12.000 black_duration:3.000",
    )

    result = tail_analysis._signal_decision(Path("episode.mp4"), 120.0)

    assert result["trimmed"] is True
    assert result["type"] == "black"
    assert result["cut_at"] == 117.0


def test_run_skips_model_when_local_signal_already_trims(tmp_path, monkeypatch):
    (tmp_path / "work").mkdir()
    job = {
        "id": "tail-local-decision",
        "media": [{"path": "input/episode.mp4", "duration": 120.0}],
        "stages": {"tail_analysis": {"message": "", "progress": 0}},
        "artifacts": {},
        "usage": {},
    }
    monkeypatch.setattr(
        tail_analysis,
        "_signal_decision",
        lambda *_args: {
            "cut_at": 117.0,
            "trimmed": True,
            "type": "black",
            "confidence": 0.99,
            "reason": "local decision",
        },
    )
    model = mock.Mock()
    monkeypatch.setattr(tail_analysis, "_model_decision", model)
    monkeypatch.setattr(tail_analysis.jobstore, "save", lambda *_args: None)
    monkeypatch.setattr(tail_analysis.jobstore, "add_usage", lambda *_args: None)

    tail_analysis.run(job, tmp_path)

    model.assert_not_called()
    assert job["usage"] == {}
