import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.stages import separate


class ToolOnlySeparationTests(unittest.TestCase):
    def setUp(self):
        self.zq = SimpleNamespace(enabled=True, audio_process_enabled=True,
                                  base_url="https://gateway.example.test", model_api_key="offline-model-key",
                                  tool_api_key="offline-tool-key", system="zhangshi", system_id="zhangshi",
                                  operator="离线测试操作员", auth_id="-1")
        self.config = patch.object(separate.settings, "zhuque", self.zq)
        self.config.start()
        self.addCleanup(self.config.stop)

    def job(self):
        return {"id": "tool-only", "media": [
            {"path": "a.mp4", "has_audio": True, "duration": 8},
            {"path": "b.mp4", "has_audio": True, "duration": 12},
        ], "stages": {"separate": {}}, "artifacts": {}}

    def test_multiple_inputs_only_use_serial_tool_and_tool_accounting(self):
        job = self.job()
        with patch.object(separate.ffmpeg_util, "run"), \
             patch.object(separate, "_run_zhuque_audio_process") as tool, \
             patch.object(separate.jobstore, "save"), \
             patch.object(separate.jobstore, "add_usage") as usage:
            separate.run(job, Path("test-job"))
        self.assertEqual(tool.call_count, 2)
        self.assertEqual([call.args[3] for call in tool.call_args_list], [0, 1])
        self.assertEqual(job["artifacts"]["vocals"], {"0": "work/vocals_0.wav", "1": "work/vocals_1.wav"})
        self.assertEqual(job["artifacts"]["vocal_separation_provider"], "zhuque")
        self.assertEqual({call.args[1] for call in usage.call_args_list},
                         {"zhuque_audio_process_seconds", "zhuque_audio_process_requests"})

    def test_disabled_or_missing_configuration_fails_before_audio_or_network(self):
        for field, value in (("enabled", False), ("audio_process_enabled", False),
                             ("base_url", ""), ("model_api_key", ""), ("tool_api_key", "")):
            with self.subTest(field=field), patch.object(self.zq, field, value), \
                 patch.object(separate.ffmpeg_util, "run") as extract, \
                 patch.object(separate, "_run_zhuque_audio_process") as tool:
                with self.assertRaisesRegex(RuntimeError, "服务配置"):
                    separate.run(self.job(), Path("test-job"))
                extract.assert_not_called()
                tool.assert_not_called()

    def test_silent_material_needs_no_tool_configuration_or_submission(self):
        job = self.job()
        for media in job["media"]:
            media["has_audio"] = False
        with patch.object(self.zq, "audio_process_enabled", False), \
             patch.object(separate, "_run_zhuque_audio_process") as tool, \
             patch.object(separate.jobstore, "save"):
            separate.run(job, Path("test-job"))
        tool.assert_not_called()
        self.assertEqual(job["artifacts"]["vocals"], {})

    def test_tool_failure_is_propagated_without_provider_fallback(self):
        job = self.job()
        job["media"] = job["media"][:1]
        with patch.object(separate.ffmpeg_util, "run"), \
             patch.object(separate, "_run_zhuque_audio_process", side_effect=RuntimeError("tool unavailable")) as tool, \
             patch.object(separate.jobstore, "save"), \
             patch.object(separate.jobstore, "add_usage"):
            with self.assertRaisesRegex(RuntimeError, "tool unavailable"):
                separate.run(job, Path("test-job"))
        tool.assert_called_once()
        self.assertNotIn("vocals", job["artifacts"])


if __name__ == "__main__":
    unittest.main()
