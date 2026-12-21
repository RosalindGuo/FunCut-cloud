"""Optional manual episode endings replace automatic/model tail detection."""
import asyncio
import inspect
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException, UploadFile
import pytest

from app import credits, ffmpeg_util, jobstore, main, orchestrator
from app.stages import script


def script_job(tmp_path, enabled=False, seconds=2, durations=(4, 6, 8), outro=1):
    (tmp_path / "work").mkdir(exist_ok=True)
    return {
        "options": {"mode": "concat", "concat_trim_enabled": enabled, "concat_trim_seconds": seconds},
        "media": [{"path": f"input/ep{i}.mp4", "duration": duration} for i, duration in enumerate(durations)],
        "inputs": {"videos": [f"input/ep{i}.mp4" for i in range(len(durations))], "outro": "input/outro.mp4" if outro else ""},
        # A corrupt old artifact proves the new script never reads it.
        "artifacts": {"tail_analysis": "work/missing-old-tail-analysis.json", "outro_info": {"duration": outro}},
        "stages": {"script": {"message": ""}},
    }


@pytest.mark.parametrize("seconds,expected", [(2, [2, 4, 6, 1]), (1.25, [2.75, 4.75, 6.75, 1])])
def test_manual_trim_covers_every_episode_including_last_but_not_outro(tmp_path, seconds, expected):
    job = script_job(tmp_path, enabled=True, seconds=seconds)
    script.run(job, tmp_path)
    plan = json.loads((tmp_path / "work/script.json").read_text(encoding="utf-8"))
    assert [row["duration"] for row in plan["segments"]] == expected
    assert [row["src"] for row in plan["segments"]] == ["input/ep0.mp4", "input/ep1.mp4", "input/ep2.mp4", "input/outro.mp4"]
    assert plan["segments"][-1]["outro"] is True
    assert plan["total_duration"] == sum(expected)


def test_disabled_and_legacy_jobs_preserve_every_full_episode(tmp_path):
    for legacy in (False, True):
        job = script_job(tmp_path, seconds=999)
        if legacy:
            job["options"].pop("concat_trim_enabled")
            job["options"].pop("concat_trim_seconds")
        script.run(job, tmp_path)
        plan = json.loads((tmp_path / "work/script.json").read_text(encoding="utf-8"))
        assert [row["duration"] for row in plan["segments"]] == [4, 6, 8, 1]


def test_manual_trim_does_not_silently_drop_a_small_valid_episode(tmp_path):
    job = script_job(tmp_path, enabled=True, durations=(4, 2.1), outro=0)
    script.run(job, tmp_path)
    plan = json.loads((tmp_path / "work/script.json").read_text(encoding="utf-8"))
    assert [row["duration"] for row in plan["segments"]] == [2, 0.1]


@pytest.mark.parametrize("seconds", [0, -1, float("nan"), float("inf"), "not-a-number"])
def test_enabled_trim_rejects_invalid_parameters(seconds):
    with pytest.raises(ValueError, match="有效的正数"):
        script.concat_trim_seconds({"mode": "concat", "concat_trim_enabled": True, "concat_trim_seconds": seconds})


def test_manual_seconds_have_no_arbitrary_static_upper_bound(tmp_path):
    job = script_job(tmp_path, enabled=True, seconds=90, durations=(100, 110), outro=0)
    script.run(job, tmp_path)
    plan = json.loads((tmp_path / "work/script.json").read_text(encoding="utf-8"))
    assert [row["duration"] for row in plan["segments"]] == [10, 20]


@pytest.mark.parametrize("duration", [1, 2])
def test_manual_trim_rejects_any_episode_without_remaining_footage(tmp_path, duration):
    job = script_job(tmp_path, enabled=True, durations=(5, duration))
    with pytest.raises(ValueError, match="第 2 个素材.*没有可用画面"):
        script.run(job, tmp_path)
    assert not (tmp_path / "work/script.json").exists()


