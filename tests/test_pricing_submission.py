"""Admission prices verified saved video files before any reserve or worker call."""
import asyncio
import inspect
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException, UploadFile
import pytest

from app import credits, ffmpeg_util, jobstore, main


@pytest.fixture
def admission(tmp_path, monkeypatch):
    monkeypatch.setattr(main.settings, "storage_dir", str(tmp_path))
    reserve, submit, bind = Mock(), Mock(), Mock()
    monkeypatch.setattr(credits, "reserve_for_job", reserve)
    monkeypatch.setattr(credits, "account_payload", lambda user: {})
    monkeypatch.setattr(main.auth, "bind_job", bind)
    monkeypatch.setattr(main.auth, "require_job_access", lambda *args: None)
    monkeypatch.setattr(main.orchestrator, "submit", submit)
    probe = Mock(return_value={"duration": 301, "width": 640, "height": 360, "has_audio": True})
    monkeypatch.setattr(ffmpeg_util, "probe", probe)
    return SimpleNamespace(root=tmp_path, reserve=reserve, submit=submit, bind=bind, probe=probe)


def create_args(**overrides):
    args = {name: p.default.default for name, p in inspect.signature(main.create_job).parameters.items()
        if hasattr(p.default, "default")}
    args.update(user=SimpleNamespace(id=42), mode="beat", enable_safety_audit=False, bgm_source="none",
        videos=[UploadFile(filename="one.mp4", file=io.BytesIO(b"uploaded-primary-video"))],
        quoted_credits=3, pricing_version="2026-12-02")
    args.update(overrides)
    return args


def test_new_job_records_verified_duration_and_complete_breakdown(admission):
    result = asyncio.run(main.create_job(**create_args()))
    job = jobstore.load(result["id"])
    assert job["options"]["input_duration_seconds"] == 301
    assert job["options"]["pricing_version"] == "2026-12-02"
    assert job["billing"]["amount"] == 3
    assert job["billing"]["breakdown"] == result["billing"]["breakdown"]
    admission.reserve.assert_called_once()
    admission.submit.assert_called_once_with(job["id"])
    assert admission.probe.call_args.args[0].read_bytes() == b"uploaded-primary-video"


@pytest.mark.parametrize("quote,version", [(2, "2026-12-02"), (3, "2026-10-10"), (3, "old"), (None, ""), (None, "2026-12-02")])
def test_stale_missing_or_underquoted_request_never_freezes_credits(admission, quote, version):
    with pytest.raises(HTTPException) as failure:
        asyncio.run(main.create_job(**create_args(quoted_credits=quote, pricing_version=version)))
    assert failure.value.status_code == 409
    assert failure.value.detail["billing"]["amount"] == 3
    assert failure.value.detail["input_duration_seconds"] == 301
    assert failure.value.detail["pricing_version"] == "2026-12-02"
    admission.reserve.assert_not_called()
    admission.submit.assert_not_called()
    admission.bind.assert_not_called()
    assert not list(main.settings.jobs_root.glob("*/job.json"))


@pytest.mark.parametrize("duration", [0, -1, float("nan"), float("inf")])
def test_invalid_probe_duration_never_freezes_credits(admission, duration):
    admission.probe.return_value["duration"] = duration
    with pytest.raises(HTTPException) as failure:
        asyncio.run(main.create_job(**create_args()))
    assert failure.value.status_code == 400
    admission.reserve.assert_not_called()
    admission.submit.assert_not_called()


def test_probe_failure_never_freezes_credits(admission):
    admission.probe.side_effect = ffmpeg_util.FFmpegError("unreadable video")
    with pytest.raises(HTTPException) as failure:
        asyncio.run(main.create_job(**create_args()))
    assert failure.value.status_code == 400
    admission.reserve.assert_not_called()
    admission.submit.assert_not_called()


def test_only_primary_video_durations_count_not_bgm_outro_overlay(admission):
    admission.probe.side_effect = [{"duration": 299, "width": 320, "height": 180}, {"duration": 2, "width": 320, "height": 180}]
    result = asyncio.run(main.create_job(**create_args(
        videos=[UploadFile(filename=f"{i}.mp4", file=io.BytesIO(b"video")) for i in range(2)],
        outro=UploadFile(filename="outro.mp4", file=io.BytesIO(b"outro")),
        dedupe_overlay=UploadFile(filename="overlay.png", file=io.BytesIO(b"image")),
    )))
    assert jobstore.load(result["id"])["options"]["input_duration_seconds"] == 301
    assert admission.probe.call_count == 2


