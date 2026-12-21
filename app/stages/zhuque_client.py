"""Client for the company Zhuque AI gateway."""
import logging
import json
import time
import uuid
from collections.abc import Callable
from urllib.parse import urlsplit

import requests

from ..config import settings
from .. import call_records
from .http_session import WorkerSession
from .llm_json import parse_json_object


HTTP = WorkerSession()
logger = logging.getLogger("clipflow.zhuque")


def _recorded_post(url, **kwargs):
    validate_identity()
    payload = kwargs.get("json") or {}
    if "system" in payload and payload["system"] != settings.zhuque.system:
        raise ZhuqueConfigError("朱雀调用 system 必须与当前配置的任务所属业务系统一致")
    payload = {**payload, "operator": settings.zhuque.operator.strip()}
    if not urlsplit(url).path.rstrip("/").endswith("/queryTask"):
        extra = payload.get("extra_json")
        if extra is not None and not isinstance(extra, dict):
            raise ValueError("朱雀 extra_json 必须为 JSON 对象")
        # Include business attribution even without a job recording context.
        payload["extra_json"] = {**(extra or {}), "weixin_blongs_id": 3000}
    kwargs["json"] = payload
    headers = {
        name: value for name, value in (kwargs.get("headers") or {}).items()
        if str(name).lower() not in {"x-stream-id", "auth-id", "x-system-id", "x-api-key"}
    }
    kwargs["headers"] = {**headers, **_headers(payload=payload)}
    try:
        return call_records.post(HTTP, url, **kwargs)
    except requests.RequestException as exc:
        current = exc
        visited = set()
        while current is not None and id(current) not in visited:
            visited.add(id(current))
            current.args = tuple(_redact_secrets(value) if isinstance(value, str) else value for value in current.args)
            current = current.__cause__ or current.__context__
        raise


class ZhuqueConfigError(RuntimeError):
    pass


def _redact_secrets(value) -> str:
    text = str(value)
    keys = (getattr(settings.zhuque, name, None) for name in ("model_api_key", "tool_api_key"))
    secrets = {key.strip() for key in keys if isinstance(key, str) and key.strip()}
    auth_id = getattr(settings.zhuque, "auth_id", None)
    if isinstance(auth_id, str) and auth_id.strip() not in {"", "-1"}:
        secrets.add(auth_id.strip())
    for key in sorted(secrets, key=len, reverse=True):
        text = text.replace(key, "[REDACTED]")
    return text


def _gateway_error(message: str) -> RuntimeError:
    return RuntimeError(_redact_secrets(message))


def _raw_task_failure(payload: dict, *, task_no: str = "", client_request_id: str = "") -> RuntimeError:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    detail = data.get("msg") or data.get("message") or payload.get("msg") or "unknown"
    result = data.get("result") or payload.get("result") or {}
    reason = result.get("reason") if isinstance(result, dict) else None
    if isinstance(reason, str):
        try:
            reason = json.loads(reason)
        except (ValueError, TypeError):
            reason = None
    if isinstance(reason, dict):
        choices = reason.get("choices") or []
        finishes = [str(c.get("finish_reason")) for c in choices
                    if isinstance(c, dict) and c.get("finish_reason")]
        if finishes:
            detail = "provider_finish_reason=" + ",".join(finishes)
    resolved_task_no = str(task_no or data.get("task_no") or payload.get("task_no") or "-")
    trace = str(data.get("request_id") or payload.get("request_id") or "-")
    return _gateway_error(
        "Zhuque task failed: status=3, "
        f"msg={detail}, task_no={resolved_task_no}, "
        f"client_request_id={client_request_id or '-'}, request_id={trace}"
    )


def _submission_data(payload: dict, label: str, task_code: str, request_id: str) -> dict:
    """Distinguish a gateway rejection from an accepted model task."""
    if int(payload.get("status_code") or 0) not in {0, 1}:
        raise _gateway_error(
            f"Zhuque {label} rejected before task acceptance: "
            f"{payload.get('msg') or payload.get('message') or 'unknown'}; "
            f"code={task_code}; client_request_id={request_id}"
        )
    return payload.get("data") if isinstance(payload.get("data"), dict) else {}


