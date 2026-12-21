"""Signed, single-attempt requests to the shared SMS verification service."""
import hashlib
from pathlib import Path
import re
from urllib.parse import urlsplit

from fastapi import HTTPException
import requests

from .config import ROOT, settings


HTTP = requests.Session()
HTTP.trust_env = False

_UNAVAILABLE = "短信服务暂不可用，请稍后重试"
_INVALID_CODE = "验证码错误或已过期，请重新获取验证码"
_RATE_LIMITED = "验证码发送过于频繁，请稍后再试"


class SMSCodeRejected(HTTPException):
    """The SMS service explicitly rejected a code without consuming it."""

    def __init__(self, *, code_expired: bool = False):
        self.code_expired = code_expired
        super().__init__(400, _INVALID_CODE)


def _configuration() -> tuple[str, str, int] | None:
    config = settings.sms
    if config.enabled is not True or not isinstance(config.base_url, str):
        return None
    base_url = config.base_url.strip().rstrip("/")
    try:
        parsed = urlsplit(base_url)
        # Accessing port also rejects malformed port values.
        parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "?" in base_url
        or "#" in base_url
        or any(character.isspace() or ord(character) < 32 or ord(character) == 127
               for character in base_url)
    ):
        return None
    if type(config.timeout) is not int or config.timeout <= 0:
        return None
    if not isinstance(config.sign_key_file, str) or not config.sign_key_file.strip():
        return None
    try:
        key_file = Path(config.sign_key_file)
        if not key_file.is_absolute():
            key_file = ROOT / key_file
        key = key_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError, ValueError):
        return None
    if not key:
        return None
    return base_url, key, config.timeout


def configured() -> bool:
    return _configuration() is not None


def _signature(payload: dict, key: str) -> str:
    values = [
        f"{name}={value}"
        for name, value in sorted(payload.items())
        if value is not None and value != "" and not isinstance(value, bool)
    ]
    source = "&".join(values) + "&signSalt=" + key
    return hashlib.md5(source.encode("utf-8")).hexdigest()


def _mobile(phone: str) -> str:
    match = re.fullmatch(r"\+86(1[3-9][0-9]{9})", phone) if isinstance(phone, str) else None
    if match is None:
        raise HTTPException(400, "请输入有效的中国大陆手机号")
    return match.group(1)


def _post(endpoint: str, payload: dict, *, verifying: bool = False) -> None:
    config = _configuration()
    if config is None:
        raise HTTPException(503, _UNAVAILABLE)
    base_url, key, timeout = config
    try:
        response = HTTP.post(
            base_url + endpoint,
            json=payload,
            headers={"Sign": _signature(payload, key)},
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.Timeout:
        raise HTTPException(
            503, "短信服务请求超时，请重新获取验证码后再试，请勿重复验证原验证码"
        ) from None
    except requests.RequestException:
        raise HTTPException(
            503, "短信服务连接异常，请重新获取验证码后再试，请勿重复验证原验证码"
        ) from None
    if not 200 <= response.status_code < 300:
        raise HTTPException(503, _UNAVAILABLE)
    try:
        body = response.json()
    except ValueError:
        raise HTTPException(503, _UNAVAILABLE) from None
    if not isinstance(body, dict) or type(body.get("status_code")) is not int:
        raise HTTPException(503, _UNAVAILABLE)
    if body["status_code"] == 1:
        return
    if body["status_code"] != -1 or not isinstance(body.get("msg"), str):
        raise HTTPException(503, _UNAVAILABLE)
    message = body["msg"].strip().rstrip("!！")
    if verifying and message == "验证码错误":
        raise SMSCodeRejected()
    if verifying and message == "验证码过期，请重新获取":
        raise SMSCodeRejected(code_expired=True)
    if not verifying and message in ("发送验证码频繁，请稍后再试", "频率超限请明天再试"):
        raise HTTPException(429, _RATE_LIMITED)
    raise HTTPException(503, _UNAVAILABLE)


def send_code(phone: str) -> None:
    _post("/api/video_tool/sendCaptcha", {"mobile": _mobile(phone)})


def verify_code(phone: str, code: str) -> None:
    mobile = _mobile(phone)
    if not isinstance(code, str) or re.fullmatch(r"[0-9]{6}", code) is None:
        raise HTTPException(400, "请输入6位数字验证码")
    _post("/api/video_tool/verifyCaptcha", {"mobile": mobile, "captcha": code}, verifying=True)
