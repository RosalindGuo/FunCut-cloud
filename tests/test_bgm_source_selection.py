import asyncio
import inspect
import io
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import UploadFile
from app import main
from app import ffmpeg_util


class BgmSourceSelectionTests(unittest.TestCase):
    def test_explicit_source_wins_over_attached_upload(self):
        for source in ('none', 'library', 'upload'):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
                root = Path(folder)
                (root / 'input').mkdir()
                job = {'id': 'audio-test', 'inputs': {'videos': []}, 'artifacts': {}}
                for obj, name, value in (
                    (main.jobstore, 'create_job', job),
                    (main.jobstore, 'job_dir', root),
                    (main.jobstore, 'save', None),
                    (main.auth, 'bind_job', None),
                    (main.credits, 'pricing_preview', {'amount': 5, 'label': 'test', 'rule': 'test', 'pricing_version': '2026-10-10', 'input_duration_seconds': 60, 'breakdown': []}),
                    (ffmpeg_util, 'probe', {'duration': 60, 'width': 1920, 'height': 1080, 'has_audio': True}),
                    (main.credits, 'reserve_for_job', None),
                    (main.credits, 'account_payload', {}),
                    (main.orchestrator, 'submit', None),
                ):
                    stack.enter_context(patch.object(obj, name, return_value=value))
                library = stack.enter_context(patch.object(main.bgm_library, 'copy_track_to_job', return_value=('input/library.mp3', {})))
                args = {name: parameter.default.default for name, parameter in inspect.signature(main.create_job).parameters.items() if hasattr(parameter.default, 'default')}
                args.update(user=SimpleNamespace(id='test'), mode='beat', bgm_source=source,
                            quoted_credits=5, pricing_version='2026-10-10',
                            bgm_library_id='chosen-track', enable_safety_audit=False,
                            videos=[UploadFile(filename='video.mp4', file=io.BytesIO(b'video'))],
                            bgm=UploadFile(filename='music.mp3', file=io.BytesIO(b'audio')))
                asyncio.run(main.create_job(**args))
                if source == 'none':
                    self.assertNotIn('bgm', job['inputs'])
                else:
                    self.assertEqual(job['artifacts']['bgm_source']['type'], source)
                self.assertEqual(library.called, source == 'library')