@pytest.mark.parametrize("saved_safety", [None, False, True])
def test_retry_reprobes_and_reprices_without_mutating_history(admission, saved_safety):
    options = {"mode": "concat", "target_duration": 600, "input_duration_seconds": 2, "pricing_version": "old"}
    if saved_safety is not None:
        options["enable_safety_audit"] = saved_safety
    source = jobstore.create_job(options)
    source["status"] = "failed"
    source["billing"] = {"amount": 5, "status": "refunded"}
    source["inputs"]["videos"] = ["input/v0.mp4"]
    (jobstore.job_dir(source["id"]) / "input/v0.mp4").write_bytes(b"old-video")
    jobstore.save(source)
    original = (jobstore.job_dir(source["id"]) / "job.json").read_bytes()
    admission.probe.return_value["duration"] = 601
    expected = 8 if saved_safety else 5
    result = main.retry_failed_job(source["id"], user=SimpleNamespace(id=42), quoted_credits=expected, pricing_version="2026-12-02")
    retry = jobstore.load(result["id"])
    assert retry["options"]["input_duration_seconds"] == 601
    assert retry["billing"]["amount"] == expected
    assert retry["options"]["enable_safety_audit"] is bool(saved_safety)
    assert len(retry["billing"]["breakdown"]) == (2 if saved_safety else 1)
    assert (jobstore.job_dir(source["id"]) / "job.json").read_bytes() == original
    assert retry["id"] != source["id"]
    admission.reserve.assert_called_once()


def test_new_submission_safety_default_does_not_silently_opt_into_paid_review(admission):
    default = inspect.signature(main.create_job).parameters["enable_safety_audit"].default.default
    assert default is False
    args = create_args()
    args["enable_safety_audit"] = default
    result = asyncio.run(main.create_job(**args))
    job = jobstore.load(result["id"])
    assert job["options"]["enable_safety_audit"] is False
    assert job["billing"]["amount"] == 3


@pytest.mark.parametrize("quoted,accepted", [(3, False), (6, True)])
def test_safety_selection_is_quoted_and_reserved_before_worker(admission, monkeypatch, quoted, accepted):
    for key, value in {
        "enabled": True,
        "base_url": "https://gateway.invalid",
        "system": "zhangshi",
        "system_id": "zhangshi",
        "model_api_key": "pricing-model-test-key",
        "tool_api_key": "pricing-tool-test-key",
        "operator": "pricing-test-operator",
        "safety_task_code": "fixture-safety",
    }.items():
        monkeypatch.setattr(main.settings.zhuque, key, value)
    args = create_args(enable_safety_audit=True, quoted_credits=quoted)
    if not accepted:
        with pytest.raises(HTTPException) as failure:
            asyncio.run(main.create_job(**args))
        assert failure.value.status_code == 409
        assert failure.value.detail["billing"]["amount"] == 6
        admission.reserve.assert_not_called()
        admission.submit.assert_not_called()
        return
    result = asyncio.run(main.create_job(**args))
    assert jobstore.load(result["id"])["options"]["enable_safety_audit"] is True
    assert result["billing"]["amount"] == 6
    assert admission.reserve.call_args.args[2]["breakdown"][-1]["amount"] == 3
    admission.submit.assert_called_once()


def test_duration_probe_rejects_non_video_stream_and_input_escape(admission):
    job = jobstore.create_job({})
    job["inputs"]["videos"] = ["input/audio.mp4"]
    (jobstore.job_dir(job["id"]) / "input/audio.mp4").write_bytes(b"audio only")
    admission.probe.return_value.update(width=0, height=0)
    with pytest.raises(HTTPException):
        main._verified_input_duration(job)
    escaped = admission.root / "unrelated.mp4"
    escaped.write_bytes(b"outside input")
    job["inputs"]["videos"] = [str(escaped)]
    with pytest.raises(HTTPException):
        main._verified_input_duration(job)
    assert admission.probe.call_count == 1
