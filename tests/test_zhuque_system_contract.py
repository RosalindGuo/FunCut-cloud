from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
import os
import shutil
from unittest.mock import Mock, patch
from uuid import uuid4
import pytest
from app import call_records
from app import config as config_module
from app.config import ZhuqueSettings
from app.stages import zhuque_client as client

CODES = [
    ('raw', 'P_x3vSeM2Rm1W'), ('text', 'P_KkbyNIpfGb3'),
    ('text', 'P_PEB6Qx1Eanb'), ('text', 'P_BZrFWod8Qzv'),
    ('audio', 'P_KtQjNcm2anL'), ('audio', 'P_kdM8GN1vA64'),
    ('process', None),
]
OPERATOR = '离线测试操作员'
MODEL_KEY = 'offline-model-key'
TOOL_KEY = 'offline-tool-key'


@pytest.fixture
def recording_dir():
    # Normal mkdir avoids this Windows environment's pytest tmp-directory ACLs.
    base = Path(__file__).resolve().parents[2] / 'audit' / 'zhuque-operator-20261124' / 'test-data'
    directory = base / uuid4().hex
    directory.mkdir(parents=True)
    try:
        yield directory
    finally:
        target = directory.resolve()
        if target.parent != base.resolve():
            raise AssertionError('Refusing cleanup outside isolated operator test-data')
        shutil.rmtree(target)

@pytest.fixture
def config(monkeypatch):
    zq = ZhuqueSettings(enabled=True, base_url='https://gateway.test',
        system='zhangshi', system_id='zhangshi', model_api_key=MODEL_KEY, tool_api_key=TOOL_KEY,
        auth_id='-1', operator=f' \t{OPERATOR}\n', poll_interval=0, timeout=30)
    monkeypatch.setattr(client.settings, 'zhuque', zq)
    return zq

def call(kind, code):
    if kind == 'text': return client.call_text_task(code, {})
    if kind == 'raw': return client.call_raw_task(code, {})
    if kind == 'audio': return client.call_audio_task(code, 'Test')
    return client.process_audio('https://media.test/test.wav', 'request-test')

@pytest.mark.parametrize('kind,code', CODES)
def test_every_submit_has_consistent_identity_and_evidence(kind,code,config,monkeypatch,recording_dir):
    result = ['https://media.test/a.wav'] if kind=='process' else {'text':'{"ok":true}', 'audios':['https://media.test/a.wav']}
    post=Mock(return_value=Mock(status_code=200,json=lambda:{'data':{
        'status':2,'task_no':'PGG-test','system_character':'zhangshi','result':result}}))
    monkeypatch.setattr(client.HTTP,'post',post)
    with call_records.stage_context('job',kind,recording_dir): call(kind,code)
    args=post.call_args.kwargs
    assert args['json']['system']==config.system
    assert args['json']['operator']==OPERATOR
    assert args['headers']['x-system-id']=='zhangshi'
    assert args['headers']['x-api-key'] == (MODEL_KEY if code else TOOL_KEY)
    assert args['headers']['auth-id'] == config.auth_id
    assert 'x-stream-id' not in args['headers']
    assert type(args['json']['extra_json']['weixin_blongs_id']) is int
    assert args['json']['extra_json']['weixin_blongs_id']==3000
    assert args['json']['extra_json']['funcut_job_id']=='job'
    assert args['json']['extra_json']['funcut_stage']==kind
    if code:assert args['json']['code']==code
    trace=call_records.read(recording_dir)
    assert trace['events'][0]['gateway_host']=='gateway.test'
    assert trace['events'][0]['gateway_system_id']=='zhangshi'
    assert trace['events'][0]['gateway_identity_complete'] is True
    assert trace['events'][-1]['fields']['data.system_character']=='zhangshi'
    log = (recording_dir/call_records.FILENAME).read_text()
    assert MODEL_KEY not in log and TOOL_KEY not in log

@pytest.mark.parametrize('kind,code', CODES)
def test_every_submit_includes_business_attribution_without_recording_context(kind,code,config,monkeypatch):
    result = ['https://media.test/a.wav'] if kind=='process' else {'text':'{"ok":true}', 'audios':['https://media.test/a.wav']}
    post=Mock(return_value=Mock(status_code=200,json=lambda:{'data':{
        'status':2,'task_no':'PGG-test','result':result}}))
    monkeypatch.setattr(client.HTTP,'post',post)
    call(kind,code)
    assert post.call_args.kwargs['json']['operator']==OPERATOR
    extra=post.call_args.kwargs['json']['extra_json']
    assert extra=={'weixin_blongs_id':3000}
    assert type(extra['weixin_blongs_id']) is int


