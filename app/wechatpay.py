"""Minimal WeChat Pay APIv3 Native client with mandatory RSA verification.

The merchant API certificate signs requests. The independently provisioned
WeChat Pay public key verifies every response and callback. Secrets are read
from operator-managed files; this module never logs request/response bodies.
"""
import base64
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

import requests
from cryptography import x509
from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import ROOT


class WeChatPayError(Exception):
    """A deliberately sanitized payment error suitable for application mapping."""


class WeChatPayConfigurationError(WeChatPayError):
    pass


class WeChatPayVerificationError(WeChatPayError):
    pass


class WeChatPayGatewayError(WeChatPayError):
    def __init__(self, code="GATEWAY_ERROR", status_code=502):
        self.code = code if re.fullmatch(r"[A-Z0-9_]{1,64}", str(code)) else "GATEWAY_ERROR"
        self.status_code = status_code
        super().__init__("微信支付服务暂不可用，请稍后重试")


def _json_object(raw):
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    result = json.loads(raw, object_pairs_hook=unique_pairs)
    if not isinstance(result, dict):
        raise ValueError("JSON object required")
    return result


def _path(value):
    path = Path(str(value))
    return path if path.is_absolute() else ROOT / path


class WeChatPayClient:
    base_url = "https://api.mch.weixin.qq.com"

    def __init__(self, config, session=None, *, allow_disabled=False):
        # Turning off new purchases must not discard already-paid transactions.
        if not config or (not config.enabled and not allow_disabled):
            raise WeChatPayConfigurationError("暂未开放支付")
        self.config = config
        try:
            if not re.fullmatch(r"wx[A-Za-z0-9]{16}", config.appid):
                raise ValueError("appid")
            if not re.fullmatch(r"[0-9]{6,32}", config.mchid):
                raise ValueError("mchid")
            if not re.fullmatch(r"PUB_KEY_ID_[0-9]+", config.wechatpay_public_key_id):
                raise ValueError("public key id")
            notify = urlsplit(config.notify_url)
            if notify.scheme != "https" or not notify.netloc or notify.query or notify.fragment or notify.username:
                raise ValueError("notification URL")
            self.private_key = serialization.load_pem_private_key(
                _path(config.merchant_private_key_file).read_bytes(), password=None
            )
            self.public_key = serialization.load_pem_public_key(_path(config.wechatpay_public_key_file).read_bytes())
            if not isinstance(self.private_key, rsa.RSAPrivateKey) or self.private_key.key_size < 2048:
                raise ValueError("merchant RSA key")
            if not isinstance(self.public_key, rsa.RSAPublicKey) or self.public_key.key_size < 2048:
                raise ValueError("WeChat RSA key")
            self.api_v3_key = _path(config.api_v3_key_file).read_bytes().rstrip(b"\r\n")
            if len(self.api_v3_key) != 32 or not self.api_v3_key.isascii():
                raise ValueError("APIv3 key must contain 32 ASCII bytes")
            self.serial_no = str(config.merchant_serial_no or "").upper()
            if config.merchant_certificate_file:
                certificate = x509.load_pem_x509_certificate(_path(config.merchant_certificate_file).read_bytes())
                certificate_serial = format(certificate.serial_number, "X")
                if self.serial_no and self.serial_no != certificate_serial:
                    raise ValueError("certificate serial mismatch")
                self.serial_no = certificate_serial
                if certificate.public_key().public_numbers() != self.private_key.public_key().public_numbers():
                    raise ValueError("certificate key mismatch")
                now = datetime.now(timezone.utc)
                before = certificate.not_valid_before_utc
                after = certificate.not_valid_after_utc
                if not before <= now <= after:
                    raise ValueError("merchant certificate expired")
            if not re.fullmatch(r"[A-F0-9]{1,64}", self.serial_no):
                raise ValueError("merchant certificate serial required")
            self.timeout = max(1.0, min(float(config.timeout), 30.0))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise WeChatPayConfigurationError("支付配置尚未就绪") from None
        self.session = session or requests.Session()

    def _authorization(self, method, path, body):
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(16)
        message = method.encode() + b"\n" + path.encode() + b"\n" + timestamp.encode() + b"\n" + nonce.encode() + b"\n" + body + b"\n"
        signature = base64.b64encode(self.private_key.sign(message, padding.PKCS1v15(), hashes.SHA256())).decode()
        return (
            'WECHATPAY2-SHA256-RSA2048 mchid="' + self.config.mchid
            + '",nonce_str="' + nonce + '",timestamp="' + timestamp
            + '",serial_no="' + self.serial_no + '",signature="' + signature + '"'
        )

    def verify(self, raw_body, headers):
        """Verify the exact bytes before parsing JSON, including on error replies."""
        headers = {str(key).lower(): str(value) for key, value in headers.items()}
        try:
            timestamp = headers["wechatpay-timestamp"]
            nonce = headers["wechatpay-nonce"]
            serial = headers["wechatpay-serial"]
            signature = headers["wechatpay-signature"]
            if serial != self.config.wechatpay_public_key_id:
                raise ValueError("unrecognized WeChat public key")
            if not timestamp.isdecimal() or abs(time.time() - int(timestamp)) > 300:
                raise ValueError("stale timestamp")
            if not nonce or len(nonce) > 128 or "\n" in nonce or "\r" in nonce:
                raise ValueError("invalid nonce")
            decoded = base64.b64decode(signature, validate=True)
            message = timestamp.encode() + b"\n" + nonce.encode() + b"\n" + raw_body + b"\n"
            self.public_key.verify(decoded, message, padding.PKCS1v15(), hashes.SHA256())
        except (KeyError, ValueError, TypeError, InvalidSignature):
            raise WeChatPayVerificationError("微信支付签名验证失败") from None

    def _request(self, method, path, payload=None):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode() if payload is not None else b""
        headers = {
            "Authorization": self._authorization(method, path, body),
            "Accept": "application/json", "Content-Type": "application/json",
            "Wechatpay-Serial": self.config.wechatpay_public_key_id,
            "User-Agent": "FunCut-WeChatPay/1.0",
        }
        try:
            response = self.session.request(method, self.base_url + path, data=body, headers=headers,
                                            timeout=self.timeout, allow_redirects=False)
        except requests.RequestException:
            raise WeChatPayGatewayError("NETWORK_ERROR") from None
        raw = response.content
        if len(raw) > 1024 * 1024:
            raise WeChatPayVerificationError("微信支付响应无效")
        self.verify(raw, response.headers)
        try:
            result = _json_object(raw) if raw else {}
        except (ValueError, UnicodeDecodeError):
            raise WeChatPayVerificationError("微信支付响应无效") from None
        if not 200 <= response.status_code < 300:
            raise WeChatPayGatewayError(result.get("code", "GATEWAY_ERROR"), response.status_code)
        return result

    def create_native_order(self, out_trade_no, description, total_fen, expires_at):
        result = self._request("POST", "/v3/pay/transactions/native", {
            "appid": self.config.appid, "mchid": self.config.mchid,
            "description": description, "out_trade_no": out_trade_no,
            "time_expire": expires_at, "notify_url": self.config.notify_url,
            "amount": {"total": total_fen, "currency": "CNY"},
        })
        code_url = result.get("code_url")
        if not isinstance(code_url, str) or not code_url.startswith("weixin://wxpay/") or len(code_url) > 2048:
            raise WeChatPayVerificationError("微信支付未返回有效二维码")
        return result

    def query_order(self, out_trade_no):
        return self._request("GET", "/v3/pay/transactions/out-trade-no/" + out_trade_no + "?" + urlencode({"mchid": self.config.mchid}))

    def close_order(self, out_trade_no):
        self._request("POST", "/v3/pay/transactions/out-trade-no/" + out_trade_no + "/close", {"mchid": self.config.mchid})

    def parse_notification(self, raw_body, headers):
        self.verify(raw_body, headers)
        try:
            notification = _json_object(raw_body)
            if notification.get("event_type") != "TRANSACTION.SUCCESS" or notification.get("resource_type") != "encrypt-resource":
                raise ValueError("unsupported notification")
            resource = notification["resource"]
            if resource.get("algorithm") != "AEAD_AES_256_GCM" or resource.get("original_type") != "transaction":
                raise ValueError("unsupported algorithm")
            ciphertext = base64.b64decode(resource["ciphertext"], validate=True)
            plaintext = AESGCM(self.api_v3_key).decrypt(resource["nonce"].encode(), ciphertext,
                                                     resource.get("associated_data", "").encode())
            transaction = _json_object(plaintext)
            if transaction.get("trade_state") != "SUCCESS":
                raise ValueError("not a successful transaction")
            return transaction
        except (KeyError, TypeError, ValueError, UnicodeDecodeError, AttributeError, InvalidTag):
            raise WeChatPayVerificationError("微信支付通知内容无效") from None
