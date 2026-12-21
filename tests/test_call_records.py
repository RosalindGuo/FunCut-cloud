from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from unittest.mock import Mock

import pytest
import requests

from app import call_records as records
from app.config import ZhuqueSettings
from app.stages import zhuque_client as client


@pytest.fixture(autouse=True)
def no_outbound_http(monkeypatch):
    monkeypatch.setattr(requests.Session, 'request',
                        Mock(side_effect=AssertionError('No outbound HTTP allowed')))


def response(body):
    return Mock(status_code=200, json=Mock(return_value=body))


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(client.settings, 'zhuque', ZhuqueSettings(
        enabled=True, base_url='https://gateway.test', system='zhangshi',
        system_id='zhangshi', auth_id='test',
        model_api_key='unit-model-secret', tool_api_key='unit-tool-secret',
        operator='郭田芷柔',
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
            client.call_text_task('API_MODEL_UNIT', {})
        elif kind == 'raw':
            client.call_raw_task('API_TOOL_UNIT', {})
        elif kind == 'audio':
            client.call_audio_task('API_MODEL_UNIT', 'hello', voice_id='voice')
        else:
            client.process_audio('https://private/input.wav', 'our-request')
    saved = records.read(tmp_path)
    assert saved['task_ids'] == ['PGG-success']
    event = saved['events'][-1]
    assert event['fields']['data.estimate_price'] == '0.01230'
    assert event['fields']['data.usage.input_tokens'] == 123
    assert event['stage'] == kind
    assert event['gateway_system_id'] == 'zhangshi'
    assert event['gateway_auth_scheme'] == 'x-api-key'
    assert event['gateway_auth_id_present'] is True
    assert event['gateway_identity_complete'] is True
    assert event['gateway_legacy_auth_present'] is False
    raw = (tmp_path / records.FILENAME).read_text()
    assert 'private' not in raw and 'secret' not in raw


def test_async_poll_and_failure_recorded_before_exception(tmp_path, monkeypatch, configured):
    monkeypatch.setattr(client.HTTP, 'post', Mock(side_effect=[
        response({'data': {'status': 1, 'task_no': 'PGG-async'}}),
        response({'data': {'status': 3, 'result': {'reason': 'failed'},
                          'usage': {'total_tokens': 77}}})]))
    with records.stage_context('job', 'safety_audit', tmp_path):
        with pytest.raises(RuntimeError):
            client.call_raw_task('API_TOOL_UNIT', {})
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
        client.call_text_task('API_MODEL_UNIT', {})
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
        assert client.call_text_task('API_MODEL_UNIT', {}) == {'ok': True}
    events = records.read(tmp_path)['events']
    assert events[-1]['fields']['data.estimate_price'] == '0.03'
    assert events[-1]['queried_task_id'] == 'PGG-complete'
    assert [call.kwargs['headers']['x-api-key'] for call in client.HTTP.post.call_args_list] == [
        'unit-model-secret', 'unit-tool-secret']


@pytest.mark.parametrize('headers,complete,legacy', [
    ({'X-System-ID': 'zhangshi', 'X-API-Key': 'unit-only-secret', 'Auth-ID': '-1'}, True, False),
    ({'x-system-id': 'zhangshi', 'x-api-key': '  ', 'auth-id': '-1'}, False, False),
    ({'x-system-id': 'zhangshi', 'x-api-key': 123, 'auth-id': '-1'}, False, False),
    ({'x-system-id': 'zhangshi', 'auth-id': '-1'}, False, False),
    ({'x-system-id': 'zhangshi', 'x-api-key': 'unit-only-secret'}, False, False),
    ({'x-system-id': 'zhangshi', 'x-api-key': 'unit-only-secret', 'auth-id': ' '}, False, False),
    ({'x-system-id': 'zhangshi', 'x-api-key': 'unit-only-secret', 'auth-id': -1}, False, False),
    ({'x-system-id': 'phoenix', 'x-api-key': 'unit-only-secret', 'auth-id': '-1'}, False, False),
    ({'x-system-id': 'zhangshi', 'x-api-key': 'unit-only-secret', 'auth-id': 'private-auth-value'}, True, False),
    ({'x-system-id': 'zhangshi', 'x-api-key': 'unit-only-secret', 'auth-id': '-1', 'x-stream-id': 'legacy-only-secret'}, False, True),
    ({'x-system-id': 'phoenix', 'x-stream-id': 'legacy-only-secret', 'auth-id': 'other-secret'}, False, True),
])
def test_new_auth_completeness_is_redacted_and_legacy_auth_is_not_complete(tmp_path, headers, complete, legacy):
    session = Mock(post=Mock(return_value=response({'data': {'task_no': 'PGG-auth'}})))
    with records.stage_context('job', 'plot_analysis', tmp_path):
        records.post(session, 'https://gateway/ai/v1/toText', json={}, headers=headers)
    events = records.read(tmp_path)['events']
    assert all(event['gateway_identity_complete'] is complete for event in events)
    assert all(event['gateway_legacy_auth_present'] is legacy for event in events)
    raw = (tmp_path / records.FILENAME).read_text()
    assert 'unit-only-secret' not in raw and 'legacy-only-secret' not in raw and 'other-secret' not in raw
    assert 'private-auth-value' not in raw


def test_response_cannot_echo_credentials_through_allowed_billing_metadata(tmp_path):
    secret = 'unit-only-private-credential'
    body = {'data': {'task_no': 'PGG-redacted', 'estimate_price': '0.03',
                    'usage': {'total_tokens': 42}, 'cost': 'credential=' + secret,
                    'credentials': {'model': secret, 'amount': secret},
                    'headers': {'system_id': secret}, 'model_api_key': {'model': secret},
                    'nested': {'apiKey': {'model': secret}, 'X-API-Key': {'price': secret}},
                    secret: {'cost': '0.03'}}}
    session = Mock(post=Mock(return_value=response(body)))
    with records.stage_context('job', 'tts', tmp_path):
        records.post(session, 'https://gateway/ai/v1/toAudio', json={},
                     headers={'x-system-id': 'zhangshi', 'x-api-key': secret})
    saved = records.read(tmp_path)
    assert saved['task_ids'] == ['PGG-redacted']
    fields = saved['events'][-1]['fields']
    assert fields['data.estimate_price'] == '0.03'
    assert fields['data.usage.total_tokens'] == 42
    assert 'data.cost' not in fields
    assert secret not in (tmp_path / records.FILENAME).read_text()


def test_shared_auth_id_sentinel_keeps_negative_business_status_and_task_ids(tmp_path):
    body = {'status_code': -1, 'data': {'status': '-1', 'task_no': 'PGG-123',
            'cost': '-1', 'auth-id': '-1', 'authId': {'model': 'do not record'},
            'headers': {'auth-id': '-1'}}}
    session = Mock(post=Mock(return_value=response(body)))
    with records.stage_context('job', 'subtitles', tmp_path):
        records.post(session, 'https://gateway/ai/v1/queryTask', json={'task_no': 'PGG-123'},
                     headers={'x-system-id': 'zhangshi', 'x-api-key': 'unit-api-secret', 'auth-id': '-1'})
    saved = records.read(tmp_path)
    event = saved['events'][-1]
    assert event['gateway_identity_complete'] is True
    assert event['gateway_legacy_auth_present'] is False
    assert event['queried_task_id'] == 'PGG-123' and saved['task_ids'] == ['PGG-123']
    assert event['fields']['status_code'] == -1
    assert event['fields']['data.status'] == '-1'
    assert event['fields']['data.cost'] == '-1'
    assert not any('auth' in key.lower() or 'headers' in key for key in event['fields'])


def test_actual_auth_id_echo_is_private_in_metadata_paths_values_and_poll_trace(tmp_path):
    auth_id = 'unit-private-account-456'
    body = {'status_code': -1, 'data': {'status': '-1', 'task_no': 'PGG-' + auth_id,
            'model': 'echo=' + auth_id, auth_id: {'cost': '0.03'},
            'authId': {'model': auth_id}, 'operator_id': {'cost': auth_id}}}
    session = Mock(post=Mock(return_value=response(body)))
    with records.stage_context('job', 'subtitles', tmp_path):
        records.post(session, 'https://gateway/ai/v1/queryTask',
                     json={'task_no': 'PGG-' + auth_id},
                     headers={'x-system-id': 'zhangshi', 'x-api-key': 'unit-api-secret', 'auth-id': auth_id})
    saved = records.read(tmp_path)
    event = saved['events'][-1]
    assert event['gateway_identity_complete'] is True and event['gateway_auth_id_present'] is True
    assert event['queried_task_id'] is None and event['task_ids'] == []
    assert event['fields']['status_code'] == -1 and event['fields']['data.status'] == '-1'
    assert auth_id not in (tmp_path / records.FILENAME).read_text()


def test_numeric_auth_id_echo_is_redacted_without_dropping_negative_business_values(tmp_path):
    body = {'status_code': -1, 'data': {
        'request_id': 12345, 'status': '-1', 'cost': '-1', 'estimate_price': 0.03}}
    session = Mock(post=Mock(return_value=response(body)))
    with records.stage_context('job', 'subtitles', tmp_path):
        records.post(session, 'https://gateway/ai/v1/toText', json={},
                     headers={'x-system-id': 'zhangshi', 'x-api-key': 'unit-api-secret', 'auth-id': '12345'})
    fields = records.read(tmp_path)['events'][-1]['fields']
    assert 'data.request_id' not in fields
    assert fields['status_code'] == -1 and fields['data.status'] == '-1' and fields['data.cost'] == '-1'
    assert fields['data.estimate_price'] == 0.03


def test_shared_sentinel_exception_does_not_exempt_api_key_of_same_value(tmp_path):
    body = {'data': {'request_id': 'echo=-1', 'cost': '0.03'}}
    session = Mock(post=Mock(return_value=response(body)))
    with records.stage_context('job', 'subtitles', tmp_path):
        records.post(session, 'https://gateway/ai/v1/toText', json={},
                     headers={'x-system-id': 'zhangshi', 'x-api-key': '-1', 'auth-id': '-1'})
    fields = records.read(tmp_path)['events'][-1]['fields']
    assert 'data.request_id' not in fields
    assert fields['data.cost'] == '0.03'
