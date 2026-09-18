import copy
import json
import shutil
import unittest
import uuid
from pathlib import Path
from unittest import mock

from app.stages import plot_analysis, script


class PlotSafetyRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).parent / ".tmp" / uuid.uuid4().hex
        (self.root / "work").mkdir(parents=True)
        self.job = {
            "options": {"mode": "plot", "target_duration": 30,
                        "enable_safety_audit": True, "safety_action": "auto_remove"},
            "media": [{"path": "input/v0.mp4", "duration": 100}],
            "artifacts": {"subtitles": {"0": "work/subtitle.srt"},
                          "safety_audit": "work/safety.json"},
            "stages": {"plot_analysis": {}, "script": {}},
        }
        lines = []
        for i, (start, end, text) in enumerate([
            (0, 2, "A secret is revealed."), (10, 20, "The conflict begins."),
            (30, 40, "She challenges him."), (50, 59, "Who is behind this?"),
            (70, 80, "Blocked violent scene."),
        ], 1):
            def stamp(s):
                return f"00:{s // 60:02d}:{s % 60:02d},000"
            lines.append(f"{i}\n{stamp(start)} --> {stamp(end)}\n{text}\n")
        (self.root / "work/subtitle.srt").write_text("\n".join(lines), encoding="utf-8")
        self.write_blocks([(70, 80)])
        self.good = {"plot_summary": "A secret causes a conflict.",
                     "hook": {"video": 0, "start": 0, "end": 2, "reason": "hook"},
                     "segments": [
                         {"video": 0, "start": 10, "end": 20, "reason": "setup"},
                         {"video": 0, "start": 30, "end": 40, "reason": "conflict"},
                         {"video": 0, "start": 50, "end": 59, "reason": "ENDING_HOOK: mystery"},
                     ]}
        self.bad = copy.deepcopy(self.good)
        self.bad["segments"][1].update(start=70, end=80)

    def write_blocks(self, spans):
        (self.root / "work/safety.json").write_text(json.dumps({"items": [
            {"video": 0, "start": a, "end": b, "severity": "block"}
            for a, b in spans
        ]}), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_short_after_safety_reselects_once_and_preserves_original_inputs(self):
        with (mock.patch.object(plot_analysis.zhuque_client, "configured", return_value=True),
              mock.patch.object(plot_analysis.jobstore, "save"),
              mock.patch.object(plot_analysis, "_zhuque_hybrid_analysis",
                                side_effect=[(self.bad, "first"), (self.good, "second")]) as analyze):
            plot_analysis.run(self.job, self.root)
        self.assertEqual(analyze.call_count, 2)
        first_parts, _, _, first_constraints = analyze.call_args_list[0].args
        self.assertNotIn("Blocked violent scene", str(first_parts))
        self.assertIn("70.000s", first_constraints)
        self.assertIn("AFTER safety removal", analyze.call_args_list[1].args[3])
        segments, _ = script.prepare_plot_segments(self.job, self.root)
        self.assertGreaterEqual(sum(s["duration"] for s in segments), 27)
        self.assertTrue(all(s["start"] + s["duration"] <= 70 for s in segments))
        self.assertIn("自动重新选段", self.job["stages"]["plot_analysis"]["message"])

    def test_repeated_short_edit_stops_after_two_attempts_without_saving_bad_plot(self):
        with (mock.patch.object(plot_analysis.zhuque_client, "configured", return_value=True),
              mock.patch.object(plot_analysis.jobstore, "save"),
              mock.patch.object(plot_analysis, "_zhuque_hybrid_analysis",
                                return_value=(self.bad, "bad")) as analyze):
            with self.assertRaisesRegex(RuntimeError, "安全筛选后无法组成完整剧情"):
                plot_analysis.run(self.job, self.root)
        self.assertEqual(analyze.call_count, 2)
        self.assertFalse((self.root / "work/plot.json").exists())

    def test_review_only_does_not_remove_dialogue_or_add_exclusions(self):
        self.job["options"]["safety_action"] = "review"
        with (mock.patch.object(plot_analysis.zhuque_client, "configured", return_value=True),
              mock.patch.object(plot_analysis, "_zhuque_hybrid_analysis",
                                return_value=(self.good, "done")) as analyze):
            plot_analysis.run(self.job, self.root)
        self.assertIn("Blocked violent scene", str(analyze.call_args.args[0]))
        self.assertEqual(analyze.call_args.args[3], "")

    def test_all_dialogue_blocked_fails_before_model_call(self):
        self.write_blocks([(0, 100)])
        with mock.patch.object(plot_analysis, "_zhuque_hybrid_analysis") as analyze:
            with self.assertRaisesRegex(RuntimeError, "没有可用的完整对白"):
                plot_analysis.run(self.job, self.root)
        analyze.assert_not_called()

    def test_dialogue_expansion_cannot_restore_blocked_frames(self):
        self.write_blocks([(30, 31)])
        # Initially safe, but subtitle alignment would expand back to 30 seconds.
        self.good["segments"][1]["start"] = 31
        with self.assertRaisesRegex(RuntimeError, "安全移除区间重叠"):
            script.prepare_plot_segments(self.job, self.root, self.good)

    def test_constraints_reach_zhuque_request(self):
        with mock.patch.object(plot_analysis.zhuque_client, "call_text_task", return_value={}) as call:
            plot_analysis._call_zhuque(30, "dialogue", constraints="Do not select video 0 from 70 to 80.")
        self.assertIn("Do not select video 0 from 70 to 80.", call.call_args.kwargs["prompt"])


if __name__ == "__main__":
    unittest.main()
