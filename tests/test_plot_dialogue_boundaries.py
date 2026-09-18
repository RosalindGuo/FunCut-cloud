import shutil
import sys
import types
import unittest
import uuid
from pathlib import Path
from unittest import mock

# These focused tests do not execute visual checks or OSS calls. Keep them
# runnable on lightweight development machines without the media dependencies.
try:
    import numpy  # noqa: F401
except ModuleNotFoundError:
    numpy_stub = types.ModuleType("numpy")
    numpy_stub.ndarray = object
    numpy_stub.uint8 = int
    numpy_stub.float32 = float
    sys.modules["numpy"] = numpy_stub

try:
    import oss2  # noqa: F401
except ModuleNotFoundError:
    oss_stub = types.ModuleType("oss2")
    oss_stub.Bucket = object
    sys.modules["oss2"] = oss_stub

from app.stages import plot_analysis, script


class PlotDialogueBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parent / ".tmp" / uuid.uuid4().hex
        (self.root / "work").mkdir(parents=True)
        (self.root / "work" / "subtitle_0.srt").write_text(
            """1
00:00:07,000 --> 00:00:08,480
They threw me out of my house.

2
00:00:08,800 --> 00:00:16,680
Then she saved a girl who introduced her father.

3
00:00:16,960 --> 00:00:18,840
They got married.

4
00:00:29,030 --> 00:00:36,710
He ordered posters across Los Angeles.

5
00:00:37,070 --> 00:00:38,190
We're out of groceries.

6
00:00:40,000 --> 00:00:41,200
You seem like a practical person.

7
00:00:42,000 --> 00:00:43,000
How about we get married?
""",
            encoding="utf-8",
        )
        self.job = {
            "media": [{"path": "uploads/video0.mp4", "duration": 200.0}],
            "artifacts": {"subtitles": {"0": "work/subtitle_0.srt"}},
        }

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_dialogue_alignment_merges_nearby_complete_lines(self):
        segments = [
            {"src": "uploads/video0.mp4", "start": 7.0, "duration": 1.5, "reason": "hook"},
            {"src": "uploads/video0.mp4", "start": 8.8, "duration": 7.9, "reason": "meeting"},
            {"src": "uploads/video0.mp4", "start": 17.0, "duration": 1.8, "reason": "marriage"},
        ]
        note = script._protect_dialogue_segments(self.job, self.root, segments)
        self.assertEqual(len(segments), 1)
        self.assertAlmostEqual(segments[0]["start"], 7.0)
        self.assertAlmostEqual(segments[0]["duration"], 11.84)
        self.assertIn("连续对白已合并", note)

    def test_ending_tail_never_pulls_the_next_subtitle(self):
        segments = [{"src": "uploads/video0.mp4", "start": 29.0, "duration": 7.7}]
        script._protect_dialogue_segments(self.job, self.root, segments)
        script._extend_last_segment_tail(self.job, self.root, segments)
        self.assertAlmostEqual(segments[0]["start"], 29.03)
        self.assertAlmostEqual(segments[0]["duration"], 7.68)
        self.assertLess(segments[0]["start"] + segments[0]["duration"], 37.07)

    def test_short_dialogue_includes_preceding_context(self):
        segments = [
            {"src": "uploads/video0.mp4", "start": 42.0, "duration": 1.0, "reason": "proposal"},
        ]
        script._protect_dialogue_segments(self.job, self.root, segments)
        self.assertEqual(segments[0]["start"], 40.0)
        self.assertEqual(segments[0]["duration"], 3.0)

    def test_overlapping_dialogue_expansions_are_merged(self):
        segments = [
            {"src": "uploads/video0.mp4", "start": 7.0, "duration": 9.68, "reason": "conflict"},
            {"src": "uploads/video0.mp4", "start": 16.0, "duration": 2.84, "reason": "response"},
        ]
        script._protect_dialogue_segments(self.job, self.root, segments)
        self.assertEqual(len(segments), 1)
        self.assertAlmostEqual(segments[0]["start"], 7.0)
        self.assertAlmostEqual(segments[0]["duration"], 11.84)

    def test_dependent_reply_includes_question_even_after_long_pause(self):
        (self.root / "work" / "subtitle_0.srt").write_text(
            """1
00:00:10,000 --> 00:00:11,000
Do you have a daughter?

2
00:00:15,500 --> 00:00:17,500
Yeah, but she got lost when she was four.
""",
            encoding="utf-8",
        )
        segments = [
            {"src": "uploads/video0.mp4", "start": 15.5, "duration": 2.0, "reason": "ending cliffhanger"},
        ]
        note = script._protect_dialogue_segments(self.job, self.root, segments)
        self.assertEqual(segments[0]["start"], 10.0)
        self.assertEqual(segments[0]["duration"], 7.5)
        self.assertIn("前置对白", note)

    def test_plot_duration_validation_requires_ninety_percent(self):
        media = [{"duration": 100.0}]
        plot = {
            "hook": {"video": 0, "start": 0.0, "end": 3.0},
            "segments": [
                {"video": 0, "start": 10.0, "end": 50.0, "reason": "ending cliffhanger"},
            ],
        }
        problems = plot_analysis._validate(plot, media, 60.0)
        self.assertTrue(any("too short" in problem for problem in problems))

    def test_duration_fit_reserves_budget_for_hook(self):
        media = [{"duration": 100.0}]
        plot = {
            "hook": {"video": 0, "start": 0.0, "end": 3.0},
            "segments": [
                {"video": 0, "start": 10.0, "end": 50.0, "reason": "setup"},
                {"video": 0, "start": 55.0, "end": 84.0, "reason": "ending cliffhanger"},
            ],
        }
        fitted, _note = plot_analysis._fit_duration(plot, media, 60.0)
        total = plot_analysis._clip_duration(fitted["hook"]) + sum(
            plot_analysis._clip_duration(segment) for segment in fitted["segments"]
        )
        self.assertAlmostEqual(total, 66.0)
        self.assertEqual(fitted["segments"][-1]["end"], 84.0)
        self.assertFalse(any("too long" in p for p in plot_analysis._validate(fitted, media, 60.0)))

    def test_short_global_plot_is_supplemented_from_group_candidates(self):
        media = [{"duration": 140.0}]
        plot = {
            "hook": {"video": 0, "start": 0.0, "end": 3.0, "reason": "opening hook"},
            "segments": [
                {"video": 0, "start": 10.0, "end": 30.0, "reason": "setup"},
                {"video": 0, "start": 40.0, "end": 60.0, "reason": "conflict"},
                {"video": 0, "start": 100.0, "end": 120.0, "reason": "ending cliffhanger"},
            ],
        }
        candidates = [{
            "hook": {"video": 0, "start": 0.0, "end": 3.0, "reason": "duplicate hook"},
            "segments": [
                {"video": 0, "start": 20.0, "end": 28.0, "reason": "overlapping scene"},
                {"video": 0, "start": 65.0, "end": 85.0, "reason": "reversal"},
            ],
        }]
        fixed, note, problems = plot_analysis._supplement_short_plot(plot, candidates, media, 90.0)
        self.assertEqual(problems, [])
        self.assertIn("补入 1 个完整场景", note)
        self.assertEqual(fixed["segments"][-1]["reason"], "ending cliffhanger")
        self.assertIn(65.0, [segment["start"] for segment in fixed["segments"]])
        self.assertNotIn(20.0, [segment["start"] for segment in fixed["segments"]])
        self.assertFalse(plot_analysis._validate(fixed, media, 90.0))
        self.assertFalse(plot_analysis._narrative_quality_problems(fixed))

    def test_short_global_plot_still_fails_when_candidates_are_insufficient(self):
        media = [{"duration": 140.0}]
        plot = {
            "hook": {"video": 0, "start": 0.0, "end": 3.0, "reason": "opening hook"},
            "segments": [
                {"video": 0, "start": 10.0, "end": 30.0, "reason": "setup"},
                {"video": 0, "start": 100.0, "end": 120.0, "reason": "ending cliffhanger"},
            ],
        }
        candidates = [{
            "segments": [{"video": 0, "start": 12.0, "end": 20.0, "reason": "overlap only"}],
        }]
        _fixed, note, problems = plot_analysis._supplement_short_plot(plot, candidates, media, 90.0)
        self.assertEqual(note, "")
        self.assertTrue(any("too short" in problem for problem in problems))

    def test_safety_filter_runs_before_dialogue_alignment_without_partial_line(self):
        (self.root / "work" / "subtitle_0.srt").write_text(
            """1
00:01:17,680 --> 00:01:22,000
Why should some half-blood wield divine power?

2
00:01:23,160 --> 00:01:27,440
By the laws of the divine realm, she must die.
""",
            encoding="utf-8",
        )
        self.job["options"] = {
            "enable_safety_audit": True,
            "safety_action": "auto_remove",
        }
        segments = [{
            "src": "uploads/video0.mp4",
            "start": 77.68,
            "duration": 9.76,
            "reason": "conflict",
        }]
        with mock.patch.object(script.safety_audit, "safe_fragments", return_value=[(80.75, 87.44)]):
            filtered, _note = script._apply_safety_filter(self.job, self.root, segments)
        script._protect_dialogue_segments(self.job, self.root, filtered)
        self.assertEqual(len(filtered), 1)
        self.assertAlmostEqual(filtered[0]["start"], 83.16)
        self.assertAlmostEqual(filtered[0]["duration"], 4.28)

    def test_reverse_order_non_overlapping_ranges_are_not_rejected(self):
        media = [{"duration": 120.0}]
        plot = {
            "hook": {"video": 0, "start": 0.0, "end": 3.0},
            "segments": [
                {"video": 0, "start": 77.7, "end": 99.0, "reason": "flash-forward conflict"},
                {"video": 0, "start": 36.0, "end": 52.4, "reason": "ending cliffhanger"},
                {"video": 0, "start": 100.0, "end": 119.3, "reason": "ending cliffhanger"},
            ],
        }
        problems = plot_analysis._validate(plot, media, 60.0)
        self.assertFalse(any("overlap" in problem for problem in problems))

    def test_merge_does_not_swallow_a_preselected_hook(self):
        segments = [
            {"src": "uploads/video0.mp4", "start": 7.0, "duration": 1.48, "reason": "钩子: betrayal"},
            {"src": "uploads/video0.mp4", "start": 2.9, "duration": 3.9, "reason": "setup"},
            {"src": "uploads/video0.mp4", "start": 8.8, "duration": 7.88, "reason": "meeting"},
            {"src": "uploads/video0.mp4", "start": 16.96, "duration": 1.88, "reason": "marriage"},
        ]
        script._protect_dialogue_segments(self.job, self.root, segments)
        self.assertEqual(len(segments), 3)
        self.assertEqual(segments[1]["start"], 2.9)
        self.assertLessEqual(segments[1]["start"] + segments[1]["duration"], 6.84)

    def test_duration_fit_drops_whole_weak_scene(self):
        self.job["options"] = {"target_duration": 10}
        segments = [
            {"duration": 2, "reason": "钩子: conflict"},
            {"duration": 4, "reason": "routine setup"},
            {"duration": 4, "reason": "major twist"},
            {"duration": 4, "reason": "ending cliffhanger"},
        ]
        note = script._fit_protected_plot_duration(self.job, segments)
        self.assertEqual(len(segments), 3)
        self.assertNotIn("routine setup", [seg["reason"] for seg in segments])
        self.assertIn("整段移除", note)

    def test_final_plot_duration_gate_rejects_incomplete_edit(self):
        self.job["options"] = {"target_duration": 60}
        segments = [{"duration": 46.7, "reason": "ending cliffhanger"}]
        with self.assertRaisesRegex(RuntimeError, "有效时长不足"):
            script._assert_plot_duration(self.job, segments)

    def test_final_plot_duration_gate_accepts_expected_variance(self):
        self.job["options"] = {"target_duration": 60}
        segments = [{"duration": 57.0, "reason": "ending cliffhanger"}]
        script._assert_plot_duration(self.job, segments)

    def test_short_aligned_script_expands_only_to_complete_adjacent_cues(self):
        self.job["options"] = {"target_duration": 15}
        segments = [
            {"src": "uploads/video0.mp4", "start": 8.8, "duration": 7.88, "reason": "setup"},
            {"src": "uploads/video0.mp4", "start": 40.0, "duration": 3.0, "reason": "ending cliffhanger"},
        ]
        note = script._supplement_complete_dialogue_duration(self.job, self.root, segments)
        self.assertIn("完整对白", note)
        self.assertGreaterEqual(sum(seg["duration"] for seg in segments), 13.5)
        self.assertAlmostEqual(segments[-1]["start"] + segments[-1]["duration"], 43.0)

    def test_single_pass_short_plot_uses_complete_timeline_fallback(self):
        media = [{"duration": 140.0}]
        timeline = "\n".join([
            "[video 0 0.0-3.0] opening hook",
            "[video 0 10.0-20.0] setup dialogue",
            "[video 0 22.0-32.0] development dialogue",
            "[video 0 35.0-45.0] conflict dialogue",
            "[video 0 50.0-60.0] revelation dialogue",
            "[video 0 100.0-120.0] ending threat",
        ])
        plot = {
            "hook": {"video": 0, "start": 0.0, "end": 3.0, "reason": "opening hook"},
            "segments": [
                {"video": 0, "start": 10.0, "end": 20.0, "reason": "setup"},
                {"video": 0, "start": 100.0, "end": 120.0, "reason": "ending cliffhanger"},
            ],
        }
        fixed, note, problems = plot_analysis._supplement_short_plot(
            plot,
            [plot_analysis._timeline_candidate_plot(timeline)],
            media,
            60.0,
        )
        self.assertEqual(problems, [])
        self.assertIn("完整场景", note)
        self.assertEqual(fixed["segments"][-1]["start"], 100.0)

    def test_earlier_recap_conflict_does_not_become_closing_hook(self):
        plot = {
            "segments": [
                {"video": 0, "start": 1, "end": 5, "reason": "setup"},
                {"video": 0, "start": 10, "end": 15, "reason": "climactic conflict and cliffhanger"},
                {"video": 1, "start": 2, "end": 6, "reason": "routine action"},
            ]
        }
        fixed, note = plot_analysis._promote_ending_hook(plot)
        self.assertEqual(fixed["segments"][-1]["video"], 1)
        self.assertEqual(note, "")

    def test_latest_story_conflict_becomes_closing_hook(self):
        plot = {
            "segments": [
                {"video": 0, "start": 1, "end": 5, "reason": "setup"},
                {"video": 1, "start": 2, "end": 6, "reason": "ending conflict and cliffhanger"},
                {"video": 1, "start": 8, "end": 12, "reason": "routine action"},
            ]
        }
        fixed, note = plot_analysis._promote_ending_hook(plot)
        self.assertEqual(fixed["segments"][-1]["start"], 2)
        self.assertIn("结尾钩子", note)

    def test_routine_ending_fails_narrative_quality_gate(self):
        plot = {
            "segments": [
                {"video": 0, "start": 1, "end": 5, "reason": "setup"},
                {"video": 1, "start": 2, "end": 6, "reason": "power display"},
            ]
        }
        problems = plot_analysis._narrative_quality_problems(plot)
        self.assertTrue(any("routine dialogue" in problem for problem in problems))

    def test_large_story_input_uses_grouped_analysis_without_single_pass_timeout(self):
        parts = [
            (index, f"[video {index} 0.0-3.0] " + ("dialogue " * 180))
            for index in range(6)
        ]
        job = {"stages": {"plot_analysis": {}}}
        expected = ({"hook": {}, "segments": []}, "grouped")
        with (
            mock.patch.object(plot_analysis.jobstore, "save"),
            mock.patch.object(plot_analysis, "_zhuque_single_pass") as single_pass,
            mock.patch.object(plot_analysis, "_zhuque_two_pass", return_value=expected) as grouped,
        ):
            result = plot_analysis._zhuque_hybrid_analysis(parts, job, 60)
        self.assertEqual(result, expected)
        single_pass.assert_not_called()
        grouped.assert_called_once_with(parts, job, 60, "")

    def test_story_groups_preserve_upload_order_and_cover_every_video(self):
        parts = [(index, "x" * 2000) for index in range(6)]
        groups = plot_analysis._partition_story_groups(parts)
        flattened_indexes = [video_index for group in groups for video_index, _timeline in group]
        self.assertEqual(flattened_indexes, list(range(6)))
        self.assertGreaterEqual(len(groups), 2)
        self.assertLessEqual(len(groups), plot_analysis.MAX_STORY_GROUPS)

    def test_compact_candidate_timeline_keeps_original_selected_dialogue(self):
        parts = [
            (
                0,
                "\n".join([
                    "[video 0 0.0-2.0] opening",
                    "[video 0 2.0-5.0] conflict begins",
                    "[video 0 5.0-8.0] unrelated",
                ]),
            ),
            (
                1,
                "\n".join([
                    "[video 1 1.0-4.0] final reveal",
                    "[video 1 4.0-6.0] routine ending",
                ]),
            ),
        ]
        candidates = [{
            "hook": {"video": 0, "start": 2.0, "end": 5.0},
            "segments": [{"video": 1, "start": 1.0, "end": 4.0}],
        }]
        compact = plot_analysis._compact_candidate_timeline(parts, candidates)
        self.assertIn("conflict begins", compact)
        self.assertIn("final reveal", compact)
        self.assertNotIn("unrelated", compact)
        self.assertNotIn("routine ending", compact)

    def test_timeline_compression_merges_cues_without_dropping_dialogue(self):
        timeline = "\n".join([
            "[video 0 0.0-2.0] First complete sentence.",
            "[video 0 2.2-4.0] Second complete sentence.",
            "[video 0 4.2-6.0] Third complete sentence.",
        ])
        compressed = plot_analysis._compress_timeline(timeline)
        self.assertEqual(len(compressed.splitlines()), 1)
        self.assertIn("First complete sentence.", compressed)
        self.assertIn("Second complete sentence.", compressed)
        self.assertIn("Third complete sentence.", compressed)
        self.assertIn("0.0-6.0", compressed)


if __name__ == "__main__":
    unittest.main()
