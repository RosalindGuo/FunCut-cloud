import unittest
from unittest.mock import Mock, patch

from app import orchestrator
from app.config import ZhuqueSettings
from app.stages import zhuque_client as client


class AudioIdentityTests(unittest.TestCase):
    def setUp(self):
        self.zq = ZhuqueSettings(
            enabled=True, base_url="https://gateway.example.test", system="zhangshi",
            system_id="zhangshi", model_api_key="offline-model-key", tool_api_key="offline-tool-key", auth_id="-1", timeout=30,
            operator="离线测试操作员",
        )
        self.config_patch = patch.object(client.settings, "zhuque", self.zq)
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)

    def response(self, body):
        return Mock(status_code=200, json=Mock(return_value=body))

    def test_body_identity_and_existing_audio_parameters(self):
        response = self.response({"status_code": 1, "data": {"status": 2, "result": ["https://media.example.test/vocals.wav"]}})
        with patch.object(client.HTTP, "post", return_value=response) as post:
            result = client.process_audio("https://input.example.test/audio.mp3", "request-123")
        self.assertEqual(result, ["https://media.example.test/vocals.wav"])
        self.assertEqual(post.call_args.args, ("https://gateway.example.test/api/v1/processAudio",))
        self.assertEqual(post.call_args.kwargs["json"], {
            "system": "zhangshi", "operator": "离线测试操作员", "operator_id": "-1",
            "service": "audio_process", "type": 1, "container": "wav",
            "url": "https://input.example.test/audio.mp3", "client_request_id": "request-123", "region": 1,
            "extra_json": {"weixin_blongs_id": 3000},
        })
        self.assertEqual(post.call_args.kwargs["headers"]["x-api-key"], "offline-tool-key")
        self.assertEqual(post.call_args.kwargs["headers"]["x-system-id"], "zhangshi")
        self.assertEqual(post.call_args.kwargs["headers"]["auth-id"], self.zq.auth_id)
        self.assertNotIn("x-stream-id", post.call_args.kwargs["headers"])

    def test_wrong_system_is_rejected_before_submission(self):
        self.zq.system = "unknown-business"
        with patch.object(client.HTTP, "post") as post:
            with self.assertRaises(client.ZhuqueConfigError):
                client.process_audio("input", "id")
        post.assert_not_called()

    def test_async_task_still_uses_audio_query(self):
        response = self.response({"status_code": 1, "data": {"status": 1, "task_no": "PG-test"}})
        with patch.object(client.HTTP, "post", return_value=response), \
             patch.object(client, "_poll_audio_task", return_value=["url"]) as poll:
            self.assertEqual(client.process_audio("input", "id"), ["url"])
        poll.assert_called_once_with("PG-test")

    def test_rejected_request_does_not_retry_or_poll(self):
        response = self.response({"status_code": -1, "msg": "system/operator/operator_id is required", "data": []})
        with patch.object(client.HTTP, "post", return_value=response) as post, \
             patch.object(client, "_poll_audio_task") as poll:
            with self.assertRaisesRegex(RuntimeError, "system/operator/operator_id"):
                client.process_audio("input", "id")
        post.assert_called_once()
        poll.assert_not_called()

    def test_missing_identity_fails_before_network(self):
        for field in ("system", "system_id", "model_api_key", "tool_api_key", "operator"):
            with self.subTest(field=field), patch.object(self.zq, field, " "), \
                 patch.object(client.HTTP, "post") as post:
                with self.assertRaises(client.ZhuqueConfigError):
                    client.process_audio("input", "id")
                post.assert_not_called()

    def test_invalid_operator_type_fails_before_network(self):
        for value in (None, 42, False, [], {}):
            with self.subTest(operator=value), patch.object(self.zq, "operator", value), \
                 patch.object(client.HTTP, "post") as post:
                with self.assertRaises(client.ZhuqueConfigError):
                    client.process_audio("input", "id")
                post.assert_not_called()

    def test_identity_error_does_not_blame_material(self):
        for reason in ("system/operator/operator_id is required", "朱雀音频调用身份缺少: ZHUQUE_SYSTEM"):
            message = orchestrator._friendly_error("separate", reason)
            self.assertIn("服务配置异常", message)
            self.assertNotIn("调整素材", message)


if __name__ == "__main__":
    unittest.main()