def _submit_task(path: str, payload: dict, label: str):
    """Submit once, retrying transient transport failures with the same request id."""
    zq = settings.zhuque
    client_request_id = str(payload.get("client_request_id") or "unknown")
    attempts = max(1, int(zq.submit_retries) + 1)
    submit_timeout = max(5, min(int(zq.submit_timeout), int(zq.timeout)))
    started_at = time.monotonic()

    for attempt in range(1, attempts + 1):
        try:
            response = _recorded_post(
                f"{zq.base_url}{path}",
                json=payload,
                timeout=(15, submit_timeout),
            )
            elapsed = time.monotonic() - started_at
            logger.info(
                "Zhuque %s submitted request_id=%s attempt=%s/%s status=%s elapsed=%.2fs",
                label, client_request_id, attempt, attempts, response.status_code, elapsed,
            )
            return response
        except (requests.Timeout, requests.ConnectionError) as exc:
            elapsed = time.monotonic() - started_at
            logger.warning(
                "Zhuque %s transport failure request_id=%s attempt=%s/%s elapsed=%.2fs: %s",
                label, client_request_id, attempt, attempts, elapsed, _redact_secrets(exc),
            )
            if attempt >= attempts:
                raise _gateway_error(
                    f"Zhuque {label} submission timed out after {attempts} attempt(s); "
                    f"client_request_id={client_request_id}; elapsed={elapsed:.1f}s"
                ) from exc
            time.sleep(min(2.0, float(zq.poll_interval)))

    raise _gateway_error(f"Zhuque {label} submission failed; client_request_id={client_request_id}")


def configured(task_code: str) -> bool:
    return bool(task_code and configured_tool())


def configured_tool() -> bool:
    zq = settings.zhuque
    if not zq.enabled or not zq.base_url:
        return False
    try:
        validate_identity()
    except ZhuqueConfigError:
        return False
    return True


def validate_identity() -> None:
    """Validate the business identity, auth-id and keys needed by gateway calls."""
    zq = settings.zhuque
    if zq.system != "zhangshi" or zq.system_id != "zhangshi":
        raise ZhuqueConfigError(
            "朱雀系统配置不一致：ZHUQUE_SYSTEM_ID 与 ZHUQUE_SYSTEM 必须为 zhangshi；"
            "其它业务系统的任务需要单独配置")
    missing = [name for name, value in (
        ("ZHUQUE_MODEL_API_KEY", getattr(zq, "model_api_key", None)),
        ("ZHUQUE_TOOL_API_KEY", getattr(zq, "tool_api_key", None)),
        ("ZHUQUE_AUTH_ID", getattr(zq, "auth_id", None)),
    ) if not isinstance(value, str) or not value.strip()]
    if missing:
        raise ZhuqueConfigError("朱雀调用身份缺少: " + ", ".join(missing))
    if not isinstance(zq.operator, str) or not zq.operator.strip():
        raise ZhuqueConfigError("朱雀 operator 未配置，请填写朱雀账号的操作人姓名")


def _headers(include_gateway_auth: bool = True, *, payload: dict | None = None) -> dict:
    # The legacy flag cannot disable authentication. No-code requests use the tool key.
    validate_identity()
    code = (payload or {}).get("code")
    zq = settings.zhuque
    key = zq.model_api_key if isinstance(code, str) and code.strip() else zq.tool_api_key
    return {"Content-Type": "application/json",
            "x-system-id": "zhangshi",
            "x-api-key": key.strip(),
            "auth-id": zq.auth_id.strip()}


def _check_config(task_code: str) -> None:
    validate_identity()
    zq = settings.zhuque
    missing = []
    if not zq.base_url:
        missing.append("ZHUQUE_BASE_URL")
    if not task_code:
        missing.append("ZHUQUE_TASK_CODE")
    if missing:
        raise ZhuqueConfigError("朱雀配置缺少: " + ", ".join(missing))


def _check_base_config() -> None:
    validate_identity()
    zq = settings.zhuque
    missing = []
    if not zq.base_url:
        missing.append("ZHUQUE_BASE_URL")
    if missing:
        raise ZhuqueConfigError("朱雀配置缺少: " + ", ".join(missing))


