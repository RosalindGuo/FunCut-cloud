"""Restore is read-only; edited submissions use normal authorization and billing."""

import json
import sqlite3
from threading import Event, Thread
from unittest.mock import Mock
from urllib.parse import unquote

from fastapi.testclient import TestClient
import pytest

from app import auth, call_records, credits, ffmpeg_util, jobstore, main, orchestrator
from app.stages import zhuque_client


@pytest.fixture
def draft_site(tmp_path, monkeypatch):
    monkeypatch.setattr(main.settings, "storage_dir", str(tmp_path))
    for module in (auth, credits):
        monkeypatch.setattr(module, "DB_PATH", tmp_path / "app.db")
    auth.init_db()
    credits.init_db()
    with credits._connect() as db:
        db.executemany("INSERT INTO credit_accounts(user_id,balance) VALUES (?,30)", [(1,), (2,)])
    user = auth.CurrentUser(1, "")
    monkeypatch.setitem(main.app.dependency_overrides, auth.get_current_user, lambda: user)
    submit = Mock()
    monkeypatch.setattr(main.orchestrator, "submit", submit)
    monkeypatch.setattr(ffmpeg_util, "probe", lambda path: {"duration": 8.25, "width": 640, "height": 360})

    source = jobstore.create_job({"mode": "concat", "bgm_source": "upload", "dedupe_enabled": False,
                                  "concat_trim_seconds": 2.5, "concat_trim_enabled": True,
                                  "text_overlay_x": 0, "text_overlay_opacity": 0})
    source["status"] = "failed"
    source["billing"] = {"amount": 3, "status": "refunded"}
    source["inputs"] = {"videos": ["input/v0_a.mp4", "input/v1_b.mp4"], "bgm": "input/bgm_old.mp3",
                        "outro": "input/outro_old.mp4", "dedupe_overlay": "input/dedupe_old.png"}
    root = jobstore.job_dir(source["id"])
    for filename in [*source["inputs"]["videos"], *(source["inputs"][k] for k in ("bgm", "outro", "dedupe_overlay"))]:
        (root / filename).write_bytes(filename.encode())
    (root / "work/subtitles.srt").write_text("old subtitles")
    source["artifacts"]["subtitles"] = [{"path": "work/subtitles.srt"}]
    jobstore.save(source)
    auth.bind_job(source["id"], user.id)

    client = TestClient(main.app, base_url="https://funcut.example.test")
    yield client, user, source, submit
    client.close()


def test_restore_reads_original_configuration_and_inputs_without_generating(draft_site):
    client, user, source, submit = draft_site
    path = f"/api/jobs/{source['id']}/draft"
    response = client.get(path)
    assert response.status_code == 200
    draft = response.json()
    assert draft["options"] == {**source["options"], "task_name": "a"}
    assert [item["name"] for item in draft["videos"]] == ["a.mp4", "b.mp4"]
    assert [item["duration"] for item in draft["videos"]] == [8.25, 8.25]
    assert set(draft["attachments"]) == {"bgm", "outro", "dedupe_overlay"}
    assert client.get(path + "/media/videos/1").content == b"input/v1_b.mp4"
    assert response.headers["Cache-Control"] == "no-store"
    assert len(jobstore.list_jobs()) == 1
    assert credits.account_payload(user)["frozen"] == 0
    submit.assert_not_called()


