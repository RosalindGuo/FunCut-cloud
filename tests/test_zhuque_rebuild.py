"""Contracts observed while integrating the six Oct 30 tasks."""
import json
import asyncio
import inspect
import io
from unittest.mock import Mock

import pytest

from app import call_records
from app import main, orchestrator
from fastapi import HTTPException, UploadFile
from app.config import ZhuqueSettings, TTSSettings
from app.stages import narration_script, tts, zhuque_client as client


@pytest.fixture
def gateway(monkeypatch):
    zq = ZhuqueSettings(enabled=True, base_url='https://gateway.test',
        system='zhangshi', system_id='zhangshi', model_api_key='offline-model-key', tool_api_key='offline-tool-key', auth_id='-1',
        operator='离线测试操作员',
        tts_task_code='P_QWEN', multilingual_tts_task_code='P_MULTI')
    monkeypatch.setattr(client.settings, 'zhuque', zq)
    monkeypatch.setattr(client.settings, 'tts', TTSSettings(provider='zhuque',
        zhuque_model='qwen-audio-3.0-tts-plus',zhuque_multilingual_model='speech2.8-hd'))
    return zq


@pytest.mark.parametrize('schema',['legacy','qwen_audio_3'])
def test_audio_template_text_and_native_text_are_identical(schema,gateway,monkeypatch,tmp_path):
    post=Mock(return_value=Mock(status_code=200,json=lambda:{'status_code':1,
        'data':{'status':2,'task_no':'PGG-completed','result':{'audios':['https://media.test/output.wav']}}}))
    monkeypatch.setattr(client.HTTP,'post',post)
    accepted=Mock()
    with call_records.stage_context('smoke','tts',tmp_path):
        result=client.call_audio_task('P_TTS','Read only this text.',parameter_schema=schema,
            voice_id='longanlingxin' if schema=='qwen_audio_3' else 'Spanish_Narrator',
            vol='50' if schema=='qwen_audio_3' else '1.0',on_task_accepted=accepted)
    sent=post.call_args.kwargs['json']
    assert sent['text']==sent['user_prompt']==sent['variables']['user_prompt']=='Read only this text.'
    assert sent['system']=='zhangshi'
    assert post.call_args.kwargs['headers']['x-system-id']=='zhangshi'
    assert result['task_no']=='PGG-completed'
    accepted.assert_called_once_with('PGG-completed',result['client_request_id'])
    if schema=='qwen_audio_3':
        assert isinstance(sent['speed'],float)
        assert isinstance(sent['volume'],int)
    else:
        assert sent['vol']==1.0 and isinstance(sent['vol'],float)
    log=(tmp_path/call_records.FILENAME).read_text()
    assert 'offline-model-key' not in log and 'offline-tool-key' not in log and 'Read only this text.' not in log


@pytest.mark.parametrize('kind',['text','raw','audio'])
def test_gateway_rejection_retains_cause_and_does_not_poll(kind,gateway,monkeypatch):
    post=Mock(return_value=Mock(status_code=200,json=lambda:{'status_code':-1,
        'msg':'此code不属于您的业务系统','data':[]}))
    monkeypatch.setattr(client.HTTP,'post',post)
    poll=Mock()
    monkeypatch.setattr(client,'_poll_task',poll)
    monkeypatch.setattr(client,'_poll_raw_task',poll)
    with pytest.raises(RuntimeError,match='rejected before task acceptance: 此code不属于您的业务系统'):
        if kind=='text': client.call_text_task('P_TEST',{})
        elif kind=='raw': client.call_raw_task('P_TEST',{})
        else: client.call_audio_task('P_TEST','test')
    post.assert_called_once()
    poll.assert_not_called()


@pytest.mark.parametrize('language',list(tts.LANGUAGE_TYPES))
def test_language_selects_its_own_task_and_native_voice(language,gateway):
    code,model=tts.zhuque_tts_route(language)
    qwen=language in {'en-US','zh-CN'}
    assert (code,model)==(('P_QWEN','qwen-audio-3.0-tts-plus') if qwen else ('P_MULTI','speech2.8-hd'))
    female=tts._zhuque_voice('qwen_warm_female' if qwen else 'multilingual_female',language,qwen)
    male=tts._zhuque_voice('qwen_bright_male' if qwen else 'multilingual_male',language,qwen)
    assert female!=male
    if not qwen:
        assert (female,male)==tts.MULTILINGUAL_VOICES[language]


