from unittest.mock import Mock
import pytest
from app import call_records
from app.config import ZhuqueSettings
from app.stages import zhuque_client as client

CODES = [
    ('raw', 'P_TO7UcoT73ck'), ('text', 'P_33NbbKGPGxQ'),
    ('text', 'P_Z1USJUrTO3t'), ('text', 'P_7tLkDmWcc16'),
    ('audio', 'P_fWIWKr0bEtJ'), ('text', 'P_vHKqr0gZzoN'),
    ('process', None),
]

@pytest.fixture
def config(monkeypatch):
    zq = ZhuqueSettings(enabled=True, base_url='https://gateway.test',
        system='phoenix', system_id='phoenix', stream_id='test-stream-secret',
        auth_id='-1', poll_interval=0, timeout=30)
    monkeypatch.setattr(client.settings, 'zhuque', zq)
    return zq

def call(kind, code):
    if kind == 'text': return client.call_text_task(code, {})
    if kind == 'raw': return client.call_raw_task(code, {})
    if kind == 'audio': return client.call_audio_task(code, 'Test')
    return client.process_audio('https://media.test/test.wav', 'request-test')

@pytest.mark.parametrize('kind,code', CODES)
def test_every_submit_has_consistent_identity_and_evidence(kind,code,config,monkeypatch,tmp_path):
    result = ['https://media.test/a.wav'] if kind=='process' else {'text':'{"ok":true}', 'audios':['https://media.test/a.wav']}
    post=Mock(return_value=Mock(status_code=200,json=lambda:{'data':{
        'status':2,'task_no':'PGG-test','system_character':'phoenix','result':result}}))
    monkeypatch.setattr(client.HTTP,'post',post)
    with call_records.stage_context('job',kind,tmp_path): call(kind,code)
    args=post.call_args.kwargs
    assert args['json']['system']=='phoenix'
    assert args['headers']['x-system-id']=='phoenix'
    assert args['headers']['x-stream-id']=='test-stream-secret'
    assert args['headers']['auth-id']=='-1'
    if code:assert args['json']['code']==code
    trace=call_records.read(tmp_path)
    assert trace['events'][0]['gateway_host']=='gateway.test'
    assert trace['events'][0]['gateway_system_id']=='phoenix'
    assert trace['events'][0]['gateway_identity_complete'] is True
    assert trace['events'][-1]['fields']['data.system_character']=='phoenix'
    assert 'test-stream-secret' not in (tmp_path/call_records.FILENAME).read_text()

@pytest.mark.parametrize('field,value',[('system','zhangshi'),('system_id','zhangshi'),('system',''),('auth_id',' '),('stream_id','')])
@pytest.mark.parametrize('kind,code',CODES)
def test_all_submit_paths_block_invalid_identity(field,value,kind,code,config,monkeypatch):
    setattr(config,field,value)
    post=Mock();monkeypatch.setattr(client.HTTP,'post',post)
    with pytest.raises(client.ZhuqueConfigError):call(kind,code)
    post.assert_not_called()

@pytest.mark.parametrize('poll',['_poll_task','_poll_raw_task','_poll_audio_task'])
def test_every_poll_includes_identity(poll,config,monkeypatch):
    post=Mock(return_value=Mock(status_code=200,json=lambda:{'data':{
        'status':2,'result':{'text':'{"ok":true}','audios':['https://media.test/a.wav']}}}))
    monkeypatch.setattr(client.HTTP,'post',post)
    getattr(client,poll)('PGG-test')
    h=post.call_args.kwargs['headers']
    assert (h['x-system-id'],h['x-stream-id'],h['auth-id'])==('phoenix','test-stream-secret','-1')
    assert post.call_args.kwargs['json']=={'task_no':'PGG-test'}

def test_payload_override_cannot_bypass_guard(config,monkeypatch):
    post=Mock();monkeypatch.setattr(client.HTTP,'post',post)
    with pytest.raises(client.ZhuqueConfigError):
        client._recorded_post('https://gateway.test/ai/v1/toText',json={'system':'zhangshi'})
    post.assert_not_called()

def test_legacy_diagnostic_header_flag_keeps_identity(config):
    assert client._headers(False)['x-system-id']=='phoenix'
