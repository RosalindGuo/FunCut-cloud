from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from unittest.mock import Mock

import pytest
import requests

from app import call_records as records
from app.config import ZhuqueSettings
from app.stages import zhuque_client as client


def response(body):
    return Mock(status_code=200, json=Mock(return_value=body))


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(client.settings, 'zhuque', ZhuqueSettings(
        enabled=True, base_url='https://gateway.test', system='zhangshi',
        system_id='phoenix', stream_id='secret', auth_id='test',
        timeout=30, submit_timeout=5, submit_retries=1, poll_interval=0))


@pytest.mark.parametrize('kind', ['text', 'raw', 'audio', 'process'])
def test_sync_success_all_entry_points(tmp_path, monkeypatch, configured, kind):
    result = {'text': '{"ok": true}'} if kind == 'text' else {'audios': ['https://private/a.wav']}
    if kind == 'process':
        result = ['https://private/a.wav']
    body = {'status_code': 1, 'data': {'task_no': 'PGG-success', 'status': 2,
            'result': result, 'usage': {'input_tokens': 123},
            'estimate_price': '0.01230', 'currency': 'CNY'}}
    monkeypatch.setattr(client.HTTP, 'post', Mock(return_value=response(body)))
    with records.stage_context('our-job', kind, tmp_path):
        if kind == 'text':
            client.call_text_task('P_TEST', {})
        elif kind == 'raw':
            client.call_raw_task('P_TEST', {})
        elif kind == 'audio':
            client.call_audio_task('P_TEST', 'hello', voice_id='voice')
        else:
            client.process_audio('https://private/input.wav', 'our-request')
    saved = records.read(tmp_path)
    assert saved['task_ids'] == ['PGG-success']
    event = saved['events'][-1]
    assert event['fields']['data.estimate_price'] == '0.01230'
    assert event['fields']['data.usage.input_tokens'] == 123
    assert event['stage'] == kind
    raw = (tmp_path / records.FILENAME).read_text()
    assert 'private' not in raw and 'secret' not in raw


def test_async_poll_and_failure_recorded_before_exception(tmp_path, monkeypatch, configured):
    monkeypatch.setattr(client.HTTP, 'post', Mock(side_effect=[
        response({'data': {'status': 1, 'task_no': 'PGG-async'}}),
        response({'data': {'status': 3, 'result': {'reason': 'failed'},
                          'usage': {'total_tokens': 77}}})]))
    with records.stage_context('job', 'safety_audit', tmp_path):
        with pytest.raises(RuntimeError):
            client.call_raw_task('P_TEST', {})
    saved = records.read(tmp_path)
    assert saved['task_ids'] == ['PGG-async']
    assert saved['events'][-1]['queried_task_id'] == 'PGG-async'
    assert saved['events'][-1]['fields']['data.usage.total_tokens'] == 77
    assert saved['events'][-1]['fields']['data.status'] == 3


def test_transport_retry_same_request_separate_attempts(tmp_path, monkeypatch, configured):
    monkeypatch.setattr(client.HTTP, 'post', Mock(side_effect=[
        requests.ReadTimeout('secret URL'),
        response({'data': {'status': 2, 'task_no': 'PGG-retry',
                           'result': {'text': '{"ok":true}'}}})]))
    with records.stage_context('job', 'plot_analysis', tmp_path):
        client.call_text_task('P_TEST', {})
    events = records.read(tmp_path)['events']
    submits = [e for e in events if e['event'] == 'request']
    assert len(submits) == 2
    assert submits[0]['client_request_id'] == submits[1]['client_request_id']
    assert submits[0]['attempt_id'] != submits[1]['attempt_id']
    assert events[1]['acceptance'] == 'unknown'
    assert 'secret URL' not in (tmp_path / records.FILENAME).read_text()


def test_missing_id_price_and_legacy_are_explicit(tmp_path):
    assert records.read(tmp_path)['tracking_status'] == 'not_recorded'
    session = Mock(post=Mock(return_value=response({'data': {'status': 2}})))
    with records.stage_context('job', 'subtitles', tmp_path):
        records.post(session, 'https://gateway/ai/v1/toText', json={})
    event = records.read(tmp_path)['events'][-1]
    assert event['pgg_status'] == 'not_returned'
    assert not any('price' in k for k in event['fields'])


def test_concurrent_calls_keep_job_stage_and_valid_lines(tmp_path):
    session = Mock(post=Mock(return_value=response({'data': {'task_no': 'PGG-concurrent'}})))
    with records.stage_context('parallel-job', 'separate', tmp_path):
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(copy_context().run, records.post, session,
                       'https://gateway/api/v1/processAudio', json={}) for _ in range(12)]
            for future in futures:
                future.result()
    events = records.read(tmp_path)['events']
    assert len(events) == 24
    assert all(e['job_id'] == 'parallel-job' and e['stage'] == 'separate' for e in events)
    assert len({e['attempt_id'] for e in events}) == 12


def test_cannot_send_if_request_cannot_be_persisted(tmp_path, monkeypatch):
    session = Mock()
    monkeypatch.setattr(records, '_append', Mock(side_effect=OSError('disk full')))
    with records.stage_context('job', 'tts', tmp_path):
        with pytest.raises(OSError):
            records.post(session, 'https://gateway/ai/v1/toAudio', json={})
    session.post.assert_not_called()


def test_admin_records_endpoint_requires_admin(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from app import main
    from types import SimpleNamespace
    monkeypatch.setattr(main.jobstore, 'load', lambda _: {'id': 'job'})
    monkeypatch.setattr(main.jobstore, 'job_dir', lambda _: tmp_path)
    with pytest.raises(HTTPException) as caught:
        main.admin_zhuque_calls('job', SimpleNamespace(role='user'))
    assert caught.value.status_code == 403
    assert main.admin_zhuque_calls('job', SimpleNamespace(role='admin'))['tracking_status'] == 'not_recorded'


def test_job_response_returns_pgg_ids_after_access_check(tmp_path, monkeypatch):
    from app import main
    monkeypatch.setattr(main.jobstore, 'load', lambda _: {'id': 'job'})
    monkeypatch.setattr(main.jobstore, 'job_dir', lambda _: tmp_path)
    check = Mock()
    monkeypatch.setattr(main.auth, 'require_job_access', check)
    session = Mock(post=Mock(return_value=response({'data': {'task_no': 'PGG-api'}})))
    with records.stage_context('job', 'tts', tmp_path):
        records.post(session, 'https://gateway/ai/v1/toAudio', json={})
    job = main.get_job('job', 'user')
    check.assert_called_once_with('job', 'user')
    assert job['zhuque_tracking']['task_ids'] == ['PGG-api']


def test_async_success_retains_poll_billing(tmp_path, monkeypatch, configured):
    monkeypatch.setattr(client.HTTP, 'post', Mock(side_effect=[
        response({'data': {'status': 1, 'task_no': 'PGG-complete'}}),
        response({'data': {'status': 2, 'result': {'text': '{"ok":true}'},
                           'usage': {'total_tokens': 55}, 'estimate_price': '0.03'}})]))
    with records.stage_context('job', 'plot_analysis', tmp_path):
        assert client.call_text_task('P_TEST', {}) == {'ok': True}
    events = records.read(tmp_path)['events']
    assert events[-1]['fields']['data.estimate_price'] == '0.03'
    assert events[-1]['queried_task_id'] == 'PGG-complete'