def test_missing_multilingual_task_cannot_fall_through_to_bilingual(gateway):
    gateway.multilingual_tts_task_code=''
    with pytest.raises(RuntimeError,match='不能使用中英配音任务'):
        tts.zhuque_tts_route('es-ES')


def test_unknown_voice_is_not_silently_replaced(gateway):
    with pytest.raises(RuntimeError,match='不支持此音色'):
        tts._zhuque_voice('made-up-voice','en-US',True)
    with pytest.raises(RuntimeError,match='不支持此音色'):
        tts._zhuque_voice('English_expressive_narrator','es-ES',False)


def test_russian_word_count_uses_cyrillic():
    assert narration_script._spoken_units('Она нашла письмо. Кто отправил его вчера?','ru-RU')==7


def test_short_clip_line_rule_can_fit_the_total_word_budget():
    rule=narration_script._budget_line_rule(15,32,39)
    assert '2 narration lines' in rule and '16-20' in rule and '32-39' in rule


def test_qwen_rate_is_specific_to_the_actual_provider(gateway,monkeypatch):
    assert narration_script._language_settings('en-US')['words_per_second']==2.6
    monkeypatch.setattr(client.settings.tts,'zhuque_model','speech2.8-hd')
    assert narration_script._language_settings('en-US')['words_per_second']==3.05


def test_prediction_allows_small_word_count_drift_but_rejects_material_shortage(gateway):
    def problems(words):
        plan={'summary':'A mystery','lines':[{'video':0,'source_start':0,'source_end':15,'text':'word '*words}]}
        return narration_script._validate(plan,[{'duration':30}],15,'en-US')
    assert not problems(34)
    assert any('too short' in p for p in problems(20))
    assert any('too long' in p for p in problems(55))


def test_japanese_kanji_are_valid_while_english_chinese_contamination_is_rejected():
    plan={'summary':'彼女は手紙を見つけた。','lines':[{'video':0,'source_start':0,'source_end':10,
        'text':'彼女は父親の手紙を発見したが、昨日の日付を見て驚いた。誰が送ったのか。'}]}
    problems=narration_script._validate(plan,[{'duration':20}],10,'ja-JP')
    assert not any('Chinese characters' in p for p in problems)
    assert any('Chinese characters' in p for p in narration_script._validate(plan,[{'duration':20}],10,'en-US'))


def test_checked_safety_cannot_be_silently_disabled(gateway,monkeypatch):
    create=Mock()
    monkeypatch.setattr(main.jobstore,'create_job',create)
    args={name:param.default.default for name,param in inspect.signature(main.create_job).parameters.items()
          if hasattr(param.default,'default')}
    args.update(mode='beat',enable_safety_audit=True,user=Mock(id=1),
        videos=[UploadFile(filename='fixture.mp4',file=io.BytesIO(b'video'))])
    with pytest.raises(HTTPException,match='敏感内容检测尚未配置'):
        asyncio.run(main.create_job(**args))
    create.assert_not_called()


def test_voice_endpoint_exposes_only_correct_language_choices(gateway):
    choices=main.list_voices()
    for language in tts.LANGUAGE_TYPES:
        ids={v['id'] for v in choices if v['language']==language}
        expected={'qwen_warm_female','qwen_bright_male'} if language in {'en-US','zh-CN'} else {'multilingual_female','multilingual_male'}
        assert ids==expected


@pytest.mark.parametrize('stage',['subtitles','plot_analysis','narration_script','tts','safety_audit'])
@pytest.mark.parametrize('message',['此code不属于您的业务系统','找不到对应的资源配置'])
def test_configuration_rejection_is_not_reported_as_service_instability(stage,message):
    friendly=orchestrator._friendly_error(stage,'字幕识别多次尝试仍失败: '+message)
    assert '配置' in friendly and '不稳定' not in friendly and '素材' not in friendly