def test_edit_generate_accepts_mixed_order_and_preserves_failed_job(draft_site):
    client, user, source, submit = draft_site
    root = jobstore.job_dir(source["id"])
    original = (root / "job.json").read_bytes()
    request = {"mode": "concat", "orientation": "portrait", "concat_trim_enabled": "true", "concat_trim_seconds": "1.5",
               "draft_source_job_id": source["id"], "draft_media": json.dumps({"videos": [1, None, 0], "bgm": True}),
               "bgm_source": "upload", "quoted_credits": "3", "pricing_version": credits.pricing_rules_payload()["version"]}
    files = {"videos": ("new.mp4", b"new video", "video/mp4"), "outro": ("new-end.mp4", b"new end", "video/mp4")}
    conflict = client.post("/api/jobs", data={**request, "quoted_credits": "2"}, files=files)
    assert conflict.status_code == 409
    assert len(jobstore.list_jobs()) == 1
    assert credits.account_payload(user)["frozen"] == 0
    submit.assert_not_called()

    response = client.post("/api/jobs", data=request, files=files)
    assert response.status_code == 200, response.text
    job_id = response.json()["id"]
    job = jobstore.load(job_id)
    new_root = jobstore.job_dir(job_id)
    assert job["draft_source_job_id"] == source["id"]
    assert job["options"]["task_name"] == "b"
    assert job["options"]["concat_trim_seconds"] == 1.5
    assert job["options"]["orientation"] == "portrait"
    assert [(new_root / name).read_bytes() for name in job["inputs"]["videos"]] == [b"input/v1_b.mp4", b"new video", b"input/v0_a.mp4"]
    assert (new_root / job["inputs"]["bgm"]).read_bytes() == b"input/bgm_old.mp3"
    assert (new_root / job["inputs"]["outro"]).read_bytes() == b"new end"
    assert "dedupe_overlay" not in job["inputs"] and "subtitles" not in job["artifacts"]
    assert (root / "job.json").read_bytes() == original
    assert (root / source["inputs"]["outro"]).read_bytes() == b"input/outro_old.mp4"
    assert credits.account_payload(user)["frozen"] == 3
    submit.assert_called_once_with(job_id)


def test_named_job_uses_one_name_in_records_events_and_export(draft_site):
    client, user, source, _ = draft_site
    title = "雨夜/归来"
    request = {"mode": "concat", "draft_source_job_id": source["id"], "draft_media": '{"videos":[1]}',
               "task_name": f" {title} ", "quoted_credits": "3",
               "pricing_version": credits.pricing_rules_payload()["version"]}
    response = client.post("/api/jobs", data=request)
    assert response.status_code == 200, response.text
    job_id = response.json()["id"]
    job = jobstore.load(job_id)
    assert job["options"]["task_name"] == title
    job["status"] = "done"
    job["artifacts"]["final"] = "output/final.mp4"
    (jobstore.job_dir(job_id) / job["artifacts"]["final"]).write_bytes(b"clip")
    jobstore.save(job)

    records = {record["id"]: record for record in client.get("/api/jobs").json()}
    assert records[source["id"]]["name"] == "a"
    assert records[job_id]["name"] == title and records[job_id]["has_output"]
    detail_url = f"/api/jobs/{job_id}"
    assert client.get(detail_url).json()["name"] == title
    event = client.get(detail_url + "/events")
    assert json.loads(event.text.removeprefix("data: "))["name"] == title

    download = client.get(detail_url + "/download")
    assert download.content == b"clip"
    disposition = unquote(download.headers["content-disposition"])
    assert disposition.startswith("attachment;") and disposition.endswith("雨夜_归来-剧集智能拼接-01.mp4")
    preview = client.get(detail_url + "/download?preview=1", headers={"Range": "bytes=1-2"})
    assert preview.status_code == 206 and preview.content == b"li"
    assert preview.headers["content-disposition"].startswith("inline;")
    user.id = 2
    assert client.get(detail_url + "/download?preview=1").status_code == 404


def test_only_source_owner_can_restore_or_reuse_and_missing_media_does_not_charge(draft_site):
    client, user, source, submit = draft_site
    path = f"/api/jobs/{source['id']}/draft"
    request = {"mode": "concat", "draft_source_job_id": source["id"], "draft_media": '{"videos":[0]}',
               "quoted_credits": "3", "pricing_version": credits.pricing_rules_payload()["version"]}
    user.id = 2
    assert client.get(path).status_code == 404
    assert client.get(path + "/media/videos/0").status_code == 404
    assert client.post("/api/jobs", data=request).status_code == 404
    user.id = 1
    (jobstore.job_dir(source["id"]) / source["inputs"]["videos"][0]).unlink()
    assert client.get(path).json()["videos"][0]["available"] is False
    assert client.post("/api/jobs", data=request).status_code == 410
    assert len(jobstore.list_jobs()) == 1
    assert credits.account_payload(user)["frozen"] == 0
    submit.assert_not_called()


