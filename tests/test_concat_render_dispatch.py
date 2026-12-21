"""Keep concat acceleration scoped and retain final audio processing."""
from fractions import Fraction
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import ffmpeg_util
from app.stages import concat_copy, concat_render, render


@pytest.fixture
def setup_job(tmp_path, monkeypatch):
    (tmp_path / 'work').mkdir()
    (tmp_path / 'output').mkdir()
    plan = {'mode': 'concat', 'segments': [{'src': 'input/a.mp4', 'start': 0, 'duration': 2}],
            'target': {'w': 160, 'h': 90, 'fps': 30}, 'total_duration': 2, 'bgm': None}
    (tmp_path / 'work/script.json').write_text(json.dumps(plan), encoding='utf-8')
    job = {'id': 'dispatch-test', 'options': {'mode': 'concat', 'source_audio': 'original'},
           'inputs': {}, 'media': [{'path': 'input/a.mp4', 'has_audio': True}],
           'artifacts': {'script': 'work/script.json'}, 'stages': {'render': {}}}
    commands = Mock()
    monkeypatch.setattr(ffmpeg_util, 'run', commands)
    monkeypatch.setattr(ffmpeg_util, 'probe', lambda _: {'duration': 2, 'width': 160, 'height': 90})
    monkeypatch.setattr(render.jobstore, 'save', lambda _: None)
    direct = Mock(return_value=None)
    monkeypatch.setattr(concat_copy, 'plan', direct)
    single = Mock(return_value=tmp_path / 'work/single.mov')
    monkeypatch.setattr(concat_render, 'run_timeline', single)
    standard = Mock(return_value=tmp_path / 'work/standard.mov')
    monkeypatch.setattr(render, '_render_standard_timeline', standard)
    return job, direct, single, standard, commands


def saved_plan(root):
    return json.loads((root / 'work/script.json').read_text(encoding='utf-8'))


def test_single_encode_keeps_the_edit_and_final_source_audio_gain(setup_job, tmp_path):
    job, direct, single, standard, commands = setup_job
    job['options'].update(dedupe_enabled=True, source_volume=0.35)
    before = saved_plan(tmp_path)
    render.run(job, tmp_path)
    single.assert_called_once()
    standard.assert_not_called()
    after = saved_plan(tmp_path)
    assert after['segments'] == before['segments'] and after['total_duration'] == before['total_duration']
    assert after['render']['strategy'] == 'single_encode'
    final = commands.call_args.args[0]
    assert final[final.index('-c:v') + 1] == 'copy'
    assert 'volume=0.35' in final[final.index('-af') + 1]


def test_copy_preserves_source_fps_without_modifying_user_options(setup_job, tmp_path, monkeypatch):
    job, direct, single, standard, commands = setup_job
    direct.return_value = SimpleNamespace(source_fps=Fraction(25), with_audio=True)
    copy = Mock(return_value=tmp_path / 'work/copy.mov')
    monkeypatch.setattr(concat_copy, 'render_timeline', copy)
    before_options = dict(job['options'])
    render.run(job, tmp_path)
    assert direct.call_args.kwargs['allow_source_fps'] is True
    copy.assert_called_once()
    single.assert_not_called(); standard.assert_not_called()
    result = saved_plan(tmp_path)
    assert result['target']['fps'] == 30 and result['render']['actual_fps'] == 25
    assert result['render']['requested_fps'] == 30 and result['render']['source_fps_preserved']
    assert result['render']['video_encoding_passes'] == 0 and job['options'] == before_options


def test_render_only_retry_keeps_requested_fps_when_copy_becomes_unavailable(setup_job, tmp_path, monkeypatch):
    job, direct, single, standard, commands = setup_job
    direct.return_value = SimpleNamespace(source_fps=Fraction(25), with_audio=True)
    monkeypatch.setattr(concat_copy, 'render_timeline', lambda *_: tmp_path / 'work/copy.mov')
    commands.side_effect = ffmpeg_util.FFmpegError('final audio export failed')
    with pytest.raises(ffmpeg_util.FFmpegError):
        render.run(job, tmp_path)
    assert saved_plan(tmp_path)['target']['fps'] == 30
    direct.return_value = None
    commands.side_effect = None
    render.run(job, tmp_path)
    assert single.call_args.args[2]['target']['fps'] == 30
    assert saved_plan(tmp_path)['render']['requested_fps'] == 30


def test_copy_failure_falls_back_once_and_does_not_claim_native_fps(setup_job, tmp_path, monkeypatch):
    job, direct, single, standard, commands = setup_job
    direct.return_value = SimpleNamespace(source_fps=Fraction(25), with_audio=True)
    monkeypatch.setattr(concat_copy, 'render_timeline', Mock(side_effect=ffmpeg_util.FFmpegError('copy failed')))
    render.run(job, tmp_path)
    single.assert_called_once(); standard.assert_not_called()
    result = saved_plan(tmp_path)
    assert result['target']['fps'] == 30 and not result['render']['source_fps_preserved']


def test_platform_limit_can_fall_back_but_encoder_failure_is_not_hidden(setup_job, tmp_path):
    job, direct, single, standard, commands = setup_job
    single.side_effect = concat_render.ConcatRenderUnsupported('too many inputs')
    render.run(job, tmp_path)
    standard.assert_called_once()
    standard.reset_mock()
    single.side_effect = ffmpeg_util.FFmpegError('encoding failed')
    with pytest.raises(ffmpeg_util.FFmpegError):
        render.run(job, tmp_path)
    standard.assert_not_called()


@pytest.mark.parametrize('mode', ['plot', 'beat', 'narration'])
def test_other_modes_keep_the_original_timeline(setup_job, tmp_path, mode):
    job, direct, single, standard, commands = setup_job
    job['options']['mode'] = mode
    plan = saved_plan(tmp_path); plan['mode'] = mode
    (tmp_path / 'work/script.json').write_text(json.dumps(plan), encoding='utf-8')
    render.run(job, tmp_path)
    direct.assert_not_called(); single.assert_not_called(); standard.assert_called_once()
    assert 'render' not in saved_plan(tmp_path)


@pytest.mark.parametrize('option', ['text_overlay_enabled', 'overlay_enabled'])
def test_global_effects_keep_the_existing_timeline_semantics(setup_job, tmp_path, option):
    job, direct, single, standard, commands = setup_job
    job['options'][option] = True
    if option == 'overlay_enabled':job['inputs']['dedupe_overlay'] = 'input/overlay.mp4'
    render.run(job, tmp_path)
    single.assert_not_called(); standard.assert_called_once()
    assert saved_plan(tmp_path)['render']['strategy'] == 'standard'


def test_muted_copy_does_not_reintroduce_source_audio(setup_job, tmp_path, monkeypatch):
    job, direct, single, standard, commands = setup_job
    job['options']['source_audio'] = 'none'
    direct.return_value = SimpleNamespace(source_fps=Fraction(25), with_audio=False)
    monkeypatch.setattr(concat_copy, 'render_timeline', lambda *_: tmp_path / 'work/copy.mov')
    render.run(job, tmp_path)
    final = commands.call_args.args[0]
    assert '-af' not in final and final[final.index('-c') + 1] == 'copy'