def test_safety_exclusions_apply_inside_manual_trim_and_never_restore_tail(tmp_path):
    job = script_job(tmp_path, enabled=True, durations=(10,), outro=0)
    job["options"].update(enable_safety_audit=True, safety_action="auto_remove")
    (tmp_path / "work/safety.json").write_text(json.dumps({"items": [
        {"video": 0, "start": 2, "end": 4, "severity": "block"},
    ]}), encoding="utf-8")
    job["artifacts"]["safety_audit"] = "work/safety.json"
    script.run(job, tmp_path)
    plan = json.loads((tmp_path / "work/script.json").read_text(encoding="utf-8"))
    assert [(row["start"], row["duration"]) for row in plan["segments"]] == [(0, 2), (4, 4)]
    assert all(row["start"] + row["duration"] <= 8 for row in plan["segments"])


@pytest.fixture
def admission(tmp_path, monkeypatch):
    monkeypatch.setattr(main.settings, "storage_dir", str(tmp_path))
    reserve, submit = Mock(), Mock()
    monkeypatch.setattr(credits, "reserve_for_job", reserve)
    monkeypatch.setattr(credits, "account_payload", lambda user: {})
    monkeypatch.setattr(main.auth, "bind_job", lambda *args: None)
    monkeypatch.setattr(main.auth, "require_job_access", lambda *args: None)
    monkeypatch.setattr(orchestrator, "submit", submit)
    probe = Mock(return_value={"duration": 301, "width": 640, "height": 360, "fps": 30})
    monkeypatch.setattr(ffmpeg_util, "probe", probe)
    return SimpleNamespace(probe=probe, reserve=reserve, submit=submit, root=tmp_path)


def submit_args(**overrides):
    args = {name: parameter.default.default for name, parameter in inspect.signature(main.create_job).parameters.items()
            if hasattr(parameter.default, "default")}
    args.update(user=SimpleNamespace(id=42), mode="concat", bgm_source="none", enable_safety_audit=False,
                videos=[UploadFile(filename="episode.mp4", file=io.BytesIO(b"primary-video"))],
                quoted_credits=3, pricing_version="2026-12-02")
    args.update(overrides)
    return args


def test_submission_saves_trim_settings_but_prices_original_input_duration(admission):
    admission.probe.return_value["duration"] = 601
    result = asyncio.run(main.create_job(**submit_args(concat_trim_enabled=True, concat_trim_seconds=2, quoted_credits=5)))
    job = jobstore.load(result["id"])
    assert job["options"]["concat_trim_enabled"] is True
    assert job["options"]["concat_trim_seconds"] == 2
    assert job["options"]["input_duration_seconds"] == 601
    assert job["billing"]["amount"] == 5  # Trimmed 599 seconds still uses the original 601-second source.
    admission.reserve.assert_called_once()


@pytest.mark.parametrize("seconds", [0, -1, float("nan"), float("inf")])
def test_invalid_submission_never_reaches_probe_or_freezes_credits(admission, seconds):
    with pytest.raises(HTTPException) as failure:
        asyncio.run(main.create_job(**submit_args(concat_trim_enabled=True, concat_trim_seconds=seconds)))
    assert failure.value.status_code == 400
    assert "正数" in failure.value.detail
    admission.probe.assert_not_called()
    admission.reserve.assert_not_called()
    admission.submit.assert_not_called()


def test_submission_validates_each_real_video_before_reserve(admission):
    admission.probe.side_effect = [{"duration": 4, "width": 320, "height": 180}, {"duration": 1, "width": 320, "height": 180}]
    with pytest.raises(HTTPException) as failure:
        asyncio.run(main.create_job(**submit_args(
            concat_trim_enabled=True, videos=[UploadFile(filename=f"{i}.mp4", file=io.BytesIO(b"video")) for i in range(2)],
            quoted_credits=5)))
    assert failure.value.status_code == 400
    assert "第 2 个素材" in failure.value.detail
    admission.reserve.assert_not_called()
    admission.submit.assert_not_called()
    assert not list(main.settings.jobs_root.glob("*/job.json"))


