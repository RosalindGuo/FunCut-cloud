import json
from pathlib import Path
from unittest import mock

import pytest

from app.stages import safety_audit as audit, zhuque_client as zhuque


def test_single_row_keeps_sampling_coverage_and_ignores_old_sheets(tmp_path):
    stale = tmp_path / 'work/safety_frames'
    stale.mkdir(parents=True)
    (stale / 'video_0_sheet_001.jpg').write_bytes(b'old')
    job = {'media': [{'path': 'input.mp4', 'duration': 24.0}]}

    def render(args, **kwargs):
        assert 'tile=4x1:nb_frames=4' in args[args.index('-vf') + 1]
        for i in range(1, 4):
            Path(args[-1].replace('%03d', f'{i:03d}')).write_bytes(b'frame')

    with mock.patch.object(audit.ffmpeg_util, 'run', side_effect=render):
        sheets, manifest, interval = audit._make_contact_sheets(job, tmp_path)
    assert interval == 2.0
    assert len(sheets) == 3
    assert [t for item in manifest for t in item['timestamps']] == list(range(0, 24, 2))
    assert all(p.parent.name == 'safety_frames_v2' for p in sheets)


def run_with_mock_transport(tmp_path, reply):
    job = {'id': 'test', 'media': [{'duration': 100}], 'options': {},
           'artifacts': {}, 'stages': {'safety_audit': {}}}
    (tmp_path / 'work').mkdir(exist_ok=True)
    paths = [tmp_path / f'{i}.jpg' for i in range(9)]
    manifest = [{'image': i, 'video': 0, 'timestamps': [i * 8]} for i in range(9)]
    with mock.patch.object(audit, '_make_contact_sheets', return_value=(paths, manifest, 2)), \
         mock.patch.object(audit.zhuque_client, 'configured', return_value=True), \
         mock.patch.object(audit.zhuque_client, 'call_text_task', side_effect=reply), \
         mock.patch.object(audit.jobstore, 'add_usage'):
        if hasattr(audit, 'temp_media'):
            with mock.patch.object(audit.temp_media, 'published_urls') as urls:
                urls.return_value.__enter__.return_value = [str(p) for p in paths]
                audit.run(job, tmp_path)
        else:
            bucket = mock.Mock()
            bucket.sign_url.side_effect = lambda method, key, ttl: key
            with mock.patch.object(audit, '_bucket', return_value=bucket):
                audit.run(job, tmp_path)
    return job


def test_batch_indexes_restart_and_all_risks_are_retained(tmp_path):
    batches = []
    def reply(code, variables, **kwargs):
        manifest = json.loads(variables['timeline_manifest'])
        batches.append(manifest)
        assert [x['image'] for x in manifest] == list(range(len(kwargs['images'])))
        return {'summary': 'review', 'items': [{'video': 0, 'start': 65, 'end': 67,
                 'severity': 'block', 'category': 'violence_gore', 'confidence': .9}]}
    job = run_with_mock_transport(tmp_path, reply)
    assert [len(b) for b in batches] == [8, 1]
    result = json.loads((tmp_path / job['artifacts']['safety_audit']).read_text())
    assert result['block_count'] == 2


@pytest.mark.parametrize('reply', [{}, {'items': None}])
def test_incomplete_result_cannot_be_saved_as_pass(tmp_path, reply):
    with pytest.raises(RuntimeError, match='无效结果'):
        run_with_mock_transport(tmp_path, lambda *a, **k: reply)
    assert not (tmp_path / 'work/safety_audit.json').exists()


def test_provider_refusal_keeps_reason_and_task_trace():
    payload = {'msg': 'Success.', 'data': {'status': 3, 'task_no': 'trace-1',
        'result': {'reason': json.dumps({'choices': [{'finish_reason': 'PROHIBITED_CONTENT'}]})}}}
    message = str(zhuque._raw_task_failure(payload))
    assert 'PROHIBITED_CONTENT' in message
    assert 'trace-1' in message


def test_refusal_stops_audit_without_saving_pass(tmp_path):
    def reject(*args, **kwargs):
        raise RuntimeError('provider_finish_reason=PROHIBITED_CONTENT')
    with pytest.raises(RuntimeError, match='PROHIBITED_CONTENT'):
        run_with_mock_transport(tmp_path, reject)
    assert not (tmp_path / 'work/safety_audit.json').exists()