@pytest.mark.parametrize('existing', [None, {}, {
    'funcut_language':'en', 'funcut_voice_preset':'narrator',
    'weixin_blongs_id':9999,
}])
def test_business_attribution_preserves_extra_fields_without_mutating_caller(existing,config,monkeypatch):
    post=Mock()
    monkeypatch.setattr(client.HTTP,'post',post)
    payload={'system':config.system, 'extra_json':existing}
    expected=dict(existing or {})
    client._recorded_post('https://gateway.test/ai/v1/toAudio',json=payload)
    assert post.call_args.kwargs['json']['operator']==OPERATOR
    assert post.call_args.kwargs['json']['extra_json']=={**expected,'weixin_blongs_id':3000}
    assert payload['extra_json']==existing
    assert (existing or {})==expected


@pytest.mark.parametrize('recording', [False, True])
@pytest.mark.parametrize('endpoint', [
    '/ai/v1/toText', '/ai/v1/toAudio', '/api/v1/processAudio', '/ai/v1/queryTask',
])
@pytest.mark.parametrize('existing_operator', ['', None, '其他人', 'FunCut', '13800138000', '10001', 10001])
def test_payload_operator_cannot_override_config_or_mutate_caller(
        recording, endpoint, existing_operator, config, monkeypatch, recording_dir):
    post = Mock(return_value=Mock(status_code=200, json=lambda: {'data': {'status': 2}}))
    monkeypatch.setattr(client.HTTP, 'post', post)
    extra = {'funcut_language': 'en', 'weixin_blongs_id': 9999}
    payload = {'system': config.system, 'operator': existing_operator,
               'variables': {'user_prompt': 'immutable caller value'}}
    if endpoint.endswith('/queryTask'):
        payload['task_no'] = 'PGG-test'
    else:
        payload['extra_json'] = extra
    original = deepcopy(payload)
    with (call_records.stage_context('job', 'tts', recording_dir) if recording else nullcontext()):
        client._recorded_post('https://gateway.test' + endpoint, json=payload)
    sent = post.call_args.kwargs['json']
    assert sent['operator'] == OPERATOR
    if endpoint.endswith('/queryTask'):
        assert 'extra_json' not in sent
    else:
        assert sent['extra_json']['weixin_blongs_id'] == 3000
        assert type(sent['extra_json']['weixin_blongs_id']) is int
        assert sent['extra_json']['funcut_language'] == 'en'
        assert payload['extra_json'] is extra
        assert sent['extra_json'] is not extra
    assert payload == original
    assert sent is not payload


@pytest.mark.parametrize('recording', [False, True])
@pytest.mark.parametrize('invalid_operator', ['', ' \t ', None, 42, False, [], {}])
@pytest.mark.parametrize('kind,code', CODES)
def test_all_submit_paths_reject_invalid_operator_before_network(
        recording, invalid_operator, kind, code, config, monkeypatch, recording_dir):
    config.operator = invalid_operator
    post = Mock()
    monkeypatch.setattr(client.HTTP, 'post', post)
    with (call_records.stage_context('job', kind, recording_dir) if recording else nullcontext()):
        with pytest.raises(client.ZhuqueConfigError):
            call(kind, code)
    post.assert_not_called()


def test_operator_loader_reads_chinese_toml_name(recording_dir):
    (recording_dir / 'config.toml').write_text(
        '[zhuque]\noperator = "离线测试操作员"\n', encoding='utf-8')
    with patch.object(config_module, 'ROOT', recording_dir), patch.dict(os.environ):
        os.environ.pop('ZHUQUE_OPERATOR', None)
        loaded = config_module._load()
    assert loaded.zhuque.operator == OPERATOR


def test_operator_loader_environment_overrides_toml_name(recording_dir):
    (recording_dir / 'config.toml').write_text(
        '[zhuque]\noperator = "其他配置姓名"\n', encoding='utf-8')
    with patch.object(config_module, 'ROOT', recording_dir), \
         patch.dict(os.environ, {'ZHUQUE_OPERATOR': OPERATOR}):
        loaded = config_module._load()
    assert loaded.zhuque.operator == OPERATOR


