"""Client for the company Zhuque AI gateway."""
import logging
import json
import time
import uuid
from collections.abc import Callable

import requests

from ..config import settings
from .. import call_records
from .llm_json import parse_json_object


# The app may be started from a shell that has proxy variables injected by a
# desktop tool. Company gateway traffic must use the machine's direct network.
HTTP = requests.Session()
HTTP.trust_env = False
logger = logging.getLogger("clipflow.zhuque")


def _recorded_post(url, **kwargs):
    validate_identity()
    payload = kwargs.get("json") or {}
    if "system" in payload and payload["system"] != "phoenix":
        raise ZhuqueConfigError("朱雀调用 system 必须与本项目任务归属 phoenix 一致")
    # All gateway endpoints, including queryTask, carry the same identity.
    kwargs["headers"] = {**kwargs.get("headers", {}), **_headers()}
    return call_records.post(HTTP, url, **kwargs)


class ZhuqueConfigError(RuntimeError):
    pass


def _raw_task_failure(payload: dict, *, task_no: str = "", client_request_id: str = "") -> RuntimeError:
    data = payload.get("data") or {}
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
    return RuntimeError(
        "Zhuque task failed: status=3, "
        f"msg={detail}, task_no={resolved_task_no}, "
        f"client_request_id={client_request_id or '-'}, request_id={trace}"
    )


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
                headers=_headers(),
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
                label, client_request_id, attempt, attempts, elapsed, exc,
            )
            if attempt >= attempts:
                raise RuntimeError(
                    f"Zhuque {label} submission timed out after {attempts} attempt(s); "
                    f"client_request_id={client_request_id}; elapsed={elapsed:.1f}s"
                ) from exc
            time.sleep(min(2.0, float(zq.poll_interval)))

    raise RuntimeError(f"Zhuque {label} submission failed; client_request_id={client_request_id}")


def configured(task_code: str) -> bool:
    zq = settings.zhuque
    return bool(zq.enabled and zq.base_url and zq.stream_id and task_code)


def validate_identity() -> None:
    """FunCut's current gateway contract; MQ routing names are not API identity."""
    zq = settings.zhuque
    if zq.system != "phoenix" or zq.system_id != "phoenix":
        raise ZhuqueConfigError(
            "朱雀系统配置不一致：本项目 ZHUQUE_SYSTEM 和 ZHUQUE_SYSTEM_ID 必须为 phoenix；"
            "不要使用 MQ routingKey 中的业务标识替代")
    missing = [name for name, value in (("ZHUQUE_STREAM_ID", zq.stream_id),
                                       ("ZHUQUE_AUTH_ID", zq.auth_id))
               if not str(value or "").strip()]
    if missing:
        raise ZhuqueConfigError("朱雀调用身份缺少: " + ", ".join(missing))


def _headers(include_gateway_auth: bool = True) -> dict:
    # Retain the legacy argument for diagnostic scripts, but never omit identity.
    validate_identity()
    return {"Content-Type": "application/json",
            "x-system-id": settings.zhuque.system_id,
            "x-stream-id": settings.zhuque.stream_id,
            "auth-id": settings.zhuque.auth_id}


