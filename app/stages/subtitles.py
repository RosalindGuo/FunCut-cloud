"""阶段 5:字幕识别(可选)—— 阿里云百炼 fun-asr 转写各视频音轨为 SRT。

实现阿里云百炼(DashScope)录音文件转写 API,参考官方文档:
https://help.aliyun.com/zh/model-studio/
流程:getPolicy 获取临时 OSS 上传凭证 → 上传音频 → 提交异步转写任务 → 轮询 → 结果转 SRT
注意:混剪后时间轴已变,SRT 仅作为源视频的字幕产物提供下载,不烧录进成品。
"""
import time
import uuid
from pathlib import Path

import requests

from .. import ffmpeg_util
from ..config import settings
from . import zhuque_client

HTTP = requests.Session()
HTTP.trust_env = False

BASE = "https://dashscope.aliyuncs.com"
UPLOAD_POLICY_URL = f"{BASE}/api/v1/uploads"
TRANSCRIPTION_URL = f"{BASE}/api/v1/services/audio/asr/transcription"
TASK_URL = f"{BASE}/api/v1/tasks/{{task_id}}"
MODEL = "fun-asr"
FAILED_STATUSES = {"FAILED", "CANCELED", "UNKNOWN"}
ASR_RETRY_DELAYS = (10, 30)


def _headers(extra: dict | None = None) -> dict:
    h = {"Authorization": f"Bearer {settings.dashscope_api_key}"}
    if extra:
        h.update(extra)
    return h


def _get_policy() -> dict:
    resp = HTTP.get(UPLOAD_POLICY_URL, params={"action": "getPolicy", "model": MODEL},
                    headers=_headers(), timeout=30)
    resp.raise_for_status()
    data = (resp.json() or {}).get("data") or {}
    for field in ("upload_host", "upload_dir", "policy", "signature", "oss_access_key_id"):
        if not data.get(field):
            raise RuntimeError(f"上传凭证缺少字段 {field},请检查百炼 API Key")
    return data


def _upload(policy: dict, local: Path) -> str:
    key = f"{policy['upload_dir'].rstrip('/')}/{local.name}"
    form = {
        "OSSAccessKeyId": policy["oss_access_key_id"],
        "policy": policy["policy"],
        "Signature": policy["signature"],
        "key": key,
        "x-oss-object-acl": policy.get("x_oss_object_acl") or "private",
        "x-oss-forbid-overwrite": policy.get("x_oss_forbid_overwrite") or "true",
        "success_action_status": "200",
    }
    with open(local, "rb") as f:
        resp = HTTP.post(policy["upload_host"], data=form,
                         files={"file": (local.name, f)}, timeout=120)
    resp.raise_for_status()
    return f"oss://{key}"


def _submit(oss_url: str) -> str:
    resp = HTTP.post(
        TRANSCRIPTION_URL,
        headers=_headers({"X-DashScope-Async": "enable",
                          "X-DashScope-OssResourceResolve": "enable"}),
        json={"model": MODEL, "input": {"file_urls": [oss_url]}, "parameters": {}},
        timeout=30,
    )
    resp.raise_for_status()
    task_id = ((resp.json().get("output") or {}).get("task_id") or "").strip()
    if not task_id:
        raise RuntimeError("提交转写任务失败:未返回 task_id")
    return task_id


def _poll(task_id: str, timeout: float = 600.0) -> dict:
    deadline = time.time() + timeout
    status = "PENDING"
    while time.time() < deadline:
        resp = HTTP.post(TASK_URL.format(task_id=task_id), headers=_headers(), timeout=30)
        resp.raise_for_status()
        output = resp.json().get("output") or {}
        status = str(output.get("task_status") or "").upper()
        if status == "SUCCEEDED":
            results = output.get("results") or []
            if not results:
                raise RuntimeError("转写成功但未返回结果")
            return results[0]
        if status in FAILED_STATUSES:
            raise RuntimeError(f"转写任务失败: {status}")
        time.sleep(2.0)
    raise RuntimeError(f"转写超时,最后状态: {status}")


def _ms_to_srt(ms: float) -> str:
    total = max(0, int(round(ms)))
    h, total = divmod(total, 3_600_000)
    m, total = divmod(total, 60_000)
    s, ms_ = divmod(total, 1_000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms_:03d}"


def _result_to_srt(result_json: dict) -> str:
    transcripts = result_json.get("transcripts")
    if transcripts is None and "sentences" in result_json:
        transcripts = [{"sentences": result_json.get("sentences") or []}]
    blocks, idx = [], 1
    for tr in transcripts or []:
        for sent in tr.get("sentences") or []:
            text = str(sent.get("text") or "").strip()
            begin, end = sent.get("begin_time"), sent.get("end_time")
            if not text or begin is None or end is None:
                continue
            blocks.append(f"{idx}\n{_ms_to_srt(float(begin))} --> {_ms_to_srt(float(end))}\n{text}\n")
            idx += 1
    if not blocks:
        raise RuntimeError("转写结果为空")
    return "\n".join(blocks)


def _use_funasr_server() -> bool:
    return settings.asr.provider == "funasr_server" and bool(settings.asr.base_url)


def _use_zhuque_asr() -> bool:
    return (
        settings.asr.provider == "zhuque"
        and zhuque_client.configured(settings.zhuque.asr_task_code)
    )


def _zhuque_result_to_srt(result: dict) -> str:
    srt_text = str(result.get("srt_text") or "").strip()
    if srt_text:
        return srt_text + "\n"

    blocks = []
    for index, item in enumerate(result.get("result") or [], start=1):
        text = str(item.get("content") or item.get("text") or "").strip()
        start = str(item.get("start_time") or "").strip()
        end = str(item.get("end_time") or "").strip()
        if text and start and end:
            blocks.append(f"{index}\n{start} --> {end}\n{text}\n")
    if not blocks:
        raise RuntimeError(f"朱雀 ASR 未返回字幕内容: {str(result)[:500]}")
    return "\n".join(blocks)


