import unittest
from unittest.mock import patch

from app.config import ZhuqueSettings
from app.stages import subtitles
from app.stages import zhuque_client


class ZhuqueAsrTests(unittest.TestCase):
    def test_native_srt_is_preserved(self):
        result = {"srt_text": "1\n00:00:00,000 --> 00:00:01,200\nHello.\n"}

        self.assertEqual(subtitles._zhuque_result_to_srt(result), result["srt_text"])

    def test_sentence_result_falls_back_to_srt(self):
        result = {
            "result": [
                {
                    "start_time": "00:00:00,000",
                    "end_time": "00:00:01,200",
                    "content": "Hello.",
                },
                {
                    "start_time": "00:00:01,200",
                    "end_time": "00:00:02,500",
                    "content": "Welcome to FunCut.",
                },
            ]
        }

        srt = subtitles._zhuque_result_to_srt(result)

        self.assertIn("00:00:00,000 --> 00:00:01,200", srt)
        self.assertIn("Welcome to FunCut.", srt)

    def test_raw_task_sends_audio_urls(self):
        configured = ZhuqueSettings(
            enabled=True,
            base_url="https://gateway.example.test",
            system="zhangshi",
            system_id="zhangshi",
            model_api_key="asr-model-test-key",
            tool_api_key="asr-tool-test-key",
            operator="asr-test-operator",
            timeout=30,
            asr_task_code="P_ASR_TEST",
        )
        response = unittest.mock.Mock(
            status_code=200,
            json=unittest.mock.Mock(
                return_value={
                    "status_code": 1,
                    "data": {"status": 2, "result": {"srt_text": "1\n..."}},
                }
            ),
        )
        with patch.object(zhuque_client.settings, "zhuque", configured), patch.object(
            zhuque_client.HTTP, "post", return_value=response
        ) as post:
            result = zhuque_client.call_raw_task(
                "P_ASR_TEST",
                {},
                audios=["https://media.example.test/sample.wav"],
            )

        self.assertEqual(result["srt_text"], "1\n...")
        self.assertTrue(result["client_request_id"].startswith("funcut-"))
        self.assertEqual(
            post.call_args.kwargs["json"]["audios"],
            ["https://media.example.test/sample.wav"],
        )


if __name__ == "__main__":
    unittest.main()
