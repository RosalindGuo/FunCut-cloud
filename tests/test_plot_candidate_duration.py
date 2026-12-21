import unittest
from unittest import mock

from app.stages import plot_analysis


class CandidateDurationTests(unittest.TestCase):
    def test_two_groups_for_sixty_seconds_are_not_capped_to_forty_eight(self):
        groups = [[(i, f'[video {i} 0.0-120.0] complete scene')] for i in range(2)]
        budgets = plot_analysis._candidate_group_budgets(groups, 60)
        self.assertEqual(budgets, [45.0, 45.0])
        self.assertGreater(sum(budgets), 60)

    def test_group_share_uses_available_seconds_not_subtitle_word_count(self):
        groups = [
            [(0, '[video 0 0.0-10.0] ' + 'words ' * 1000)],
            [(1, '[video 1 0.0-90.0] sparse dialogue')],
        ]
        short, long = plot_analysis._candidate_group_budgets(groups, 60)
        self.assertEqual(short, 10)
        self.assertEqual(long, 81)

    def test_overlapping_or_duplicate_subtitles_do_not_inflate_coverage(self):
        parts = [(0, '[video 0 0.0-10.0] first\n[video 0 5.0-15.0] overlap\n'
                     '[video 0 0.0-10.0] duplicate'),
                 (1, '[video 1 0.0-4.0] other source')]
        self.assertEqual(plot_analysis._timeline_duration(parts), 19)

    def test_compact_pool_is_extended_only_with_supplied_safe_complete_cues(self):
        lines = [f'[video 0 {i * 10:.1f}-{i * 10 + 10:.1f}] scene {i}' for i in range(10)]
        # This gap represents a removed unsafe subtitle, which must not reappear.
        safe = [line for i, line in enumerate(lines) if i != 3]
        compact = '\n'.join([safe[1], safe[-1]])
        expanded = plot_analysis._complete_candidate_context([(0, '\n'.join(safe))], compact, 40)
        self.assertGreaterEqual(plot_analysis._timeline_duration([(0, expanded)]), 60)
        self.assertNotIn(lines[3], expanded)
        self.assertTrue(set(compact.splitlines()) <= set(expanded.splitlines()))
        self.assertEqual(expanded.splitlines(), [line for line in safe if line in expanded.splitlines()])

    def test_insufficient_source_is_not_fabricated_or_repeated(self):
        lines = '[video 0 0.0-5.0] first\n[video 0 10.0-15.0] last'
        expanded = plot_analysis._complete_candidate_context([(0, lines)], lines.splitlines()[0], 60)
        self.assertEqual(expanded, lines)
        self.assertEqual(plot_analysis._timeline_duration([(0, expanded)]), 10)

    def test_trimming_a_large_candidate_list_preserves_its_closing_scene(self):
        scenes = [{'video': 0, 'start': i * 10, 'end': i * 10 + 10} for i in range(12)]
        fixed = plot_analysis._trim_candidate_plot({'segments': scenes}, 8)
        self.assertEqual(len(fixed['segments']), 8)
        self.assertEqual(fixed['segments'][-1], scenes[-1])
        self.assertEqual(len(scenes), 12)

    def test_two_pass_global_model_receives_sufficient_candidate_coverage(self):
        parts = [(i, '\n'.join(f'[video {i} {j * 10:.1f}-{j * 10 + 10:.1f}] scene {j}'
                                for j in range(12))) for i in range(2)]
        job = {'media': [{'duration': 120}, {'duration': 120}],
               'stages': {'plot_analysis': {}}}
        # Models may return much less than requested; context must restore a
        # sufficiently large pool BEFORE the final selection call.
        candidate = lambda v: {'hook': {'video': v, 'start': 0, 'end': 2},
                               'segments': [{'video': v, 'start': 10, 'end': 20,
                                             'reason': 'ENDING_HOOK: threat'}]}
        final = {'hook': {'video': 0, 'start': 0, 'end': 2}, 'segments': [
            {'video': 0, 'start': 10, 'end': 30, 'reason': 'setup'},
            {'video': 1, 'start': 10, 'end': 30, 'reason': 'conflict'},
            {'video': 1, 'start': 40, 'end': 60, 'reason': 'ENDING_HOOK: threat'},
        ]}
        with (mock.patch.object(plot_analysis.jobstore, 'save'),
              mock.patch.object(plot_analysis.jobstore, 'add_usage'),
              mock.patch.object(plot_analysis, '_call_zhuque',
                                side_effect=[candidate(0), candidate(1), final]) as call):
            result, _note = plot_analysis._zhuque_two_pass(parts, job, 60)
        self.assertEqual(call.call_count, 3)
        self.assertGreater(call.call_args_list[0].args[0], 24)
        self.assertGreaterEqual(plot_analysis._timeline_duration([(0, call.call_args.args[1])]), 90)
        self.assertEqual(result['segments'][-1]['reason'], 'ENDING_HOOK: threat')


if __name__ == '__main__':
    unittest.main()