def test_numeric_toml_operator_is_not_stringified_into_valid_submission(
        recording_dir, config, monkeypatch):
    (recording_dir / 'config.toml').write_text(
        '[zhuque]\noperator = 123\n', encoding='utf-8')
    with patch.object(config_module, 'ROOT', recording_dir), patch.dict(os.environ):
        os.environ.pop('ZHUQUE_OPERATOR', None)
        loaded = config_module._load()
    assert type(loaded.zhuque.operator) is int
    config.operator = loaded.zhuque.operator
    post = Mock()
    monkeypatch.setattr(client.HTTP, 'post', post)
    with pytest.raises(client.ZhuqueConfigError, match='operator'):
        call('audio', 'P_TEST')
    post.assert_not_called()


@pytest.mark.parametrize('existing', ['not-an-object', [], 0])
def test_invalid_extra_json_is_rejected_before_network(existing,config,monkeypatch):
    post=Mock()
    monkeypatch.setattr(client.HTTP,'post',post)
    with pytest.raises(ValueError,match='extra_json'):
        client._recorded_post('https://gateway.test/ai/v1/toText',json={'extra_json':existing})
    post.assert_not_called()


@pytest.mark.parametrize('field,value', [
    ('system', 'unknown-business'), ('system', 'phoenix'), ('system', ''),
    ('system_id', 'phoenix'), ('system_id', ''),
    ('model_api_key', ''), ('model_api_key', ' \t '), ('model_api_key', None),
    ('tool_api_key', ''), ('tool_api_key', ' \t '), ('tool_api_key', None),
    ('auth_id', ''), ('auth_id', ' \t '), ('auth_id', None),
])
@pytest.mark.parametrize('kind,code', CODES)
def test_all_submit_paths_block_invalid_identity(field, value, kind, code, config, monkeypatch):
    setattr(config, field, value)
    post = Mock()
    monkeypatch.setattr(client.HTTP, 'post', post)
    with pytest.raises(client.ZhuqueConfigError) as error:
        call(kind, code)
    assert MODEL_KEY not in str(error.value) and TOOL_KEY not in str(error.value)
    post.assert_not_called()


@pytest.mark.parametrize('field', ['model_api_key', 'tool_api_key', 'auth_id'])
@pytest.mark.parametrize('poll', ['_poll_task', '_poll_raw_task', '_poll_audio_task'])
def test_every_poll_rejects_missing_route_credentials(field, poll, config, monkeypatch):
    setattr(config, field, '')
    post = Mock()
    monkeypatch.setattr(client.HTTP, 'post', post)
    with pytest.raises(client.ZhuqueConfigError):
        getattr(client, poll)('PGG-test')
    post.assert_not_called()


@pytest.mark.parametrize('payload,expected_key', [
    ({'code': 'P_OFFLINE'}, MODEL_KEY),
    ({'code': ' \tP_OFFLINE\n'}, MODEL_KEY),
    ({'code': ''}, TOOL_KEY),
    ({'code': ' \t '}, TOOL_KEY),
    ({'code': None}, TOOL_KEY),
    ({'task_no': 'PGG-test'}, TOOL_KEY),
    ({'service': 'audio_process'}, TOOL_KEY),
])
def test_payload_selects_key_and_removes_caller_identity_headers(payload, expected_key, config, monkeypatch):
    post = Mock()
    monkeypatch.setattr(client.HTTP, 'post', post)
    client._recorded_post('https://gateway.test/ai/v1/queryTask', json=payload, headers={
        'X-API-Key': 'caller-key', 'X-System-ID': 'caller-system',
        'X-Stream-ID': 'removed-old-stream', 'Auth-ID': 'caller-auth-id', 'Connection': 'close',
    })
    headers = {key.lower(): value for key, value in post.call_args.kwargs['headers'].items()}
    assert headers['x-api-key'] == expected_key
    assert headers['x-system-id'] == 'zhangshi'
    assert headers['connection'] == 'close'
    assert headers['auth-id'] == config.auth_id
    assert 'x-stream-id' not in headers
    assert not {'caller-key', 'caller-system', 'caller-auth-id'}.intersection(headers.values())


