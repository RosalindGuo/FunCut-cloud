import requests
import unittest

from app.stages import subtitles, zhuque_client


class AsrRetryPolicyTests(unittest.TestCase):
    def test_zhuque_business_failure_is_retryable_for_asr(self):
        error = RuntimeError(
            "Zhuque task failed: status=3, msg=Success, task_no=PG-123, client_request_id=funcut-1"
        )
        self.assertTrue(subtitles._is_retryable_error(error))

    def test_raw_task_failure_keeps_trace_identifiers(self):
        error = zhuque_client._raw_task_failure(
            {"msg": "Success", "data": {"status": 3, "request_id": "req-9"}},
            task_no="PG-123",
            client_request_id="funcut-1",
        )
        message = str(error)
        self.assertIn("status=3", message)
        self.assertIn("task_no=PG-123", message)
        self.assertIn("client_request_id=funcut-1", message)
        self.assertIn("request_id=req-9", message)

    def test_transport_failure_remains_retryable(self):
        self.assertTrue(subtitles._is_retryable_error(requests.ConnectionError("reset")))