def _check_config(task_code: str) -> None:
    validate_identity()
    zq = settings.zhuque
    missing = []
    if not zq.base_url:
        missing.append("ZHUQUE_BASE_URL")
    if not zq.stream_id:
        missing.append("ZHUQUE_STREAM_ID")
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
    if not zq.stream_id:
        missing.append("ZHUQUE_STREAM_ID")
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
        raise RuntimeError(f"Zhuque toText API {submit_resp.status_code}: {submit_resp.text[:500]}")
    submit_data = submit_resp.json() or {}
    data = submit_data.get("data") or {}
    status = int(data.get("status") or submit_data.get("status") or 0)
    result = data.get("result") or submit_data.get("result") or {}
    text = result.get("text") if isinstance(result, dict) else None
    if status == 2 and text:
        return parse_json_object(text)
    if status == 3:
        raise _raw_task_failure(submit_data, client_request_id=client_request_id)

    task_no = str(data.get("task_no") or submit_data.get("task_no") or "").strip()
    if not task_no:
        raise RuntimeError(f"Zhuque toText did not return task_no or text: {submit_data}")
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
        raise RuntimeError(f"Zhuque toText API {submit_resp.status_code}: {submit_resp.text[:500]}")
    submit_data = submit_resp.json() or {}
    data = submit_data.get("data") or {}
    status = int(data.get("status") or submit_data.get("status") or 0)
    result = data.get("result") or submit_data.get("result") or {}
    if status == 2:
        return result if isinstance(result, dict) else {"result": result}
    if status == 3:
        raise _raw_task_failure(submit_data, client_request_id=client_request_id)

    task_no = str(data.get("task_no") or submit_data.get("task_no") or "").strip()
    if not task_no:
        raise RuntimeError(f"Zhuque toText did not return task_no: {submit_data}")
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
            "vol": str(vol),
            "text_lang": text_lang,
            "emo_vec": emo_vec,
            "pitch_rate": int(pitch_rate),
            "output_audio_format": output_audio_format,
        })
        if gender in {"男", "女"}:
            payload["gender"] = gender

    submit_resp = _submit_task("/ai/v1/toAudio", payload, "toAudio")
    if submit_resp.status_code >= 400:
        raise RuntimeError(f"Zhuque toAudio API {submit_resp.status_code}: {submit_resp.text[:500]}")

    submit_data = submit_resp.json() or {}
    if int(submit_data.get("status_code") or 0) not in {0, 1}:
        raise RuntimeError(f"Zhuque toAudio failed: {submit_data.get('msg') or submit_data}")
    data = submit_data.get("data") or {}
    status = int(data.get("status") or submit_data.get("status") or 0)
    result = data.get("result") or submit_data.get("result") or {}
    if status == 2:
        return result if isinstance(result, dict) else {"result": result}
    if status == 3:
        raise RuntimeError(f"Zhuque audio task failed: {submit_data.get('msg') or data}")

    task_no = str(data.get("task_no") or submit_data.get("task_no") or "").strip()
    if not task_no:
        raise RuntimeError(f"Zhuque toAudio did not return audio result or task_no: {submit_data}")
    logger.info(
        "Zhuque toAudio accepted request_id=%s task_no=%s",
        payload["client_request_id"], task_no,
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
            headers=_headers(),
            json={"task_no": task_no},
            timeout=min(30, zq.timeout),
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Zhuque queryTask API {resp.status_code}: {resp.text[:500]}")
        payload = resp.json() or {}
        last_payload = payload
        data = payload.get("data") or {}
        status = int(data.get("status") or payload.get("status") or 0)
        if status == 2:
            result = data.get("result") or {}
            text = result.get("text") if isinstance(result, dict) else None
            if not text:
                raise RuntimeError(f"Zhuque task succeeded but returned no text: {payload}")
            return parse_json_object(text)
        if status == 3:
            raise _raw_task_failure(payload, task_no=task_no)
        time.sleep(max(0.5, zq.poll_interval))
    raise RuntimeError(f"Zhuque task timed out: {task_no}, last={last_payload}")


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
                headers={**_headers(), "Connection": "close"},
                json={"task_no": task_no},
                timeout=(10, min(20, remaining)),
            )
            consecutive_transport_failures = 0
        except (requests.Timeout, requests.ConnectionError) as exc:
            consecutive_transport_failures += 1
            logger.warning(
                "Zhuque task query transport failure task_no=%s attempt=%s/3: %s",
                task_no, consecutive_transport_failures, exc,
            )
            if consecutive_transport_failures >= 3:
                raise RuntimeError(
                    f"Zhuque task query connection failed after 3 attempts: {task_no}"
                ) from exc
            time.sleep(min(2.0 * consecutive_transport_failures, 5.0))
            continue
        if resp.status_code >= 400:
            raise RuntimeError(f"Zhuque queryTask API {resp.status_code}: {resp.text[:500]}")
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
    raise RuntimeError(f"Zhuque task timed out: {task_no}, last={last_payload}")


def process_audio(url: str, client_request_id: str, audio_type: int = 1, container: str = "wav") -> list[str]:
    _check_base_config()
    zq = settings.zhuque
    if not zq.system.strip() or not zq.auth_id.strip():
        raise ZhuqueConfigError("朱雀音频调用身份缺少: ZHUQUE_SYSTEM / ZHUQUE_AUTH_ID")
    payload = {
        # processAudio requires identity in the body as well as gateway headers.
        "system": zq.system,
        "operator": "FunCut",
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
        headers=_headers(),
        json=payload,
        timeout=zq.timeout,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Zhuque processAudio API {resp.status_code}: {resp.text[:500]}")
    submit_data = resp.json() or {}
    data = submit_data.get("data") or {}
    if int(submit_data.get("status_code") or 0) not in {0, 1}:
        raise RuntimeError(f"Zhuque processAudio failed: {submit_data}")
    status = int(data.get("status") or 0)
    if status == 2:
        result = data.get("result") or []
        if not isinstance(result, list) or not result:
            raise RuntimeError(f"Zhuque processAudio succeeded but returned no result: {submit_data}")
        return [str(item) for item in result]
    task_no = str(data.get("task_no") or "").strip()
    if not task_no:
        raise RuntimeError(f"Zhuque processAudio did not return task_no: {submit_data}")
    return _poll_audio_task(task_no)


def _poll_audio_task(task_no: str) -> list[str]:
    zq = settings.zhuque
    deadline = time.time() + zq.timeout
    last_payload = {}
    while time.time() < deadline:
        resp = _recorded_post(
            f"{zq.base_url}/ai/v1/queryTask",
            headers=_headers(),
            json={"task_no": task_no},
            timeout=min(30, zq.timeout),
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Zhuque queryTask API {resp.status_code}: {resp.text[:500]}")
        payload = resp.json() or {}
        last_payload = payload
        status_code = int(payload.get("status_code") or 0)
        if status_code not in {0, 1}:
            raise RuntimeError(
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
                raise RuntimeError(f"Zhuque audio task succeeded but returned no URL: {payload}")
            return [str(item) for item in urls]
        if status == 3:
            raise RuntimeError(f"Zhuque audio task failed: {payload.get('msg') or data}")
        time.sleep(max(0.5, zq.poll_interval))
    raise RuntimeError(f"Zhuque audio task timed out: {task_no}, last={last_payload}")