def _transcribe_zhuque(local_audio: Path) -> str:
    # Zhuque file transcription requires a reachable URL. Reuse the configured
    # temporary OSS bucket and remove the object after the asynchronous task ends.
    from .safety_audit import _bucket

    bucket = _bucket()
    key = f"clipflow-asr/{uuid.uuid4().hex}/{local_audio.name}"
    try:
        bucket.put_object_from_file(key, str(local_audio))
        lifetime = max(settings.asr.timeout, settings.zhuque.timeout) + 600
        audio_url = bucket.sign_url("GET", key, lifetime)
        result = zhuque_client.call_raw_task(
            settings.zhuque.asr_task_code,
            {},
            prompt="Transcribe the supplied audio faithfully in its original language.",
            audios=[audio_url],
            poll_timeout=settings.asr.timeout,
        )
        return _zhuque_result_to_srt(result)
    finally:
        try:
            bucket.delete_object(key)
        except Exception:
            pass


def _transcribe_funasr_server(local_audio: Path) -> str:
    url = f"{settings.asr.base_url}/transcribe"
    with open(local_audio, "rb") as fh:
        resp = HTTP.post(
            url,
            files={"file": (local_audio.name, fh, "audio/mp4")},
            timeout=settings.asr.timeout,
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"FunASR 服务 {resp.status_code}: {resp.text[:300]}")
    data = resp.json() or {}
    srt_text = str(data.get("srt") or "").strip()
    if not srt_text:
        raise RuntimeError(f"FunASR 服务未返回字幕内容: {str(data)[:300]}")
    return srt_text


def _is_retryable_error(exc: Exception) -> bool:
    if isinstance(exc, (
        requests.Timeout,
        requests.ConnectionError,
        requests.exceptions.ChunkedEncodingError,
    )):
        return True
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else 0
        return status in {408, 425, 429, 500, 502, 503, 504}
    text = str(exc).lower()
    retry_markers = (
        "connection reset",
        "connection aborted",
        "remote end closed",
        "temporarily unavailable",
        "timed out",
        "timeout",
        "read operation timed out",
        "转写超时",
    )
    return any(marker in text for marker in retry_markers)


def _transcribe_with_retry(job: dict, local_audio: Path, video_index: int, total: int) -> str:
    from .. import jobstore

    srt_file = local_audio.with_name(f"subtitle_{video_index}.srt")
    if srt_file.exists() and srt_file.stat().st_size > 0:
        job["stages"]["subtitles"]["message"] = f"字幕识别已复用缓存 {video_index + 1}/{total}"
        jobstore.save(job)
        return f"work/{srt_file.name}"

    attempts = len(ASR_RETRY_DELAYS) + 1
    last_error: Exception | None = None
    for attempt in range(attempts):
        if attempt:
            delay = ASR_RETRY_DELAYS[attempt - 1]
            job["stages"]["subtitles"]["message"] = (
                f"字幕识别服务波动，正在自动重试 {attempt}/{attempts - 1}"
            )
            jobstore.save(job)
            time.sleep(delay)
        try:
            job["stages"]["subtitles"]["message"] = (
                f"识别字幕 {video_index + 1}/{total}"
                if attempt == 0 else f"重新识别字幕 {video_index + 1}/{total}"
            )
            jobstore.save(job)
            if _use_zhuque_asr():
                srt_text = _transcribe_zhuque(local_audio)
            elif _use_funasr_server():
                srt_text = _transcribe_funasr_server(local_audio)
            else:
                oss_url = _upload(_get_policy(), local_audio)
                result = _poll(_submit(oss_url))
                url = result.get("transcription_url")
                if not url:
                    raise RuntimeError("转写结果缺少 transcription_url")
                resp = HTTP.get(url, timeout=60)
                resp.raise_for_status()
                srt_text = _result_to_srt(resp.json())
            srt_file.write_text(srt_text, encoding="utf-8")
            return f"work/{srt_file.name}"
        except Exception as exc:
            last_error = exc
            if attempt >= attempts - 1 or not _is_retryable_error(exc):
                break
    raise RuntimeError(f"字幕识别多次尝试仍失败: {last_error}")


def run(job: dict, jdir: Path) -> None:
    work = jdir / "work"
    srt_map = {}
    total = len(job["media"])
    for i, media in enumerate(job["media"]):
        if not media["has_audio"]:
            continue
        job["stages"]["subtitles"]["message"] = f"准备识别字幕 {i + 1}/{total}"
        job["stages"]["subtitles"]["progress"] = int(i / total * 100)
        from .. import jobstore
        jobstore.save(job)

        # 压缩上传体积:16kHz 单声道 m4a
        m4a = work / f"asr_{i}.m4a"
        ffmpeg_util.run(["-i", str(jdir / media["path"]), "-vn", "-ac", "1",
                         "-ar", "16000", "-c:a", "aac", "-b:a", "48k", str(m4a)],
                        desc="提取转写音频")
        usage_prefix = (
            "zhuque_asr" if _use_zhuque_asr()
            else "funasr_server" if _use_funasr_server()
            else "aliyun_asr"
        )
        jobstore.add_usage(job, f"{usage_prefix}_audio_seconds", float(media.get("duration") or 0))
        jobstore.add_usage(job, f"{usage_prefix}_requests", 1)
        srt_map[str(i)] = _transcribe_with_retry(job, m4a, i, total)
    job["artifacts"]["subtitles"] = srt_map
