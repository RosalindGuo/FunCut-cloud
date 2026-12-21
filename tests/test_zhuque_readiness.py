"""Offline readiness uses the same two-key contract as actual gateway calls."""
import asyncio
import importlib.util
import inspect
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException, UploadFile
import pytest
import requests

from app import main, orchestrator
from app.config import ZhuqueSettings
from app.stages import separate, zhuque_client


@pytest.fixture(autouse=True)
def no_http(monkeypatch):
    monkeypatch.setattr(requests.Session, 'request', Mock(side_effect=AssertionError('No outbound HTTP allowed')))


@pytest.fixture
def gateway(monkeypatch):
    zq = ZhuqueSettings(enabled=True, base_url='https://gateway.test', system='zhangshi',
                        system_id='zhangshi', operator='离线测试操作员',
                        model_api_key='unit-model-credential', tool_api_key='unit-tool-credential',
                        auth_id='-1', asr_task_code='API_TOOL_ASR',
                        highlight_task_code='API_MODEL_PLOT', narration_task_code='API_MODEL_NARRATION',
                        safety_task_code='API_MODEL_SAFETY', tts_task_code='API_MODEL_TTS',
                        audio_process_enabled=True)
    monkeypatch.setattr(main.settings, 'zhuque', zq)
    monkeypatch.setattr(main.settings.asr, 'provider', 'zhuque')
    monkeypatch.setattr(main.settings.tts, 'provider', 'zhuque')
    monkeypatch.setattr(main.settings.llm, 'api_key', '')
    monkeypatch.setattr(main.settings, 'dashscope_api_key', '')
    return zq


def test_model_and_tool_readiness_no_longer_need_legacy_stream(gateway):
    assert not hasattr(gateway, 'stream_id')
    assert main._asr_ready() is True
    assert orchestrator._asr_ready() is True
    assert main._tts_ready('en-US') is True
    assert separate._use_zhuque_audio_process() is True


@pytest.mark.parametrize('field,value', [('model_api_key', ''), ('tool_api_key', ''),
                                       ('model_api_key', None), ('tool_api_key', False),
                                       ('enabled', False), ('base_url', '')])
def test_incomplete_two_key_contract_is_unready_everywhere(gateway, field, value):
    setattr(gateway, field, value)
    assert main._asr_ready() is False
    assert orchestrator._asr_ready() is False
    assert main._tts_ready('en-US') is False
    assert separate._use_zhuque_audio_process() is False


def _submit_args(**overrides):
    values = {name: parameter.default.default for name, parameter in inspect.signature(main.create_job).parameters.items()
              if hasattr(parameter.default, 'default')}
    values.update(user=SimpleNamespace(id=999), mode='beat', source_audio='none', bgm_source='none',
                  videos=[UploadFile(filename='unit.mp4', file=io.BytesIO(b'fixture'))])
    values.update(overrides)
    return values


def test_safety_admission_requires_new_keys_before_job_creation(gateway, monkeypatch):
    gateway.tool_api_key = ''
    create = Mock(side_effect=AssertionError('No task may be created'))
    monkeypatch.setattr(main.jobstore, 'create_job', create)
    with pytest.raises(HTTPException, match='敏感内容检测尚未配置') as caught:
        asyncio.run(main.create_job(**_submit_args(enable_safety_audit=True)))
    assert caught.value.status_code == 400
    create.assert_not_called()


@pytest.mark.parametrize('mode,field', [('plot', 'highlight_task_code'), ('narration', 'narration_task_code')])
def test_llm_admission_uses_configured_task_code(gateway, monkeypatch, mode, field):
    setattr(gateway, field, '')
    create = Mock(side_effect=AssertionError('No task may be created'))
    monkeypatch.setattr(main.jobstore, 'create_job', create)
    with pytest.raises(HTTPException, match='配置 LLM API Key'):
        asyncio.run(main.create_job(**_submit_args(mode=mode, enable_safety_audit=False)))
    create.assert_not_called()


def _tool(name):
    path = Path(__file__).resolve().parents[1] / 'tools' / name
    spec = importlib.util.spec_from_file_location('unit_' + path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('missing,expected', [(False, 0), (True, 1)])
def test_runtime_checker_reports_two_key_contract_offline(gateway, monkeypatch, capsys, missing, expected):
    if missing:
        gateway.tool_api_key = ''
    tool = _tool('check_runtime_setup.py')
    monkeypatch.setattr(tool, 'executable_works', lambda _: True)
    monkeypatch.setattr(tool.importlib.util, 'find_spec', lambda _: object())
    monkeypatch.setattr(tool.bgm_library, 'list_tracks', lambda: {'tracks': [{'available': True}]})
    monkeypatch.setattr(tool.settings, 'aliyun_ims', SimpleNamespace(
        access_key_id='unit-oss-id', access_key_secret='unit-oss-secret', oss_bucket='unit', region='unit'))
    assert tool.main() == expected
    output = capsys.readouterr().out
    assert 'MODEL / TOOL x-api-key' in output and 'x-system-id=zhangshi' in output
    assert 'unit-model-credential' not in output and 'unit-tool-credential' not in output
    assert 'stream ID' not in output


def test_safety_checker_reports_new_auth_without_credentials(gateway, monkeypatch, capsys):
    tool = _tool('check_safety_setup.py')
    monkeypatch.setattr(tool, 'executable_works', lambda *_: True)
    monkeypatch.setattr(tool.importlib.util, 'find_spec', lambda _: object())
    monkeypatch.setattr(tool.settings, 'ffmpeg_path', '')
    monkeypatch.setattr(tool.settings, 'aliyun_ims', SimpleNamespace(
        access_key_id='unit-oss-id', access_key_secret='unit-oss-secret', oss_bucket='unit', region='unit'))
    monkeypatch.setattr(tool.sys, 'argv', ['check_safety_setup.py'])
    assert tool.main() == 0
    output = capsys.readouterr().out
    assert 'MODEL / TOOL x-api-key' in output
    assert 'unit-model-credential' not in output and 'unit-tool-credential' not in output
    assert 'stream ID' not in output
