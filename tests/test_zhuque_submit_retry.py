import unittest
from unittest.mock import Mock, patch

import requests

from app.config import ZhuqueSettings
from app.stages import zhuque_client as client


class ZhuqueSubmitRetryTests(unittest.TestCase):
    def setUp(self):
        self.zq = ZhuqueSettings(
            enabled=True,
            base_url="https://gateway.example.test",
            system="zhangshi",
            system_id="zhangshi",
            model_api_key="retry-model-test-key",
            tool_api_key="retry-tool-test-key",
            operator="retry-test-operator",
            timeout=180,
            submit_timeout=60,
            submit_retries=1,
            poll_interval=0,
        )
        self.config_patch = patch.object(client.settings, "zhuque", self.zq)
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)

    def test_transient_timeout_reuses_client_request_id(self):
        response = Mock(
            status_code=200,
            json=Mock(return_value={
                "status_code": 1,
                "data": {"status": 2, "result": {"text": '{"ok": true}'}},
            }),
        )
        with patch.object(
            client.HTTP,
            "post",
            side_effect=[requests.ReadTimeout("slow gateway"), response],
        ) as post:
            result = client.call_text_task("P_TEST", {"value": "x"})

        self.assertEqual(result, {"ok": True})
        self.assertEqual(post.call_count, 2)
        first_id = post.call_args_list[0].kwargs["json"]["client_request_id"]
        second_id = post.call_args_list[1].kwargs["json"]["client_request_id"]
        self.assertEqual(first_id, second_id)
        for attempt in post.call_args_list:
            self.assertEqual(attempt.kwargs["json"]["extra_json"]["weixin_blongs_id"], 3000)
            self.assertEqual(attempt.kwargs["json"]["operator"], "retry-test-operator")
        self.assertEqual(post.call_args_list[0].kwargs["timeout"], (15, 60))

    def test_exhausted_retries_exposes_request_id(self):
        with patch.object(
            client.HTTP,
            "post",
            side_effect=requests.ReadTimeout("slow gateway"),
        ) as post:
            with self.assertRaisesRegex(RuntimeError, r"client_request_id=funcut-"):
                client.call_text_task("P_TEST", {"value": "x"})

        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            post.call_args_list[0].kwargs["json"]["client_request_id"],
            post.call_args_list[1].kwargs["json"]["client_request_id"],
        )

    def test_task_query_recovers_from_transient_disconnect(self):
        response = Mock(
            status_code=200,
            json=Mock(return_value={
                "status_code": 1,
                "data": {"status": 2, "result": {"audios": ["https://audio.test/a.wav"]}},
            }),
        )
        with patch.object(
            client.HTTP,
            "post",
            side_effect=[requests.ConnectionError("disconnected"), response],
        ) as post, patch.object(client.time, "sleep"):
            result = client._poll_raw_task("PGG_TEST")

        self.assertEqual(result, {"audios": ["https://audio.test/a.wav"]})
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs["timeout"][0], 10)
        self.assertEqual(post.call_args_list[0].kwargs["timeout"][1], 20)
        self.assertEqual(post.call_args_list[0].kwargs["headers"]["Connection"], "close")

    def test_task_query_stops_after_three_transport_failures(self):
        with patch.object(
            client.HTTP,
            "post",
            side_effect=requests.ConnectionError("disconnected"),
        ) as post, patch.object(client.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "connection failed after 3 attempts"):
                client._poll_raw_task("PGG_TEST")

        self.assertEqual(post.call_count, 3)

    def test_audio_task_exposes_task_number_before_polling(self):
        response = Mock(
            status_code=200,
            json=Mock(return_value={
                "status_code": 1,
                "data": {"status": 1, "task_no": "PGG_AUDIO_TEST"},
            }),
        )
        accepted = Mock()
        with patch.object(client, "_submit_task", return_value=response), patch.object(
            client, "_poll_raw_task", return_value={"audios": ["https://audio.test/a.wav"]}
        ):
            result = client.call_audio_task(
                "P_TEST",
                "hello",
                on_task_accepted=accepted,
            )

        accepted.assert_called_once()
        self.assertEqual(accepted.call_args.args[0], "PGG_AUDIO_TEST")
        self.assertTrue(accepted.call_args.args[1].startswith("funcut-tts-"))
        self.assertEqual(result["task_no"], "PGG_AUDIO_TEST")
        self.assertEqual(result["client_request_id"], accepted.call_args.args[1])

    def test_qwen_audio_task_uses_resource_parameter_names(self):
        response = Mock(
            status_code=200,
            json=Mock(return_value={
                "status_code": 1,
                "data": {"status": 2, "result": {"audios": ["https://audio.test/a.wav"]}},
            }),
        )
        with patch.object(client, "_submit_task", return_value=response) as submit:
            result = client.call_audio_task(
                "P_QWEN",
                "hello",
                speed="1",
                voice_id="longanlingxin",
                vol="60",
                pitch_rate=1,
                parameter_schema="qwen_audio_3",
            )

        payload = submit.call_args.args[1]
        self.assertEqual(result["audios"], ["https://audio.test/a.wav"])
        self.assertTrue(result["client_request_id"].startswith("funcut-tts-"))
        self.assertEqual(payload["voice"], "longanlingxin")
        self.assertEqual(payload["user_prompt"], "hello")
        self.assertEqual(payload["variables"], {"user_prompt": "hello"})
        self.assertEqual(payload["volume"], 60)
        self.assertEqual(payload["pitch"], 1)
        self.assertFalse(payload["word_timestamp_enabled"])
        self.assertNotIn("voice_id", payload)
        self.assertNotIn("vol", payload)


if __name__ == "__main__":
    unittest.main()
