import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from app.stages import beat_selection, script


class BeatSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "work").mkdir()
        self.job = {
            "options": {"mode": "beat", "target_duration": 6},
            "inputs": {"bgm": "bgm.mp3"},
            "media": [{"path": "v0.mp4", "duration": 100}, {"path": "v1.mp4", "duration": 100}],
            "artifacts": {"highlights": "work/highlights.json", "beats": "work/beats.json", "bgm_duration": 100},
            "stages": {"script": {}},
        }
        (self.root / "work/beats.json").write_text(json.dumps({"beats": list(range(100))}))
        self.highlights = [
            {"video_index": i, "segments": [{"start": s, "end": s + 10, "score": 1} for s in (0, 20, 40)]}
            for i in range(2)
        ]

    def tearDown(self):
        self.temp.cleanup()

    def run_script(self, verdicts=None):
        (self.root / "work/highlights.json").write_text(json.dumps(self.highlights))
        result = ("accepted", np.ones((3, 1024)))
        with patch.object(beat_selection.VisualGuard, "check", side_effect=verdicts, return_value=result):
            script.run(self.job, self.root)
        return json.loads((self.root / "work/script.json").read_text())

    def test_target_exact_for_varied_lengths(self):
        for target in (0.3, 1.1, 15, 30, 60.13, 120):
            windows = script._beat_windows([n * 0.48 for n in range(500)], target)
            self.assertAlmostEqual(sum(windows), target, places=3)
            self.assertTrue(all(d > 0 for d in windows))

    def test_tiny_last_window_merged(self):
        self.assertEqual(script._beat_windows([0, 1, 2, 3, 4, 5, 6], 4.1), [2, 2.1])

    def test_same_candidate_not_reused(self):
        out = self.run_script()
        self.assertEqual([(s["src"], s["start"]) for s in out["segments"]],
                         [("v0.mp4", 0), ("v1.mp4", 0), ("v0.mp4", 20)])
        self.assertEqual(out["total_duration"], 6)

    def test_exhaustion_fails_instead_of_replaying(self):
        for entry in self.highlights:
            entry["segments"] = entry["segments"][:1]
        with self.assertRaisesRegex(RuntimeError, "不重复镜头不足"):
            self.run_script()

    def test_overlapping_candidates_not_used(self):
        self.highlights[0]["segments"].insert(1, {"start": 1, "end": 11, "score": 0.9})
        out = self.run_script()
        self.assertEqual(out["segments"][2]["start"], 20)

    def test_similarity_rejection_advances_to_new_shot(self):
        accept = ("accepted", np.ones((3, 1024)))
        out = self.run_script([accept, ("similar", None), accept, accept])
        self.assertEqual(out["segments"][1]["start"], 20)
        report = json.loads((self.root / "work/beat_selection.json").read_text())
        self.assertEqual(report["rejected"][0]["reason"], "similar")

    def test_outro_still_appended_separately(self):
        self.job["inputs"]["outro"] = "outro.mp4"
        self.job["artifacts"]["outro_info"] = {"duration": 3}
        out = self.run_script()
        self.assertEqual(out["total_duration"], 9)
        self.assertTrue(out["segments"][-1]["outro"])

    def test_plot_tail_protection_not_removed(self):
        self.job["options"]["mode"] = "plot"
        self.job["options"]["target_duration"] = 3.5
        segs = [{"src": "v0.mp4", "start": 5, "duration": 3}]
        with patch.object(script, "_plot_segments", return_value=segs):
            script.run(self.job, self.root)
        self.assertAlmostEqual(segs[-1]["duration"], 3.2)

    def test_no_visual_check_for_narration(self):
        self.job["options"]["mode"] = "narration"
        with patch.object(script, "_narration_segments", return_value=([{"duration": 6}], None, None)), \
             patch.object(beat_selection.VisualGuard, "check", side_effect=AssertionError("beat only")):
            script.run(self.job, self.root)

    def test_safety_filter_preserves_every_beat_and_target_duration(self):
        self.job["options"].update(enable_safety_audit=True, safety_action="auto_remove")
        self.job["artifacts"]["safety_audit"] = "work/safety.json"
        (self.root / "work/safety.json").write_text(json.dumps({"items": [
            {"video": 0, "start": 0, "end": 3, "severity": "block"},
            {"video": 1, "start": 0, "end": 1, "severity": "block"},
        ]}))
        out = self.run_script()
        self.assertEqual(out["total_duration"], 6)
        self.assertEqual([s["duration"] for s in out["segments"]], [2, 2, 2])
        self.assertEqual(out["segments"][0]["start"], 3)
        self.assertEqual(out["segments"][1]["start"], 1)

    def test_fragments_of_same_shot_are_not_reused_to_pad_duration(self):
        self.job["options"].update(enable_safety_audit=True, safety_action="auto_remove")
        self.job["artifacts"]["safety_audit"] = "work/safety.json"
        for entry in self.highlights:
            entry["segments"] = entry["segments"][:1]
        (self.root / "work/safety.json").write_text(json.dumps({"items": [
            {"video": i, "start": 3, "end": 5, "severity": "block"} for i in range(2)
        ]}))
        with self.assertRaisesRegex(RuntimeError, "不重复镜头不足"):
            self.run_script()


class VisualTests(unittest.TestCase):
    def test_black_and_white_blank(self):
        self.assertTrue(beat_selection.is_blank(np.zeros((3, 1024))))
        self.assertTrue(beat_selection.is_blank(np.full((3, 1024), 255)))

    def test_dark_textured_scene_not_blank(self):
        frames = np.tile(np.arange(1024) % 40, (3, 1))
        self.assertFalse(beat_selection.is_blank(frames))

    def test_identical_and_slight_brightness_shift_similar(self):
        frames = np.random.default_rng(1).uniform(30, 210, (3, 1024))
        self.assertTrue(beat_selection.visually_similar(frames, frames + 5))

    def test_distinct_images_not_similar(self):
        rng = np.random.default_rng(2)
        self.assertFalse(beat_selection.visually_similar(rng.uniform(0, 255, (3, 1024)), rng.uniform(0, 255, (3, 1024))))

    def test_bad_decode_is_skipped(self):
        with patch.object(beat_selection, "sample_frames", side_effect=RuntimeError()):
            self.assertEqual(beat_selection.VisualGuard(3).check(Path("bad.mp4"), 0, 2), ("decode_failed", None))

    def test_probe_limit_is_bounded(self):
        guard = beat_selection.VisualGuard(3)
        guard.checked = guard.limit
        with self.assertRaisesRegex(RuntimeError, "上限"):
            guard.check(Path("test.mp4"), 0, 2)


if __name__ == "__main__":
    unittest.main()
