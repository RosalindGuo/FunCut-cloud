"""Offline narration length repair and durable draft evidence contracts.

All model responses are fixtures. Every unmocked HTTP request is forbidden.
Run with: python -m unittest discover -s tests -p test_narration_word_budget.py
"""
from contextlib import ExitStack
from copy import deepcopy
import json
import math
from pathlib import Path
import shutil
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from app import credits, jobstore, orchestrator
from app.config import TTSSettings, ZhuqueSettings
from app.stages import narration_script, tts


class NarrationWordBudgetTests(unittest.TestCase):
    durations = (5, 15, 30, 60, 120, 180, 300, 600)

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.test_base = Path(__file__).resolve().parents[1] / ".test-tmp" / "narration-word-budget"
        self.root = self.test_base / uuid4().hex
        (self.root / "work").mkdir(parents=True)
        self.addCleanup(self.cleanup_test_data)
        self.stack.enter_context(patch.object(narration_script.settings, "storage_dir", str(self.root)))
        self.stack.enter_context(patch.object(narration_script.settings, "tts", TTSSettings(
            provider="zhuque", zhuque_model="qwen-audio-3.0-tts-plus")))
        self.stack.enter_context(patch.object(narration_script.settings, "zhuque", ZhuqueSettings(
            enabled=True, base_url="https://gateway.invalid", system="zhangshi", system_id="zhangshi",
            model_api_key="narration-model-test-key", tool_api_key="narration-tool-test-key", operator="offline-test",
            narration_task_code="P_NARRATION_OFFLINE", submit_retries=0)))
        self.http = self.stack.enter_context(patch(
            "requests.sessions.Session.request", side_effect=AssertionError("External requests are forbidden in these tests")))
        self.job = {
            "id": "offline-narration-budget",
            "options": {"mode": "narration", "target_duration": 30,
                        "target_narration_language": "en-US", "narration_perspective": "third_person",
                        "narration_style": "suspense", "enable_safety_audit": False},
            "media": [{"path": "input/episode.mp4", "duration": 60, "has_audio": True}],
            "inputs": {}, "usage": {},
            "artifacts": {"subtitles": {"0": "work/subtitle.srt"}},
            "stages": {"narration_script": {}, "tts": {}, "script": {}, "render": {}},
        }
        jobstore.job_dir(self.job["id"]).mkdir(parents=True)
        self.write_subtitles(self.root)

    def cleanup_test_data(self):
        target = self.root.resolve()
        if target.parent != self.test_base.resolve():
            raise AssertionError("Refusing cleanup outside isolated narration test-data")
        shutil.rmtree(target)

    @staticmethod
    def write_subtitles(jdir, duration=30):
        (jdir / "work").mkdir(parents=True, exist_ok=True)
        duration = int(duration)
        end = f"{duration // 3600:02d}:{duration % 3600 // 60:02d}:{duration % 60:02d},000"
        (jdir / "work/subtitle.srt").write_text(
            f"1\n00:00:00,000 --> {end}\n"
            "She found a mysterious letter. The final mystery remains unresolved.\n", encoding="utf-8")

    @staticmethod
    def plan(word_count, *, target_seconds=30):
        # Non-overlapping safe source spans scale with the requested duration.
        words = ["detail"] * (word_count - 4) + ["The", "mystery", "remains", "unresolved"]
        lines = []
        count = max(1, math.ceil(target_seconds / 8))
        for index in range(count):
            start = word_count * index // count
            end = word_count * (index + 1) // count
            lines.append({"video": 0, "source_start": target_seconds * index / count,
                          "source_end": target_seconds * (index + 1) / count, "text": " ".join(words[start:end])})
        return {"summary": "A letter reveals an unresolved mystery.", "lines": lines}

    def timed_job(self, duration):
        options = {**deepcopy(self.job["options"]), "target_duration": duration}
        job = jobstore.create_job(options)
        directory = jobstore.job_dir(job["id"])
        self.write_subtitles(directory, duration)
        job["media"] = [{"path": "input/episode.mp4", "duration": duration * 2, "has_audio": True}]
        job["artifacts"]["subtitles"] = {"0": "work/subtitle.srt"}
        jobstore.save(job)
        return job, directory

    def assert_output_token_budget(self, call, duration):
        maximum = call.kwargs["max_tokens"]
        self.assertIsInstance(maximum, int)
        self.assertGreaterEqual(maximum, 4000)
        self.assertLessEqual(maximum, 8192)
        if duration == 30:
            self.assertEqual(maximum, 4000)
        if duration == 600:
            self.assertGreater(maximum, 4000)

    @staticmethod
    def word_count(plan):
        # These fixtures contain plain ASCII words; count independently of the
        # product's Unicode punctuation rules.
        return sum(len(line["text"].split()) for line in plan["lines"])

    def model(self, plans):
        values = iter(plans)
        return self.stack.enter_context(patch.object(
            narration_script.zhuque_client, "call_text_task", side_effect=lambda *args, **kwargs: deepcopy(next(values))))

    def attempts(self, jdir=None):
        return json.loads(((jdir or self.root) / "work/narration_attempts.json").read_text(encoding="utf-8"))

    def assert_budget(self, variables, minimum=71, maximum=84, preferred=78):
        self.assertEqual(variables["min_spoken_units"], minimum)
        self.assertEqual(variables["max_spoken_units"], maximum)
        self.assertEqual(variables["target_spoken_units"], preferred)

    def test_93_word_draft_receives_explicit_compression_feedback_and_78_word_draft_passes(self):
        gateway = self.model([self.plan(93), self.plan(78)])
        original_builder = narration_script._call_zhuque
        with patch.object(narration_script, "_call_zhuque", wraps=original_builder) as builder:
            narration_script.run(self.job, self.root)
        self.assertEqual(gateway.call_count, 2)
        first = gateway.call_args_list[0]
        second = gateway.call_args_list[1]
        self.assert_budget(first.args[1])
        self.assert_budget(second.args[1])
        self.assertIn("71-84", first.kwargs["prompt"])
        self.assertIn("78", first.kwargs["prompt"])
        self.assertFalse(first.args[1].get("revision_instructions"))
        feedback = second.args[1]["revision_instructions"]
        for value in ("93", "35.8", "78", "84", "15", "9"):
            self.assertIn(value, feedback)
        self.assertRegex(feedback.lower(), r"shorten|compress")
        self.assertRegex(feedback.lower(), r"fact|caus")
        self.assertRegex(feedback.lower(), r"hook|ending")
        self.assertRegex(feedback.lower(), r"safe|source|range")
        self.assertIn(feedback, second.kwargs["prompt"])
        # Existing feedback + draft transport remains compatible too.
        retry_variables = builder.call_args_list[1].args[0]
        self.assertIn("Fix these validation problems", retry_variables["subtitle_timeline"])
        self.assertIn("Previous draft to revise", retry_variables["subtitle_timeline"])
        accepted = json.loads((self.root / "work/narration_script.json").read_text(encoding="utf-8"))
        self.assertEqual(self.word_count(accepted), 78)
        self.assertTrue(accepted["lines"][-1]["text"].endswith("The mystery remains unresolved"))
        self.assertEqual(accepted["language"], "en-US")
        self.http.assert_not_called()

    def test_rejected_and_accepted_drafts_are_recorded_with_counts_and_budget(self):
        self.model([self.plan(93), self.plan(80)])
        narration_script.run(self.job, self.root)
        evidence = self.attempts()
        self.assertEqual(evidence["version"], 1)
        self.assertEqual(self.job["artifacts"]["narration_attempts"], "work/narration_attempts.json")
        self.assertEqual(len(evidence["attempts"]), 2)
        rejected, accepted = evidence["attempts"]
        self.assertEqual((rejected["attempt"], rejected["generation_round"], rejected["status"]), (1, 1, "rejected"))
        self.assertEqual(rejected["spoken_units"], 93)
        self.assertAlmostEqual(rejected["estimated_seconds"], 93 / 2.6, delta=.02)
        self.assert_budget(rejected)
        self.assertTrue(any("too long" in problem for problem in rejected["problems"]))
        self.assertEqual(self.word_count(rejected["plan"]), 93)
        self.assertEqual((accepted["attempt"], accepted["generation_round"], accepted["status"]), (2, 1, "accepted"))
        self.assertEqual(accepted["spoken_units"], 80)
        self.assertEqual(accepted["problems"], [])
        self.assertEqual(self.word_count(accepted["plan"]), 80)

    def test_first_qualified_draft_is_accepted_without_paid_rewrite(self):
        gateway = self.model([self.plan(80)])
        narration_script.run(self.job, self.root)
        self.assertEqual(gateway.call_count, 1)
        attempt = self.attempts()["attempts"]
        self.assertEqual(len(attempt), 1)
        self.assertEqual((attempt[0]["attempt"], attempt[0]["generation_round"], attempt[0]["status"]), (1, 1, "accepted"))
        self.assertEqual(attempt[0]["spoken_units"], 80)
        self.assert_budget(attempt[0])
        self.assertFalse(gateway.call_args.args[1].get("revision_instructions"))
        self.assertIn("78", gateway.call_args.kwargs["prompt"])
        self.assertIn("narration_script", self.job["artifacts"])

    def test_continuously_long_drafts_fail_after_three_attempts_and_remain_inspectable(self):
        gateway = self.model([self.plan(93)] * 3)
        with self.assertRaisesRegex(RuntimeError, "校验未通过.*too long"):
            narration_script.run(self.job, self.root)
        self.assertEqual(gateway.call_count, 3)
        attempts = self.attempts()["attempts"]
        self.assertEqual([attempt["attempt"] for attempt in attempts], [1, 2, 3])
        self.assertTrue(all(attempt["status"] == "rejected" and attempt["spoken_units"] == 93 for attempt in attempts))
        self.assertTrue(all(attempt["problems"] for attempt in attempts))
        self.assertNotIn("narration_script", self.job["artifacts"])
        self.assertFalse((self.root / "work/narration_script.json").exists())
        self.http.assert_not_called()

    def test_orchestrator_stops_before_tts_when_length_repair_is_exhausted(self):
        # Exercise real stage scheduling instead of asserting TTS absence inside
        # a function that never calls TTS by itself.
        job = jobstore.create_job(deepcopy(self.job["options"]))
        jdir = jobstore.job_dir(job["id"])
        self.write_subtitles(jdir)
        job["media"] = deepcopy(self.job["media"])
        job["artifacts"] = deepcopy(self.job["artifacts"])
        jobstore.save(job)
        gateway = self.model([self.plan(93)] * 3)
        stages = {name: Mock() for name in orchestrator._STAGE_FUNCS}
        stages["narration_script"] = narration_script.run
        with patch.object(orchestrator, "_STAGE_FUNCS", stages), \
             patch.object(credits, "settle_job") as settle, patch.object(orchestrator.logger, "error"):
            orchestrator._run_job(job["id"])
        saved = jobstore.load(job["id"])
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["stages"]["narration_script"]["status"], "failed")
        for name in ("tts", "script", "render"):
            stages[name].assert_not_called()
            self.assertEqual(saved["stages"][name]["status"], "pending")
        self.assertEqual(gateway.call_count, 3)
        self.assertEqual(len(self.attempts(jdir)["attempts"]), 3)
        settle.assert_called_once_with(job["id"], success=False, note="任务失败，积分自动退回")
        self.http.assert_not_called()

    def test_measured_tts_rewrite_appends_a_new_generation_round_with_adjusted_budget(self):
        gateway = self.model([self.plan(78), self.plan(65)])
        narration_script.run(self.job, self.root)
        original_attempt = deepcopy(self.attempts()["attempts"][0])
        original_plan = json.loads((self.root / "work/narration_script.json").read_text(encoding="utf-8"))
        feedback = "Measured audio was too long; preserve the ending and shorten the spoken script."
        narration_script.run(self.job, self.root, length_feedback=feedback, spoken_units_target=65)
        attempts = self.attempts()["attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], original_attempt)
        self.assertEqual((attempts[1]["generation_round"], attempts[1]["attempt"], attempts[1]["spoken_units"]), (2, 1, 65))
        self.assert_budget(attempts[1], minimum=59, maximum=70, preferred=65)
        self.assertEqual(attempts[1]["status"], "accepted")
        self.assert_budget(gateway.call_args.args[1], minimum=59, maximum=70, preferred=65)
        self.assertIn(feedback, gateway.call_args.kwargs["prompt"])
        self.assertIn(json.dumps(original_plan, ensure_ascii=False), gateway.call_args.kwargs["prompt"])
        revision = gateway.call_args.args[1]["revision_instructions"]
        self.assertIn("from 78 to about 65 words", revision)
        self.assertIn("remove at least 13 words", revision)
        self.assertIn("instead of generating a different story", revision)
        self.assertIn(revision, gateway.call_args.kwargs["prompt"])
        self.assertEqual(self.word_count(json.loads((self.root / "work/narration_script.json").read_text(encoding="utf-8"))), 65)

    def test_generation_budget_does_not_replace_existing_prediction_tolerance_with_strict_84_word_cap(self):
        # The preferred generation range is narrower than the validation band.
        self.assertEqual(narration_script._validate(self.plan(85), self.job["media"], 30, "en-US"), [])
        self.assertTrue(any("too long" in problem for problem in narration_script._validate(
            self.plan(93), self.job["media"], 30, "en-US")))
        self.assertEqual(narration_script._language_settings("en-US")["words_per_second"], 2.6)

    def test_spoken_budget_counts_lines_not_summary_and_keeps_existing_word_punctuation_rules(self):
        plan = self.plan(80)
        plan["summary"] = "background " * 100
        gateway = self.model([plan])
        narration_script.run(self.job, self.root)
        self.assertEqual(gateway.call_count, 1)
        self.assertEqual(self.attempts()["attempts"][0]["spoken_units"], 80)
        for text in ("She can't re-enter the locked-room.", "She can’t re-enter the locked-room."):
            self.assertEqual(narration_script._spoken_units(text, "en-US"), 5)

    def test_non_english_keeps_language_budget_and_gets_directional_previous_draft_feedback(self):
        self.job["options"]["target_narration_language"] = "es-ES"
        plans = [self.plan(120), self.plan(85)]
        for plan in plans:
            plan["summary"] = "Una carta contiene un misterio."
            for line in plan["lines"]:
                line["text"] = line["text"].replace("detail", "detalle").replace(
                    "The mystery remains unresolved", "El misterio sigue abierto")
        gateway = self.model(plans)
        narration_script.run(self.job, self.root)
        self.assertEqual(gateway.call_count, 2)
        for call in gateway.call_args_list:
            variables = call.args[1]
            self.assertEqual((variables["min_spoken_units"], variables["max_spoken_units"]), (77, 92))
            self.assertEqual(variables["target_spoken_units"], 86)
            self.assertNotIn("English narration word budget", call.kwargs["prompt"])
        self.assertFalse(gateway.call_args_list[0].args[1].get("revision_instructions"))
        self.assertIn("Shorten/compress the previous draft from 120 to about 86 words", gateway.call_args.kwargs["prompt"])
        self.assertIn("FULL final story hook/ending", gateway.call_args.args[1]["revision_instructions"])
        self.assertIn("Fix these validation problems", gateway.call_args.kwargs["prompt"])
        self.assertIn("Previous draft to revise", gateway.call_args.kwargs["prompt"])
        evidence = self.attempts()["attempts"]
        self.assertEqual([attempt["spoken_units"] for attempt in evidence], [120, 85])
        self.assertEqual([attempt["status"] for attempt in evidence], ["rejected", "accepted"])
        self.assertTrue(all(attempt["language"] == "es-ES" for attempt in evidence))
        self.assertEqual(narration_script._language_settings("es-ES")["words_per_second"], 2.85)
        self.http.assert_not_called()

    def test_direct_llm_receives_the_same_explicit_english_compression_instructions(self):
        with patch.object(narration_script.zhuque_client, "configured", return_value=False), \
             patch.object(narration_script.zhuque_client, "call_text_task") as gateway, \
             patch.object(narration_script, "_call_llm", side_effect=[self.plan(93), self.plan(78)]) as direct:
            narration_script.run(self.job, self.root)
        gateway.assert_not_called()
        self.assertEqual(direct.call_count, 2)
        prompt = direct.call_args_list[1].args[0]
        for value in ("93", "35.8", "78", "84", "15", "9"):
            self.assertIn(value, prompt)
        self.assertIn("Shorten/compress", prompt)
        self.assertIn("causal order", prompt)
        self.assertIn("final story hook", prompt)
        self.assertIn("valid safe source ranges", prompt)
        self.assertEqual([attempt["status"] for attempt in self.attempts()["attempts"]], ["rejected", "accepted"])
        self.http.assert_not_called()

    def test_invalid_json_attempt_is_recorded_without_an_invented_word_count_then_retried(self):
        with patch.object(narration_script.zhuque_client, "call_text_task", side_effect=[
                json.JSONDecodeError("Invalid model JSON", "{", 1), self.plan(78)]) as gateway:
            narration_script.run(self.job, self.root)
        self.assertEqual(gateway.call_count, 2)
        rejected, accepted = self.attempts()["attempts"]
        self.assertEqual((rejected["generation_round"], rejected["attempt"], rejected["status"]), (1, 1, "rejected"))
        self.assertIsNone(rejected["plan"])
        self.assertIsNone(rejected["spoken_units"])
        self.assertIsNone(rejected["estimated_seconds"])
        self.assertTrue(any("valid JSON" in problem for problem in rejected["problems"]))
        self.assert_budget(rejected)
        self.assertEqual((accepted["attempt"], accepted["status"], accepted["spoken_units"]), (2, "accepted", 78))
        self.assertIn("LLM did not return valid JSON", gateway.call_args.kwargs["prompt"])
        self.http.assert_not_called()

    def test_first_draft_budget_scales_from_5_to_600_seconds(self):
        for duration in self.durations:
            with self.subTest(target_seconds=duration):
                job, directory = self.timed_job(duration)
                preferred = round(duration * 2.6)
                minimum = math.ceil(duration * 2.6 * .9)
                maximum = math.floor(duration * 2.6 * 1.08)
                with patch.object(narration_script.zhuque_client, "call_text_task", return_value=self.plan(
                        preferred, target_seconds=duration)) as gateway:
                    narration_script.run(job, directory)
                self.assertEqual(gateway.call_count, 1)
                self.assert_budget(gateway.call_args.args[1], minimum=minimum, maximum=maximum, preferred=preferred)
                self.assertEqual(gateway.call_args.args[1]["target_duration_seconds"], duration)
                self.assertIn(f"aim for {preferred} total English words", gateway.call_args.kwargs["prompt"])
                self.assertIn(f"{minimum}-{maximum}", gateway.call_args.kwargs["prompt"])
                self.assert_output_token_budget(gateway.call_args, duration)
                attempts = self.attempts(directory)["attempts"]
                self.assertEqual(len(attempts), 1)
                self.assertEqual((attempts[0]["generation_round"], attempts[0]["attempt"], attempts[0]["status"]), (1, 1, "accepted"))
                self.assertEqual(attempts[0]["spoken_units"], preferred)
                self.assert_budget(attempts[0], minimum=minimum, maximum=maximum, preferred=preferred)
                self.assertAlmostEqual(attempts[0]["estimated_seconds"], duration, delta=.02)
                self.assertEqual(self.word_count(json.loads((directory / "work/narration_script.json").read_text(encoding="utf-8"))), preferred)
        self.http.assert_not_called()

    def test_overlong_repair_uses_dynamic_word_differences_at_every_supported_duration(self):
        for duration in self.durations:
            with self.subTest(target_seconds=duration):
                job, directory = self.timed_job(duration)
                preferred = round(duration * 2.6)
                minimum = math.ceil(duration * 2.6 * .9)
                maximum = math.floor(duration * 2.6 * 1.08)
                overlong = math.ceil(preferred * 1.25) + 1
                with patch.object(narration_script.zhuque_client, "call_text_task", side_effect=[
                        self.plan(overlong, target_seconds=duration), self.plan(preferred, target_seconds=duration)]) as gateway:
                    narration_script.run(job, directory)
                self.assertEqual(gateway.call_count, 2)
                variables = gateway.call_args.args[1]
                self.assert_budget(variables, minimum=minimum, maximum=maximum, preferred=preferred)
                revision = variables["revision_instructions"]
                self.assertIn(f"from {overlong} to about {preferred} words", revision)
                self.assertIn(f"remove at least {overlong - preferred} words", revision)
                self.assertIn(f"It is {overlong - maximum} words above", revision)
                self.assertIn(f"estimated speech: {overlong / 2.6:.1f}s", revision)
                self.assertIn(revision, gateway.call_args.kwargs["prompt"])
                self.assert_output_token_budget(gateway.call_args, duration)
                attempts = self.attempts(directory)["attempts"]
                self.assertEqual([item["generation_round"] for item in attempts], [1, 1])
                self.assertEqual([item["status"] for item in attempts], ["rejected", "accepted"])
                self.assertEqual([item["spoken_units"] for item in attempts], [overlong, preferred])
                self.assert_budget(attempts[1], minimum=minimum, maximum=maximum, preferred=preferred)
        self.http.assert_not_called()

    def test_measured_tts_ratio_drives_positive_and_negative_budget_adjustments_for_every_duration(self):
        for duration in self.durations:
            for ratio in (1.25, .75):
                with self.subTest(target_seconds=duration, measured_ratio=ratio):
                    job, directory = self.timed_job(duration)
                    original_units = round(duration * 2.6)
                    calibrated_units = original_units * (1 / ratio)
                    preferred = round(calibrated_units)
                    minimum = math.ceil(calibrated_units * .9)
                    maximum = math.floor(calibrated_units * 1.08)
                    feedback = f"Measured audio ratio is {ratio}; preserve the original ending."
                    with patch.object(narration_script.zhuque_client, "call_text_task", side_effect=[
                            self.plan(original_units, target_seconds=duration), self.plan(preferred, target_seconds=duration)]) as gateway:
                        narration_script.run(job, directory)
                        first = deepcopy(self.attempts(directory)["attempts"][0])
                        prior_plan = json.loads((directory / "work/narration_script.json").read_text(encoding="utf-8"))
                        original_run = narration_script.run
                        with patch.object(tts, "_run", side_effect=[tts.NarrationLengthError(feedback, ratio), None]) as synth, \
                             patch.object(narration_script, "run", wraps=original_run) as rewrite:
                            tts.run(job, directory)
                    self.assertEqual(synth.call_count, 2)
                    self.assertEqual(gateway.call_count, 2)
                    rewrite.assert_called_once()
                    self.assertAlmostEqual(rewrite.call_args.kwargs["spoken_units_target"], calibrated_units)
                    self.assertIn(feedback, rewrite.call_args.kwargs["length_feedback"])
                    self.assertIn(f"{duration * ratio:.3f}s", rewrite.call_args.kwargs["length_feedback"])
                    self.assertIn("Expand/add" if ratio < 1 else "Shorten/compress", rewrite.call_args.kwargs["length_feedback"])
                    variables = gateway.call_args.args[1]
                    self.assert_budget(variables, minimum=minimum, maximum=maximum, preferred=preferred)
                    revision = variables["revision_instructions"]
                    if ratio > 1:
                        self.assertIn(f"from {original_units} to about {preferred} words", revision)
                        self.assertIn(f"remove at least {original_units - preferred} words", revision)
                    else:
                        self.assertIn(f"Expand the previous draft from {original_units} to about {preferred} words", revision)
                        self.assertIn(f"add approximately {preferred - original_units} words", revision)
                    self.assertIn(json.dumps(prior_plan, ensure_ascii=False), gateway.call_args.kwargs["prompt"])
                    self.assertIn(feedback, gateway.call_args.kwargs["prompt"])
                    self.assertIn(revision, gateway.call_args.kwargs["prompt"])
                    self.assert_output_token_budget(gateway.call_args, duration)
                    attempts = self.attempts(directory)["attempts"]
                    self.assertEqual(len(attempts), 2)
                    self.assertEqual(attempts[0], first)
                    self.assertEqual((attempts[1]["generation_round"], attempts[1]["attempt"], attempts[1]["status"]), (2, 1, "accepted"))
                    self.assertEqual(attempts[1]["spoken_units"], preferred)
                    self.assert_budget(attempts[1], minimum=minimum, maximum=maximum, preferred=preferred)
        self.http.assert_not_called()


if __name__ == "__main__":
    unittest.main()