def call_text_task(
    task_code: str,
    variables: dict,
    prompt: str = "",
    images: list[str] | None = None,
    *,
    thinking: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> dict:
    _check_config(task_code)
    zq = settings.zhuque
    client_request_id = f"funcut-{uuid.uuid4().hex}"
    template_variables = {key: str(value) for key, value in variables.items()}
    payload = {
        "code": task_code,
        "system": zq.system,
        "client_request_id": client_request_id,
        "variables": template_variables,
    }
    if prompt:
        payload["prompt"] = prompt
    if images:
        payload["images"] = images
    if thinking in {"enabled", "disabled"}:
        payload["thinking"] = thinking
    if temperature is not None:
        payload["temperature"] = float(temperature)
    if max_tokens is not None:
        payload["max_tokens"] = int(max_tokens)

    submit_resp = _submit_task("/ai/v1/toText", payload, "toText")
    if submit_resp.status_code >= 400:
        raise _gateway_error(f"Zhuque toText API {submit_resp.status_code}: {_redact_secrets(submit_resp.text)[:500]}")
    submit_data = submit_resp.json() or {}
    data = _submission_data(submit_data, "toText", task_code, client_request_id)
    status = int(data.get("status") or submit_data.get("status") or 0)
    result = data.get("result") or submit_data.get("result") or {}
    text = result.get("text") if isinstance(result, dict) else None
    if status == 2 and text:
        return parse_json_object(text)
    if status == 3:
        raise _raw_task_failure(submit_data, client_request_id=client_request_id)

    task_no = str(data.get("task_no") or submit_data.get("task_no") or "").strip()
    if not task_no:
        raise _gateway_error(f"Zhuque toText did not return task_no or text: {submit_data}")
    return _poll_task(task_no)


def call_raw_task(
    task_code: str,
    variables: dict,
    prompt: str = "",
    audios: list[str] | None = None,
    poll_timeout: int | None = None,
) -> dict:
    _check_config(task_code)
    zq = settings.zhuque
    client_request_id = f"funcut-{uuid.uuid4().hex}"
    payload = {
        "code": task_code,
        "system": zq.system,
        "client_request_id": client_request_id,
        "variables": variables,
    }
    if prompt:
        payload["prompt"] = prompt
    if audios:
        payload["audios"] = audios

    submit_resp = _submit_task("/ai/v1/toText", payload, "toText")
    if submit_resp.status_code >= 400:
        raise _gateway_error(f"Zhuque toText API {submit_resp.status_code}: {_redact_secrets(submit_resp.text)[:500]}")
    submit_data = submit_resp.json() or {}
    data = _submission_data(submit_data, "toText", task_code, client_request_id)
    status = int(data.get("status") or submit_data.get("status") or 0)
    result = data.get("result") or submit_data.get("result") or {}
    if status == 2:
        completed = dict(result) if isinstance(result, dict) else {"result": result}
        completed.setdefault("client_request_id", client_request_id)
        if data.get("task_no"):
            completed.setdefault("task_no", data["task_no"])
        return completed
    if status == 3:
        raise _raw_task_failure(submit_data, client_request_id=client_request_id)

    task_no = str(data.get("task_no") or submit_data.get("task_no") or "").strip()
    if not task_no:
        raise _gateway_error(f"Zhuque toText did not return task_no: {submit_data}")
    return _poll_raw_task(task_no, timeout=poll_timeout, client_request_id=client_request_id)


def call_audio_task(
    task_code: str,
    text: str,
    *,
    speed: str = "1.0",
    voice_id: str = "English_expressive_narrator",
    vol: str = "1.0",
    text_lang: str = "en",
    gender: str = "",
    emo_vec: str = "calm",
    pitch_rate: int = 0,
    output_audio_format: str = "mp3",
    extra_json: dict | None = None,
    parameter_schema: str = "legacy",
    on_task_accepted: Callable[[str, str], None] | None = None,
) -> dict:
    """Generate speech through Zhuque's audio gateway."""
    _check_config(task_code)
    if not text.strip():
        raise ValueError("朱雀 TTS 文本不能为空")
    if len(text) > 500:
        raise ValueError(f"朱雀 TTS 单次文本不得超过 500 字符，当前 {len(text)} 字符")

    zq = settings.zhuque
    payload = {
        "code": task_code,
        "system": zq.system,
        "client_request_id": f"funcut-tts-{uuid.uuid4().hex}",
        "text": text,
        "user_prompt": text,
        "variables": {"user_prompt": text},
        "extra_json": extra_json or {},
    }
    if parameter_schema == "qwen_audio_3":
        payload.update({
            # The current Zhuque Qwen task validates user_prompt even though
            # the public toAudio document only lists text. Supply task-layer
            # aliases with the same immutable synthesis text.
            "user_prompt": text,
            "variables": {"user_prompt": text},
            "speed": float(speed),
            "volume": int(float(vol)),
            "pitch": int(pitch_rate),
            "word_timestamp_enabled": False,
            "voice": voice_id,
        })
    else:
        payload.update({
            "speed": str(speed),
            "voice_id": voice_id,
            "vol": float(vol),
            "text_lang": text_lang,
            "emo_vec": emo_vec,
            "pitch_rate": int(pitch_rate),
            "output_audio_format": output_audio_format,
        })
        if gender in {"男", "女"}:
            payload["gender"] = gender

    submit_resp = _submit_task("/ai/v1/toAudio", payload, "toAudio")
    if submit_resp.status_code >= 400:
        raise _gateway_error(f"Zhuque toAudio API {submit_resp.status_code}: {_redact_secrets(submit_resp.text)[:500]}")

    submit_data = submit_resp.json() or {}
    data = _submission_data(submit_data, "toAudio", task_code, payload["client_request_id"])
    status = int(data.get("status") or submit_data.get("status") or 0)
    result = data.get("result") or submit_data.get("result") or {}
    if status == 2:
        completed = dict(result) if isinstance(result, dict) else {"result": result}
        task_no = str(data.get("task_no") or submit_data.get("task_no") or "").strip()
        completed.setdefault("client_request_id", payload["client_request_id"])
        if task_no:
            completed.setdefault("task_no", task_no)
            if on_task_accepted is not None:
                on_task_accepted(task_no, payload["client_request_id"])
        return completed
    if status == 3:
        raise _gateway_error(f"Zhuque audio task failed: {submit_data.get('msg') or data}")

    task_no = str(data.get("task_no") or submit_data.get("task_no") or "").strip()
    if not task_no:
        raise _gateway_error(f"Zhuque toAudio did not return audio result or task_no: {submit_data}")
    logger.info(
        "Zhuque toAudio accepted request_id=%s task_no=%s",
        _redact_secrets(payload["client_request_id"]), _redact_secrets(task_no),
    )
    if on_task_accepted is not None:
        on_task_accepted(task_no, payload["client_request_id"])
    result = _poll_raw_task(task_no)
    if isinstance(result, dict):
        result = dict(result)
        result.setdefault("task_no", task_no)
        result.setdefault("client_request_id", payload["client_request_id"])
    return result


def _poll_task(task_no: str) -> dict:
    zq = settings.zhuque
    deadline = time.time() + zq.timeout
    last_payload = {}
    while time.time() < deadline:
        resp = _recorded_post(
            f"{zq.base_url}/ai/v1/queryTask",
            json={"task_no": task_no},
            timeout=min(30, zq.timeout),
        )
        if resp.status_code >= 400:
            raise _gateway_error(f"Zhuque queryTask API {resp.status_code}: {_redact_secrets(resp.text)[:500]}")
        payload = resp.json() or {}
        last_payload = payload
        data = payload.get("data") or {}
        status = int(data.get("status") or payload.get("status") or 0)
        if status == 2:
            result = data.get("result") or {}
            text = result.get("text") if isinstance(result, dict) else None
            if not text:
                raise _gateway_error(f"Zhuque task succeeded but returned no text: {payload}")
            return parse_json_object(text)
        if status == 3:
            raise _raw_task_failure(payload, task_no=task_no)
        time.sleep(max(0.5, zq.poll_interval))
    raise _gateway_error(f"Zhuque task timed out: {task_no}, last={last_payload}")


def _poll_raw_task(
    task_no: str,
    timeout: int | None = None,
    client_request_id: str = "",
) -> dict:
    zq = settings.zhuque
    effective_timeout = timeout if timeout is not None else zq.timeout
    deadline = time.time() + effective_timeout
    last_payload = {}
    consecutive_transport_failures = 0
    while time.time() < deadline:
        remaining = max(1.0, deadline - time.time())
        try:
            resp = _recorded_post(
                f"{zq.base_url}/ai/v1/queryTask",
                headers={"Connection": "close"},
                json={"task_no": task_no},
                timeout=(10, min(20, remaining)),
            )
            consecutive_transport_failures = 0
        except (requests.Timeout, requests.ConnectionError) as exc:
            consecutive_transport_failures += 1
            logger.warning(
                "Zhuque task query transport failure task_no=%s attempt=%s/3: %s",
                _redact_secrets(task_no), consecutive_transport_failures, _redact_secrets(exc),
            )
            if consecutive_transport_failures >= 3:
                raise _gateway_error(
                    f"Zhuque task query connection failed after 3 attempts: {task_no}"
                ) from exc
            time.sleep(min(2.0 * consecutive_transport_failures, 5.0))
            continue
        if resp.status_code >= 400:
            raise _gateway_error(f"Zhuque queryTask API {resp.status_code}: {_redact_secrets(resp.text)[:500]}")
        payload = resp.json() or {}
        last_payload = payload
        data = payload.get("data") or {}
        status = int(data.get("status") or payload.get("status") or 0)
        if status == 2:
            result = data.get("result") or {}
            return result if isinstance(result, dict) else {"result": result}
        if status == 3:
            raise _raw_task_failure(
                payload,
                task_no=task_no,
                client_request_id=client_request_id,
            )
        time.sleep(max(0.5, zq.poll_interval))
    raise _gateway_error(f"Zhuque task timed out: {task_no}, last={last_payload}")


def process_audio(url: str, client_request_id: str, audio_type: int = 1, container: str = "wav") -> list[str]:
    _check_base_config()
    zq = settings.zhuque
    if not zq.system.strip() or not zq.auth_id.strip():
        raise ZhuqueConfigError("朱雀音频调用身份缺少: ZHUQUE_SYSTEM / ZHUQUE_AUTH_ID")
    payload = {
        # processAudio requires identity in the body as well as gateway headers.
        "system": zq.system,
        "operator_id": zq.auth_id,
        "service": "audio_process",
        "type": audio_type,
        "container": container,
        "url": url,
        "client_request_id": client_request_id,
        "region": 1,
    }
    resp = _recorded_post(
        f"{zq.base_url}/api/v1/processAudio",
        json=payload,
        timeout=zq.timeout,
    )
    if resp.status_code >= 400:
        raise _gateway_error(f"Zhuque processAudio API {resp.status_code}: {_redact_secrets(resp.text)[:500]}")
    submit_data = resp.json() or {}
    data = submit_data.get("data") or {}
    if int(submit_data.get("status_code") or 0) not in {0, 1}:
        raise _gateway_error(f"Zhuque processAudio failed: {submit_data}")
    status = int(data.get("status") or 0)
    if status == 2:
        result = data.get("result") or []
        if not isinstance(result, list) or not result:
            raise _gateway_error(f"Zhuque processAudio succeeded but returned no result: {submit_data}")
        return [str(item) for item in result]
    task_no = str(data.get("task_no") or "").strip()
    if not task_no:
        raise _gateway_error(f"Zhuque processAudio did not return task_no: {submit_data}")
    return _poll_audio_task(task_no)


def _poll_audio_task(task_no: str) -> list[str]:
    zq = settings.zhuque
    deadline = time.time() + zq.timeout
    last_payload = {}
    while time.time() < deadline:
        resp = _recorded_post(
            f"{zq.base_url}/ai/v1/queryTask",
            json={"task_no": task_no},
            timeout=min(30, zq.timeout),
        )
        if resp.status_code >= 400:
            raise _gateway_error(f"Zhuque queryTask API {resp.status_code}: {_redact_secrets(resp.text)[:500]}")
        payload = resp.json() or {}
        last_payload = payload
        status_code = int(payload.get("status_code") or 0)
        if status_code not in {0, 1}:
            raise _gateway_error(
                f"Zhuque audio task query failed: {payload.get('msg') or payload}"
            )
        data = payload.get("data") or {}
        status = int(data.get("status") or payload.get("status") or 0)
        if status == 2:
            result = data.get("result") or {}
            urls = []
            if isinstance(result, dict):
                raw = result.get("extra") or result.get("audios") or result.get("videos") or result.get("result")
                if isinstance(raw, list):
                    urls = raw
                elif isinstance(raw, str):
                    urls = [raw]
            elif isinstance(result, list):
                urls = result
            if not urls:
                raise _gateway_error(f"Zhuque audio task succeeded but returned no URL: {payload}")
            return [str(item) for item in urls]
        if status == 3:
            raise _gateway_error(f"Zhuque audio task failed: {payload.get('msg') or data}")
        time.sleep(max(0.5, zq.poll_interval))
    raise _gateway_error(f"Zhuque audio task timed out: {task_no}, last={last_payload}")
