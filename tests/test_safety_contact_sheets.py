from contextlib import contextmanager
import json
from pathlib import Path
import shutil
from unittest import mock

import pytest

from app.stages import safety_audit as audit, zhuque_client as zhuque


def test_single_row_keeps_sampling_coverage_and_ignores_old_sheets(tmp_path):
    stale = tmp_path / 'work/safety_frames'
    stale.mkdir(parents=True)
    (stale / 'video_0_sheet_001.jpg').write_bytes(b'old')
    job = {'media': [{'path': 'input.mp4', 'duration': 24.0}]}

    def render(args, **kwargs):
        filters = args[args.index('-vf') + 1]
        assert 'tile=4x1:nb_frames=4' in filters
        assert 'fps=1/2.0:start_time=0:eof_action=pass' in filters
        for i in range(1, 4):
            Path(args[-1].replace('%03d', f'{i:03d}')).write_bytes(b'frame')

    with mock.patch.object(audit.ffmpeg_util, 'run', side_effect=render):
        sheets, manifest, interval = audit._make_contact_sheets(job, tmp_path)
    assert interval == 2.0
    assert len(sheets) == 3
    assert [t for item in manifest for t in item['timestamps']] == list(range(0, 24, 2))
    assert all(p.parent.name == 'safety_frames_v2' for p in sheets)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg unavailable")
@pytest.mark.parametrize("duration, expected_timestamps", [
    (0.5, [0.0]),
    (8.0, [0.0, 2.0, 4.0, 6.0]),
    (8.4, [0.0, 2.0, 4.0, 6.0, 8.0]),
])
def test_extraction_covers_short_exact_and_partial_intervals(tmp_path, duration, expected_timestamps):
    source = tmp_path / "input.mp4"
    with mock.patch.object(audit.ffmpeg_util, "ffmpeg_exe", return_value=shutil.which("ffmpeg")):
        audit.ffmpeg_util.run([
            "-f", "lavfi", "-i", f"color=c=black:s=64x36:r=25:d={duration}",
            "-c:v", "libx264", "-threads", "1", str(source),
        ])
        sheets, manifest, _ = audit._make_contact_sheets(
            {"media": [{"path": source.name, "duration": duration}]}, tmp_path
        )
    assert len(sheets) == (len(expected_timestamps) + 3) // 4
    assert [t for item in manifest for t in item["timestamps"]] == expected_timestamps
    assert all(sheet.stat().st_size > 0 for sheet in sheets)


def test_partial_extraction_on_retry_cannot_use_stale_sheets(tmp_path):
    previous = tmp_path / "work" / "safety_frames_v2"
    previous.mkdir(parents=True)
    stale = previous / "video_1_sheet_002.jpg"
    stale.write_bytes(b"old")
    job = {"media": [
        {"path": "first.mp4", "duration": 8.0},
        {"path": "second.mp4", "duration": 8.4},
    ]}

    def render(args, **kwargs):
        # A truncated second clip produced only one of its two expected sheets.
        Path(args[-1].replace("%03d", "001")).write_bytes(b"fresh")

    with mock.patch.object(audit.ffmpeg_util, "run", side_effect=render):
        with pytest.raises(RuntimeError, match=r"第 2 个素材需要 2 张联系表，实际生成 1 张"):
            audit._make_contact_sheets(job, tmp_path)
    assert not stale.exists()


def run_with_mock_transport(tmp_path, reply, publication_events=None):
    job = {'id': 'test', 'media': [{'duration': 100}], 'options': {},
           'artifacts': {}, 'stages': {'safety_audit': {}}}
    (tmp_path / 'work').mkdir(exist_ok=True)
    paths = [tmp_path / f'{i}.jpg' for i in range(9)]
    manifest = [{'image': i, 'video': 0, 'timestamps': [i * 8]} for i in range(9)]
    with mock.patch.object(audit, '_make_contact_sheets', return_value=(paths, manifest, 2)), \
         mock.patch.object(audit.zhuque_client, 'configured', return_value=True), \
         mock.patch.object(audit.zhuque_client, 'call_text_task', side_effect=reply), \
         mock.patch.object(audit.jobstore, 'add_usage'):
        @contextmanager
        def publish(batch, namespace, ttl):
            if publication_events is not None:
                publication_events.append(("publish", [p.name for p in batch], namespace, ttl))
            try:
                yield [str(p) for p in batch]
            finally:
                if publication_events is not None:
                    publication_events.append(("cleanup", [p.name for p in batch], namespace, ttl))

        with mock.patch.object(audit.temp_media, 'published_urls', side_effect=publish):
            audit.run(job, tmp_path)
    return job


def test_batch_indexes_restart_and_all_risks_are_retained(tmp_path):
    batches = []
    publication_events = []
    def reply(code, variables, **kwargs):
        manifest = json.loads(variables['timeline_manifest'])
        batches.append(manifest)
        assert [x['image'] for x in manifest] == list(range(len(kwargs['images'])))
        return {'summary': 'review', 'items': [{'video': 0, 'start': 65, 'end': 67,
                 'severity': 'block', 'category': 'violence_gore', 'confidence': .9}]}
    job = run_with_mock_transport(tmp_path, reply, publication_events)
    assert [len(b) for b in batches] == [8, 1]
    assert publication_events == [
        ("publish", [f"{i}.jpg" for i in range(8)], "safety/test", audit.settings.zhuque.timeout + 600),
        ("cleanup", [f"{i}.jpg" for i in range(8)], "safety/test", audit.settings.zhuque.timeout + 600),
        ("publish", ["8.jpg"], "safety/test", audit.settings.zhuque.timeout + 600),
        ("cleanup", ["8.jpg"], "safety/test", audit.settings.zhuque.timeout + 600),
    ]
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
    publication_events = []
    def reject(*args, **kwargs):
        raise RuntimeError('provider_finish_reason=PROHIBITED_CONTENT')
    with pytest.raises(RuntimeError, match='PROHIBITED_CONTENT'):
        run_with_mock_transport(tmp_path, reject, publication_events)
    assert [event[0] for event in publication_events] == ["publish", "cleanup"]
    assert not (tmp_path / 'work/safety_audit.json').exists()