def test_narration_speed_validation_and_draft_round_trip(draft_site, monkeypatch):
    client, user, source, submit = draft_site
    monkeypatch.setattr(main, "_asr_ready", lambda: True)
    monkeypatch.setattr(main, "_tts_ready", lambda language: True)
    monkeypatch.setattr(zhuque_client, "configured", lambda task_code: True)
    source["options"].update(mode="narration", narration_speed=0.5)
    jobstore.save(source)
    path = f"/api/jobs/{source['id']}/draft"
    assert client.get(path).json()["options"]["narration_speed"] == 0.5
    request = {"mode": "narration", "draft_source_job_id": source["id"], "draft_media": '{"videos":[0]}',
               "quoted_credits": "10", "pricing_version": credits.pricing_rules_payload()["version"]}
    for value in ("0.45", "1.13", "2.05", "nan", "inf", "abc"):
        assert client.post("/api/jobs", data={**request, "narration_speed": value}).status_code == 422
    submit.assert_not_called()
    assert credits.account_payload(user)["frozen"] == 0

    result = client.post("/api/jobs", data={**request, "narration_speed": "2.0"})
    assert result.status_code == 200, result.text
    created = jobstore.load(result.json()["id"])
    assert created["options"]["narration_speed"] == 2.0
    assert jobstore.load(source["id"])["options"]["narration_speed"] == 0.5
    assert credits.account_payload(user)["frozen"] == 10
    submit.assert_called_once_with(created["id"])


def enqueue_sample(client, source, title):
    response = client.post("/api/jobs", data={
        "mode": "concat", "task_name": title, "draft_source_job_id": source["id"],
        "draft_media": '{"videos":[0]}', "quoted_credits": "3",
        "pricing_version": credits.pricing_rules_payload()["version"],
    })
    assert response.status_code == 200, response.text
    return response.json()["id"]


def test_multiple_submissions_and_idempotent_queue_cancel(draft_site, monkeypatch):
    client, user, source, submit = draft_site
    first = enqueue_sample(client, source, "第一条")
    second = enqueue_sample(client, source, "第二条")
    assert first != second and submit.call_count == 2
    assert credits.account_payload(user)["frozen"] == 6
    url = f"/api/jobs/{first}/cancel"
    user.id, user.role = 2, "admin"
    assert client.post(url).status_code == 404
    user.id, user.role = 1, "user"
    for _ in range(2):
        response = client.post(url)
        assert response.status_code == 200
        result = response.json()
        assert result["job"]["status"] == "cancelled"
        assert result["job"]["billing"]["status"] == "refunded"
        assert (result["credits"]["balance"], result["credits"]["frozen"]) == (27, 3)
    assert jobstore.load(second)["status"] == "queued"

    probe = Mock(side_effect=AssertionError("Cancelled task executed"))
    monkeypatch.setitem(orchestrator._STAGE_FUNCS, "probe", probe)
    orchestrator._run_job(first)
    probe.assert_not_called()
    event = client.get(f"/api/jobs/{first}/events")
    assert json.loads(event.text.removeprefix("data: "))["status"] == "cancelled"
    with credits._connect() as db:
        refunds = db.execute("SELECT amount FROM credit_transactions WHERE job_id = ? AND type = 'job_refund'", (first,)).fetchall()
    assert [row["amount"] for row in refunds] == [3]


def test_worker_claim_blocks_queue_cancellation(draft_site, monkeypatch):
    client, user, source, _ = draft_site
    job_id = enqueue_sample(client, source, "运行边界")
    claimed, release = Event(), Event()

    def stop_after_claim(*args):
        claimed.set()
        assert release.wait(timeout=8)
        raise RuntimeError("isolated fixture stops before any further stages")

    monkeypatch.setitem(orchestrator._STAGE_FUNCS, "probe", stop_after_claim)
    worker = Thread(target=orchestrator._run_job, args=(job_id,))
    worker.start()
    try:
        assert claimed.wait(timeout=5)
        assert client.post(f"/api/jobs/{job_id}/cancel").status_code == 409
        assert jobstore.load(job_id)["status"] == "running"
        assert credits.account_payload(user)["frozen"] == 3
    finally:
        release.set()
        worker.join(timeout=8)
    assert not worker.is_alive()
    assert jobstore.load(job_id)["status"] == "failed"