def test_non_concat_mode_ignores_trim_switch(admission):
    result = asyncio.run(main.create_job(**submit_args(mode="beat", concat_trim_enabled=True, concat_trim_seconds=999)))
    job = jobstore.load(result["id"])
    assert job["options"]["concat_trim_enabled"] is False
    assert job["billing"]["amount"] == 3


def failed_source(options):
    source = jobstore.create_job({"mode": "concat", **options})
    source["status"] = "failed"
    source["inputs"]["videos"] = ["input/ep.mp4"]
    (jobstore.job_dir(source["id"]) / "input/ep.mp4").write_bytes(b"primary-video")
    source["stages"]["probe"]["status"] = "done"
    source["media"] = [{"path": "input/ep.mp4", "duration": 999}]
    source["artifacts"]["tail_analysis"] = "work/tail_analysis.json"
    (jobstore.job_dir(source["id"]) / "work/tail_analysis.json").write_text('{"items":[{"video":0,"cut_at":1}]}')
    jobstore.save(source)
    return source


def test_legacy_retry_defaults_to_no_trim_and_cannot_reuse_old_tail_or_probe(admission):
    source = failed_source({})
    original = (jobstore.job_dir(source["id"]) / "job.json").read_bytes()
    result = main.retry_failed_job(source["id"], user=SimpleNamespace(id=42), quoted_credits=3, pricing_version="2026-12-02")
    cloned = jobstore.load(result["id"])
    assert cloned["options"]["concat_trim_enabled"] is False
    assert cloned["options"]["concat_trim_seconds"] == 2
    assert cloned["options"]["input_duration_seconds"] == 301
    assert "probe" not in cloned["reused_stages"]
    assert "tail_analysis" not in cloned["artifacts"]
    assert (jobstore.job_dir(source["id"]) / "job.json").read_bytes() == original


def test_retry_revalidates_enabled_trim_against_real_input(admission):
    source = failed_source({"concat_trim_enabled": True, "concat_trim_seconds": 2})
    admission.probe.return_value["duration"] = 1
    with pytest.raises(HTTPException, match="裁剪片尾"):
        main.retry_failed_job(source["id"], user=SimpleNamespace(id=42), quoted_credits=3, pricing_version="2026-12-02")
    admission.reserve.assert_not_called()
    admission.submit.assert_not_called()
    assert len(list(main.settings.jobs_root.glob("*/job.json"))) == 1


def test_orchestrator_never_calls_tail_model_or_uses_cached_concat_script(tmp_path, monkeypatch):
    monkeypatch.setattr(jobstore.settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(credits, "settle_job", Mock())
    job = jobstore.create_job({"mode": "concat", "concat_trim_enabled": True,
        "concat_trim_seconds": 2, "enable_safety_audit": True})
    job["reused_stages"] = ["tail_analysis", "probe", "script", "render"]
    job["inputs"]["videos"] = ["input/ep.mp4"]
    job["artifacts"]["script"] = "work/script.json"
    (jobstore.job_dir(job["id"]) / "work/script.json").write_text('{"segments":[{"duration":99}]}')
    jobstore.save(job)
    calls = {name: Mock() for name in orchestrator._STAGE_FUNCS}
    calls["probe"].side_effect = lambda current, directory: current.update(media=[{"path": "input/ep.mp4", "duration": 6}])
    calls["script"].side_effect = script.run
    calls["tail_analysis"].side_effect = AssertionError("automatic tail analysis must never execute")
    monkeypatch.setattr(orchestrator, "_STAGE_FUNCS", calls)
    orchestrator._run_job(job["id"])
    completed = jobstore.load(job["id"])
    assert completed["status"] == "done"
    assert completed["stages"]["tail_analysis"]["status"] == "skipped"
    plan = json.loads((jobstore.job_dir(job["id"]) / "work/script.json").read_text(encoding="utf-8"))
    assert plan["segments"][0]["duration"] == 4
    calls["tail_analysis"].assert_not_called()
    for stage in ("probe", "safety_audit", "script", "render"):
        calls[stage].assert_called_once()
