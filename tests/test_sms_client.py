"""Offline contracts for signed, single-attempt SMS requests."""
from contextlib import ExitStack
import hashlib
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import HTTPException
import requests

from app import sms_client


class SMSClientTests(unittest.TestCase):
    phone = "+8613800000000"
    mobile = "13800000000"
    fixture_key = "offline fixture+&=key"

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(__file__).resolve().parents[2] / "audit" / "sms-client-tests"
        self.root = self.base / uuid4().hex
        self.root.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.key_file = self.root / "fixture-sign-key.txt"
        self.key_file.write_text(self.fixture_key + "\n", encoding="utf-8")
        self.config = SimpleNamespace(
            enabled=True,
            base_url="https://sms.example.test/base/",
            sign_key_file=self.key_file.name,
            timeout=10,
        )
        self.stack.enter_context(patch.object(sms_client, "ROOT", self.root))
        self.stack.enter_context(patch.object(sms_client, "settings", SimpleNamespace(sms=self.config)))
        self.network = self.stack.enter_context(patch(
            "requests.sessions.Session.request", side_effect=AssertionError("Network access forbidden")
        ))
        self.response = Mock(status_code=200)
        self.response.json.return_value = {"status_code": 1}
        self.post = self.stack.enter_context(patch.object(sms_client.HTTP, "post", return_value=self.response))

    def cleanup(self):
        if self.root.resolve().parent != self.base.resolve():
            raise AssertionError("Refusing cleanup outside isolated SMS client tests")
        shutil.rmtree(self.root)

    def assert_http(self, status, function, *args):
        with self.assertRaises(HTTPException) as caught:
            function(*args)
        self.assertEqual(caught.exception.status_code, status)
        self.assertNotIn(self.fixture_key, str(caught.exception.detail))
        self.assertNotIn(self.phone, str(caught.exception.detail))
        self.assertNotIn(self.mobile, str(caught.exception.detail))
        self.assertNotIn("sms.example.test", str(caught.exception.detail))
        return caught.exception

    def test_configured_reads_relative_or_absolute_fixture_without_network(self):
        self.assertTrue(sms_client.configured())
        self.config.sign_key_file = str(self.key_file)
        self.assertTrue(sms_client.configured())
        self.post.assert_not_called()
        self.network.assert_not_called()

    def test_disabled_or_invalid_https_configuration_never_reads_key(self):
        self.config.enabled = False
        with patch.object(Path, "read_text") as read:
            self.assertFalse(sms_client.configured())
            read.assert_not_called()
        self.config.enabled = True
        for value in (
            "", None, "http://sms.example.test", "https://", "https://sms.example.test:bad",
            "https://user:password@sms.example.test", "https://sms.example.test?secret=fixture",
            "https://sms.example.test?", "https://sms.example.test#", "https://sms.example.test/#fragment",
            "https://sms.example.test/has space", "https://sms.example.test/\x00",
        ):
            with self.subTest(value=value), patch.object(Path, "read_text") as read:
                self.config.base_url = value
                self.assertFalse(sms_client.configured())
                read.assert_not_called()

    def test_empty_missing_unreadable_or_invalid_key_fails_closed(self):
        for value in ("", " \r\n\t"):
            with self.subTest(content=repr(value)):
                self.key_file.write_text(value, encoding="utf-8")
                self.assertFalse(sms_client.configured())
        self.key_file.write_bytes(b"\xff")
        self.assertFalse(sms_client.configured())
        self.config.sign_key_file = "missing-fixture.txt"
        self.assertFalse(sms_client.configured())
        self.config.sign_key_file = ""
        self.assertFalse(sms_client.configured())
        self.config.sign_key_file = str(self.root)
        self.assertFalse(sms_client.configured())
        self.config.sign_key_file = self.key_file.name
        with patch.object(Path, "read_text", side_effect=PermissionError("fixture unavailable")):
            self.assertFalse(sms_client.configured())
        self.post.assert_not_called()

    def test_invalid_timeout_fails_closed(self):
        for timeout in (0, -1, True, "10"):
            with self.subTest(timeout=timeout):
                self.config.timeout = timeout
                self.assertFalse(sms_client.configured())

    def test_signature_sorts_filters_and_preserves_raw_values_and_zero(self):
        payload = {
            "zero": 0, "value": "a b+&=中文", "captcha": "001234",
            "empty": "", "null": None, "false": False, "true": True,
        }
        expected = hashlib.md5(
            "captcha=001234&value=a b+&=中文&zero=0&signSalt=offline fixture+&=key".encode("utf-8")
        ).hexdigest()
        self.assertEqual(sms_client._signature(payload, self.fixture_key), expected)

    def test_send_sends_signed_national_mobile_once_and_disables_redirects(self):
        self.config.timeout = 7
        self.assertIsNone(sms_client.send_code(self.phone))
        expected_sign = hashlib.md5(
            b"mobile=13800000000&signSalt=offline fixture+&=key"
        ).hexdigest()
        self.post.assert_called_once_with(
            "https://sms.example.test/base/api/video_tool/sendCaptcha",
            json={"mobile": self.mobile}, headers={"Sign": expected_sign},
            timeout=7, allow_redirects=False,
        )
        self.assertRegex(expected_sign, r"^[0-9a-f]{32}$")
        self.network.assert_not_called()

    def test_verify_preserves_leading_zeroes_and_signs_both_fields(self):
        self.assertIsNone(sms_client.verify_code(self.phone, "001234"))
        expected_sign = hashlib.md5(
            b"captcha=001234&mobile=13800000000&signSalt=offline fixture+&=key"
        ).hexdigest()
        self.post.assert_called_once_with(
            "https://sms.example.test/base/api/video_tool/verifyCaptcha",
            json={"mobile": self.mobile, "captcha": "001234"},
            headers={"Sign": expected_sign}, timeout=10, allow_redirects=False,
        )

    def test_noncanonical_phone_and_nonnumeric_code_never_leave_process(self):
        for phone in (None, True, 13800000000, self.mobile, "+86 " + self.mobile,
                      "+8612800000000", "+86１３８００００００００", self.phone + "\n"):
            with self.subTest(phone=phone):
                self.assert_http(400, sms_client.send_code, phone)
                self.assert_http(400, sms_client.verify_code, phone, "001234")
        for code in (None, True, 123456, "12345", "1234567", "１２３４５６", " 001234", "001234\n"):
            with self.subTest(code=code):
                error = self.assert_http(400, sms_client.verify_code, self.phone, code)
                self.assertNotIsInstance(error, sms_client.SMSCodeRejected)
        self.post.assert_not_called()

    def test_only_integer_one_is_success(self):
        for value in (True, False, 1.0, "1", None, 0, -2):
            with self.subTest(value=value):
                self.response.json.return_value = {"status_code": value, "msg": "unknown fixture"}
                self.assert_http(503, sms_client.verify_code, self.phone, "001234")
        for body in (None, [], "success", {}, {"status": 1}):
            with self.subTest(body=body):
                self.response.json.return_value = body
                self.assert_http(503, sms_client.send_code, self.phone)

    def test_only_known_verify_rejections_are_marked_unconsumed(self):
        for message, expired in (
            ("验证码错误!", False), ("验证码错误！", False),
            ("验证码过期，请重新获取!", True), ("验证码过期，请重新获取！", True),
        ):
            with self.subTest(message=message):
                self.response.json.return_value = {"status_code": -1, "msg": message}
                error = self.assert_http(400, sms_client.verify_code, self.phone, "001234")
                self.assertIsInstance(error, sms_client.SMSCodeRejected)
                self.assertEqual(error.code_expired, expired)
                self.assert_http(503, sms_client.send_code, self.phone)
        self.response.json.return_value = {"status_code": -2, "msg": "验证码错误!"}
        self.assert_http(503, sms_client.verify_code, self.phone, "001234")

    def test_known_send_limits_are_429_and_other_messages_are_unavailable(self):
        for message in ("发送验证码频繁，请稍后再试！", "频率超限请明天再试"):
            with self.subTest(message=message):
                self.response.json.return_value = {"status_code": -1, "msg": message}
                self.assert_http(429, sms_client.send_code, self.phone)
                self.assert_http(503, sms_client.verify_code, self.phone, "001234")
        for message in (
            "非法请求来源", "sign error", "验证码发送失败！", "验证码服务异常", "验证码无效",
            "操作频繁", "unknown " + self.fixture_key + " " + self.mobile + " https://sms.example.test/raw",
        ):
            with self.subTest(message=message):
                self.response.json.return_value = {"status_code": -1, "msg": message}
                self.assert_http(503, sms_client.send_code, self.phone)
                self.assert_http(503, sms_client.verify_code, self.phone, "001234")

    def test_http_failures_and_redirects_are_unavailable_without_retry(self):
        for status in (301, 302, 307, 400, 401, 403, 404, 429, 500, 503):
            with self.subTest(status=status):
                self.post.reset_mock()
                self.response.status_code = status
                self.response.json.return_value = {"status_code": -1, "msg": "验证码错误!"}
                error = self.assert_http(503, sms_client.verify_code, self.phone, "001234")
                self.assertNotIsInstance(error, sms_client.SMSCodeRejected)
                self.post.assert_called_once()
                self.assertFalse(self.post.call_args.kwargs["allow_redirects"])

    def test_nonjson_and_request_errors_never_expose_service_details_or_retry(self):
        raw_error = self.fixture_key + " " + self.mobile + " https://sms.example.test/private"
        self.response.json.side_effect = ValueError(raw_error)
        error = self.assert_http(503, sms_client.verify_code, self.phone, "001234")
        self.assertTrue(error.__suppress_context__)
        self.response.json.side_effect = None
        for exception in (
            requests.Timeout(raw_error), requests.ConnectionError(raw_error),
            requests.RequestException(raw_error), requests.TooManyRedirects(raw_error),
        ):
            for function, args in ((sms_client.send_code, (self.phone,)),
                                   (sms_client.verify_code, (self.phone, "001234"))):
                with self.subTest(exception=type(exception).__name__, function=function.__name__):
                    self.post.reset_mock()
                    self.post.side_effect = exception
                    error = self.assert_http(503, function, *args)
                    self.assertTrue(error.__suppress_context__)
                    self.assertIn("重新获取验证码", error.detail)
                    self.assertIn("请勿重复验证", error.detail)
                    self.post.assert_called_once()

    def test_unconfigured_calls_fail_before_request_and_session_has_no_retries(self):
        self.config.enabled = False
        self.assert_http(503, sms_client.send_code, self.phone)
        self.assert_http(503, sms_client.verify_code, self.phone, "001234")
        self.post.assert_not_called()
        self.assertFalse(sms_client.HTTP.trust_env)
        for adapter in sms_client.HTTP.adapters.values():
            self.assertEqual(adapter.max_retries.total, 0)


if __name__ == "__main__":
    unittest.main()