def test_restart_recovers_cancel_refund_and_only_restores_admitted_jobs(draft_site, monkeypatch):
    client, user, source, submit = draft_site
    cancelled = enqueue_sample(client, source, "待确认退回")
    waiting = enqueue_sample(client, source, "恢复排队")
    jobstore.create_job({"mode": "concat"})
    with monkeypatch.context() as scoped:
        scoped.setattr(credits, "settle_job", Mock(side_effect=sqlite3.OperationalError("isolated database outage")))
        assert client.post(f"/api/jobs/{cancelled}/cancel").status_code == 503
    assert jobstore.load(cancelled)["status"] == "cancelled"
    assert credits.account_payload(user)["frozen"] == 6
    jobs = jobstore.list_jobs()
    orchestrator.reconcile_finished_job_charges(jobs)
    assert jobstore.load(cancelled)["billing"]["status"] == "refunded"
    assert credits.account_payload(user)["frozen"] == 3
    submit.reset_mock()
    orchestrator.restore_queued_jobs(jobs)
    submit.assert_called_once_with(waiting)


@pytest.mark.parametrize("retry", [False, True])
def test_admission_save_failure_refunds_and_removes_new_ownership(draft_site, monkeypatch, retry):
    client, user, source, submit = draft_site
    original_save = jobstore.save

    def fail_admission_save(job):
        if job.get("billing", {}).get("status") == "reserved":
            raise OSError("isolated admitted job save failure")
        original_save(job)

    monkeypatch.setattr(jobstore, "save", fail_admission_save)
    quote = {"quoted_credits": "3", "pricing_version": credits.pricing_rules_payload()["version"]}
    with pytest.raises(OSError, match="isolated admitted job save failure"):
        if retry:
            client.post(f"/api/jobs/{source['id']}/retry", data=quote)
        else:
            client.post("/api/jobs", data={**quote, "mode": "concat", "bgm_source": "none"},
                        files={"videos": ("clip.mp4", b"synthetic video", "video/mp4")})
    account = credits.account_payload(user)
    assert (account["balance"], account["frozen"]) == (30, 0)
    assert credits.reserved_job_ids() == []
    assert auth.list_owned_job_ids(user) == {source["id"]}
    assert [job["id"] for job in jobstore.list_jobs()] == [source["id"]]
    submit.assert_not_called()


def test_restart_refunds_incomplete_and_missing_admissions_once(draft_site):
    client, user, source, submit = draft_site
    waiting = enqueue_sample(client, source, "恢复排队")
    partial = jobstore.create_job({"mode": "concat"})
    credits.reserve_for_job(user.id, partial["id"], {"amount": 3})
    auth.bind_job(partial["id"], user.id)
    missing = "missing-admission-job"
    credits.reserve_for_job(user.id, missing, {"amount": 3})
    assert credits.account_payload(user)["frozen"] == 9

    for _ in range(2):
        orchestrator.reconcile_finished_job_charges(jobstore.list_jobs())
    recovered = jobstore.load(partial["id"])
    assert recovered["status"] == "failed" and recovered["billing"]["status"] == "refunded"
    assert credits.reserved_job_ids() == [waiting]
    account = credits.account_payload(user)
    assert (account["balance"], account["frozen"]) == (27, 3)
    submit.reset_mock()
    orchestrator.restore_queued_jobs(jobstore.list_jobs())
    submit.assert_called_once_with(waiting)


def test_artifact_cannot_escape_to_sibling_with_same_path_prefix(draft_site):
    client, _, source, _ = draft_site
    directory = jobstore.job_dir(source["id"])
    sibling = directory.with_name(directory.name + "-adjacent")
    sibling.mkdir()
    (sibling / "secret.txt").write_text("adjacent file", encoding="utf-8")
    route = f"/api/jobs/{source['id']}/artifact"
    assert client.get(route, params={"name": "work/subtitles.srt"}).status_code == 200
    assert client.get(route, params={"name": f"../{sibling.name}/secret.txt"}).status_code == 404


def test_only_admin_can_download_raw_gateway_call_records(draft_site):
    client, user, source, _ = draft_site
    directory = jobstore.job_dir(source["id"])
    trace = json.dumps({"event": "response", "fields": {"actual_price": 1}}) + "\n"
    (directory / call_records.FILENAME).write_text(trace, encoding="utf-8")
    route = f"/api/jobs/{source['id']}/artifact"
    assert client.get(route, params={"name": call_records.FILENAME}).status_code == 404
    assert client.get(route, params={"name": f"work/../{call_records.FILENAME}"}).status_code == 404
    assert client.get(route, params={"name": "work/subtitles.srt"}).status_code == 200
    user.role = "admin"
    assert client.get(route, params={"name": call_records.FILENAME}).content.decode().strip() == trace.strip()