@pytest.mark.parametrize('recording', [False, True])
@pytest.mark.parametrize('poll', ['_poll_task', '_poll_raw_task', '_poll_audio_task'])
def test_every_poll_includes_identity(poll, recording, config, monkeypatch, recording_dir):
    post = Mock(side_effect=[
        Mock(status_code=200, json=lambda: {'data': {'status': 1}}),
        Mock(status_code=200, json=lambda: {'data': {
            'status': 2, 'result': {'text': '{"ok":true}', 'audios': ['https://media.test/a.wav']}}}),
    ])
    monkeypatch.setattr(client.HTTP, 'post', post)
    monkeypatch.setattr(client.time, 'sleep', Mock())
    with (call_records.stage_context('job', 'subtitles', recording_dir) if recording else nullcontext()):
        getattr(client, poll)('PGG-test')
    assert post.call_count == 2
    for request in post.call_args_list:
        headers = request.kwargs['headers']
        assert headers['x-system-id'] == 'zhangshi'
        assert headers['x-api-key'] == TOOL_KEY
        assert headers['auth-id'] == config.auth_id
        assert 'x-stream-id' not in headers
        assert request.kwargs['json'] == {'task_no': 'PGG-test', 'operator': OPERATOR}


@pytest.mark.parametrize('recording', [False, True])
@pytest.mark.parametrize('kind,code', CODES)
def test_every_resource_keeps_operator_through_submission_and_polling(
        recording, kind, code, config, monkeypatch, recording_dir):
    result = ['https://media.test/a.wav'] if kind == 'process' else {
        'text': '{"ok":true}', 'audios': ['https://media.test/a.wav']}
    post = Mock(side_effect=[
        Mock(status_code=200, json=lambda: {'data': {'status': 1, 'task_no': 'PGG-test'}}),
        Mock(status_code=200, json=lambda: {'data': {'status': 2, 'result': result}}),
    ])
    monkeypatch.setattr(client.HTTP, 'post', post)
    with (call_records.stage_context('job', kind, recording_dir) if recording else nullcontext()):
        call(kind, code)
    assert post.call_count == 2
    submit = post.call_args_list[0].kwargs['json']
    assert submit['operator'] == OPERATOR
    assert submit['extra_json']['weixin_blongs_id'] == 3000
    assert post.call_args_list[1].kwargs['json'] == {'task_no': 'PGG-test', 'operator': OPERATOR}
    assert post.call_args_list[0].kwargs['headers']['x-api-key'] == (MODEL_KEY if code else TOOL_KEY)
    assert post.call_args_list[1].kwargs['headers']['x-api-key'] == TOOL_KEY


@pytest.mark.parametrize('recording', [False, True])
@pytest.mark.parametrize('invalid_operator', ['', ' \t ', None, 42, False, [], {}])
@pytest.mark.parametrize('poll', ['_poll_task', '_poll_raw_task', '_poll_audio_task'])
def test_all_poll_paths_reject_invalid_operator_before_network(
        recording, invalid_operator, poll, config, monkeypatch, recording_dir):
    config.operator = invalid_operator
    post = Mock()
    monkeypatch.setattr(client.HTTP, 'post', post)
    with (call_records.stage_context('job', 'subtitles', recording_dir) if recording else nullcontext()):
        with pytest.raises(client.ZhuqueConfigError, match='operator'):
            getattr(client, poll)('PGG-test')
    post.assert_not_called()

def test_payload_override_cannot_bypass_guard(config,monkeypatch):
    post=Mock();monkeypatch.setattr(client.HTTP,'post',post)
    with pytest.raises(client.ZhuqueConfigError):
        client._recorded_post('https://gateway.test/ai/v1/toText',json={'system':'other-business'})
    post.assert_not_called()

def test_legacy_diagnostic_header_flag_keeps_new_identity(config):
    headers = client._headers(False)
    assert headers['x-system-id'] == 'zhangshi'
    assert headers['x-api-key'] == TOOL_KEY
    assert headers['auth-id'] == config.auth_id
    assert 'x-stream-id' not in headers


def test_gateway_errors_redact_private_auth_id_and_keys(config):
    config.auth_id = 'offline-private-account-12345'
    error = client._raw_task_failure({
        'data': {'status': 3, 'msg': ' '.join([config.auth_id, MODEL_KEY, TOOL_KEY])}
    }, task_no='PGG-123')
    message = str(error)
    assert all(value not in message for value in (config.auth_id, MODEL_KEY, TOOL_KEY))
    assert 'status=3' in message and 'task_no=PGG-123' in message


def test_shared_auth_id_sentinel_does_not_obscure_error_status_or_trace(config):
    error = client._gateway_error('status_code=-1; task_no=PGG-123')
    assert str(error) == 'status_code=-1; task_no=PGG-123'
