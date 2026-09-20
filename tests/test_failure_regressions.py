import unittest
from unittest.mock import patch
from app.stages import safety_audit, narration_script
from app.orchestrator import _friendly_error

class FailureRegressionTests(unittest.TestCase):
    def test_reported_concat_edges_are_not_overlap(self):
        for end in (101.35,102.35):
            computed=97.48+(end-97.48)
            self.assertFalse(safety_audit.intervals_overlap(97.48,computed,end,104.85))
            self.assertTrue(safety_audit.intervals_overlap(97.48,end+.001,end,104.85))

    def test_revision_reaches_zhuque_prompt(self):
        with patch.object(narration_script.zhuque_client,'call_text_task',return_value={}) as call:
            narration_script._call_zhuque({'subtitle_timeline':'timeline','revision_instructions':'Expand previous draft by 20 words'})
        self.assertIn('Expand previous draft by 20 words',call.call_args.kwargs['prompt'])

    def test_short_narration_has_specific_error(self):
        message=_friendly_error('narration_script','narration is too short: estimated 53.8s')
        self.assertIn('文案长度',message)
        self.assertNotIn('减少素材',message)
