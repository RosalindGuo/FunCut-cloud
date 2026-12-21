"""Offline protocol checks: freshly generated keys, real RSA/AES, no network."""
import base64
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import re
import shutil
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.x509.oid import NameOID

from app.wechatpay import (WeChatPayClient, WeChatPayConfigurationError,
                          WeChatPayGatewayError, WeChatPayVerificationError)


class WeChatPayProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.merchant_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.wechat_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.base = Path(__file__).resolve().parents[2] / "audit" / "wechat-pay-local" / "protocol-tests"
        self.folder = self.base / uuid4().hex
        self.folder.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        (self.folder / "merchant.pem").write_bytes(self.merchant_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        (self.folder / "wechat.pem").write_bytes(self.wechat_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        # Test-only key; never reads production/chat credentials.
        (self.folder / "api.txt").write_bytes(b"test-only-32-byte-api-v3-key-123")
        self.config = SimpleNamespace(
            enabled=True, appid="wx0123456789abcdef", mchid="1234567890",
            api_v3_key_file=str(self.folder / "api.txt"),
            merchant_private_key_file=str(self.folder / "merchant.pem"),
            merchant_certificate_file="", merchant_serial_no="ABC123",
            wechatpay_public_key_file=str(self.folder / "wechat.pem"),
            wechatpay_public_key_id="PUB_KEY_ID_1234567890",
            notify_url="https://merchant.example.test/api/payments/wechat/notify", timeout=3,
            payment_window_minutes=120,
        )
        self.session = Mock()
        self.client = WeChatPayClient(self.config, session=self.session)

    def cleanup(self):
        if self.folder.resolve().parent != self.base.resolve():
            raise AssertionError("isolated cleanup path required")
        shutil.rmtree(self.folder)

    def signed(self, body, timestamp=None, serial=None):
        stamp = str(int(time.time()) if timestamp is None else timestamp)
        nonce = "offline-test-nonce"
        signature = self.wechat_key.sign(stamp.encode() + b"\n" + nonce.encode() + b"\n" + body + b"\n",
                                         padding.PKCS1v15(), hashes.SHA256())
        return {"Wechatpay-Timestamp": stamp, "Wechatpay-Nonce": nonce,
                "Wechatpay-Serial": serial or self.config.wechatpay_public_key_id,
                "Wechatpay-Signature": base64.b64encode(signature).decode()}

    def response(self, payload, status=200):
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        return SimpleNamespace(content=raw, headers=self.signed(raw), status_code=status)

    def test_native_request_signature_exact_body_and_query_string(self):
        self.session.request.return_value = self.response({"code_url": "weixin://wxpay/bizpayurl?pr=OFFLINE"})
        self.client.create_native_order("FC202611120000001234567812345678", "测试充值", 590, "2026-11-12T12:00:00+00:00")
        args, kwargs = self.session.request.call_args
        payload = json.loads(kwargs["data"])
        self.assertEqual(payload["amount"], {"total": 590, "currency": "CNY"})
        auth = dict(re.findall(r'(\w+)="([^"]+)"', kwargs["headers"]["Authorization"]))
        canonical = (args[0] + "\n/v3/pay/transactions/native\n" + auth["timestamp"] + "\n" + auth["nonce_str"] + "\n").encode() + kwargs["data"] + b"\n"
        self.merchant_key.public_key().verify(base64.b64decode(auth["signature"]), canonical,
                                              padding.PKCS1v15(), hashes.SHA256())
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["headers"]["Wechatpay-Serial"], self.config.wechatpay_public_key_id)
        self.session.request.return_value = self.response({"trade_state": "NOTPAY"})
        self.client.query_order("FC123456")
        args, kwargs = self.session.request.call_args
        auth = dict(re.findall(r'(\w+)="([^"]+)"', kwargs["headers"]["Authorization"]))
        path = "/v3/pay/transactions/out-trade-no/FC123456?mchid=1234567890"
        self.assertTrue(args[1].endswith(path))
        canonical = f"GET\n{path}\n{auth['timestamp']}\n{auth['nonce_str']}\n\n".encode()
        self.merchant_key.public_key().verify(base64.b64decode(auth["signature"]), canonical,
                                              padding.PKCS1v15(), hashes.SHA256())

    def test_rejects_unsigned_tampered_stale_and_unknown_key(self):
        raw = b'{"ok":true}'
        for headers, body in (({}, raw), (self.signed(raw), raw + b" "),
                              (self.signed(raw, int(time.time()) - 301), raw),
                              (self.signed(raw, serial="PUB_KEY_ID_999"), raw),
                              (self.signed(raw, int(time.time()) + 301), raw)):
            with self.subTest(headers=headers):
                with self.assertRaises(WeChatPayVerificationError):
                    self.client.verify(body, headers)

    def test_even_error_response_requires_valid_signature(self):
        raw = b'{"code":"ORDER_NOT_EXIST"}'
        self.session.request.return_value = SimpleNamespace(content=raw, headers={}, status_code=404)
        with self.assertRaises(WeChatPayVerificationError):
            self.client.query_order("FC123456")
        self.session.request.return_value = self.response({"code": "ORDER_NOT_EXIST"}, 404)
        with self.assertRaises(WeChatPayGatewayError) as caught:
            self.client.query_order("FC123456")
        self.assertEqual(caught.exception.code, "ORDER_NOT_EXIST")

    def test_empty_close_response_is_still_rsa_verified(self):
        self.session.request.return_value = SimpleNamespace(content=b"", headers=self.signed(b""), status_code=204)
        self.client.close_order("FC123456")
        self.session.request.return_value = SimpleNamespace(content=b"", headers={}, status_code=204)
        with self.assertRaises(WeChatPayVerificationError):
            self.client.close_order("FC123456")

    def test_real_aes_notification_and_tampering(self):
        transaction = {"out_trade_no": "FC123456", "trade_state": "SUCCESS", "amount": {"total": 590}}
        nonce, aad = b"0123456789ab", b"transaction"
        ciphertext = AESGCM(self.client.api_v3_key).encrypt(nonce, json.dumps(transaction).encode(), aad)
        event = {"event_type": "TRANSACTION.SUCCESS", "resource_type": "encrypt-resource",
                 "resource": {"algorithm": "AEAD_AES_256_GCM", "original_type": "transaction",
                              "nonce": nonce.decode(), "associated_data": aad.decode(),
                              "ciphertext": base64.b64encode(ciphertext).decode()}}
        raw = json.dumps(event).encode()
        self.assertEqual(self.client.parse_notification(raw, self.signed(raw)), transaction)
        # Even a correctly RSA-signed envelope cannot bypass GCM integrity.
        event["resource"]["associated_data"] = "tampered"
        raw = json.dumps(event).encode()
        with self.assertRaises(WeChatPayVerificationError):
            self.client.parse_notification(raw, self.signed(raw))
        with self.assertRaises(WeChatPayVerificationError):
            self.client.parse_notification(b"not-json", {})

    def test_certificate_serial_and_key_are_matched(self):
        now = datetime.now(timezone.utc)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "offline merchant")])
        certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                       .public_key(self.merchant_key.public_key()).serial_number(0xABC123)
                       .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
                       .sign(self.merchant_key, hashes.SHA256()))
        path = self.folder / "cert.pem"
        path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        self.config.merchant_certificate_file = str(path)
        self.config.merchant_serial_no = ""
        self.assertEqual(WeChatPayClient(self.config).serial_no, "ABC123")
        self.config.merchant_serial_no = "ABC124"
        with self.assertRaises(WeChatPayConfigurationError):
            WeChatPayClient(self.config)

    def test_disabled_still_allows_receiving_existing_payments_when_explicit(self):
        self.config.enabled = False
        with self.assertRaises(WeChatPayConfigurationError):
            WeChatPayClient(self.config)
        self.assertIsInstance(WeChatPayClient(self.config, allow_disabled=True), WeChatPayClient)

    def test_offline_inspector_never_networks_or_prints_key_paths(self):
        path = Path(__file__).resolve().parents[1] / "scripts" / "check_wechatpay.py"
        spec = importlib.util.spec_from_file_location("offline_wechat_inspector", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from app.config import settings
        self.config.enabled = False
        output = io.StringIO()
        with patch.object(settings,"wechatpay",self.config), patch("requests.sessions.Session.request",side_effect=AssertionError("network forbidden")), redirect_stdout(output):
            result = module.main([])
        data = json.loads(output.getvalue())
        self.assertEqual(result,0)
        self.assertTrue(data["ready"])
        self.assertFalse(data["enabled"])
        self.assertNotIn(str(self.folder),output.getvalue())
        self.assertNotIn("BEGIN",output.getvalue())
        output = io.StringIO()
        with redirect_stdout(output):
            result = module.main(["--certificate",str(self.folder / "wechat.pem")])
        self.assertEqual(result,2)
        self.assertIn("apiclient_cert.pem",output.getvalue())
        self.assertNotIn(str(self.folder),output.getvalue())


if __name__ == "__main__":
    unittest.main()
