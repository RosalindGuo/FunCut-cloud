import unittest
from unittest.mock import Mock, patch

from app import orchestrator
from app.config import ZhuqueSettings
from app.stages import zhuque_client as client


class AudioIdentityTests(unittest.TestCase):
    def setUp(self):
        self.zq = ZhuqueSettings(
            enabled=True, base_url="https://gateway.example.test", system="phoenix",
            system_id="phoenix", stream_id="test-only", auth_id="-1", timeout=30,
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
            "system": "phoenix", "operator": "FunCut", "operator_id": "-1",
            "service": "audio_process", "type": 1, "container": "wav",
            "url": "https://input.example.test/audio.mp3", "client_request_id": "request-123", "region": 1,
        })
        self.assertEqual(post.call_args.kwargs["headers"]["auth-id"], "-1")
        self.assertEqual(post.call_args.kwargs["headers"]["x-stream-id"], "test-only")

    def test_configured_identity_not_replaced(self):
        self.zq.system = "test-system"
        self.zq.auth_id = "test-operator-id"
        response = self.response({"status_code": 1, "data": {"status": 2, "result": ["url"]}})
        with patch.object(client.HTTP, "post", return_value=response) as post:
            client.process_audio("input", "id", audio_type=2, container="mp4")
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["system"], "test-system")
        self.assertEqual(body["operator_id"], "test-operator-id")
        self.assertEqual((body["type"], body["container"]), (2, "mp4"))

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
        for field in ("system", "auth_id"):
            with self.subTest(field=field), patch.object(self.zq, field, " "), \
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
