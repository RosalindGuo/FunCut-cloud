"""阶段 3:人声分离(可选)—— 阿里云 IMS MusicDemix 提取各视频的人声轨。

当前 8001 测试版固定走阿里云 IMS。流程:提取音轨 mp3 → 上传 OSS
→ 提交 MusicDemix → 轮询 → 下载 vocals 轨到 work/vocals_{i}.mp3。
渲染阶段用"原片人声 + 用户 BGM"双轨混音,实现去原 BGM 留对白的效果。
"""
import os
import time
from pathlib import Path

import oss2
import requests
from alibabacloud_ice20201109.client import Client as IceClient
from alibabacloud_ice20201109 import models as ice_models
from alibabacloud_tea_openapi import models as openapi_models

from .. import ffmpeg_util, jobstore
from ..config import settings

API = "https://api.replicate.com/v1"
# cjwbw/demucs (HTDemucs v4) 的版本 ID;社区模型必须通过 /predictions + version 调用
DEMUCS_VERSION = "25a173108cff36ef9f80f854c162d01df9e6528be175794b81158fa03836d953"
POLL_TIMEOUT = 900.0
NETWORK_RETRIES = 4
ALIYUN_POLL_INTERVAL = 5.0


def _headers(extra: dict | None = None) -> dict:
    h = {"Authorization": f"Bearer {settings.replicate_api_token}"}
    if extra:
        h.update(extra)
    return h


def _raise_with_detail(resp: requests.Response) -> None:
    """HTTP 错误时抛出带 Replicate 具体原因(title/detail)的异常。"""
    if resp.status_code < 400:
        return
    try:
        data = resp.json()
        detail = " ".join(str(data[k]) for k in ("title", "detail") if data.get(k))
    except ValueError:
        detail = resp.text[:300]
    raise RuntimeError(f"Replicate API {resp.status_code}: {detail or '未知错误'}")


def _request_with_retry(method: str, url: str, **kwargs) -> requests.Response:
    """Retry transient network drops without creating duplicate predictions."""
    last_exc = None
    for attempt in range(NETWORK_RETRIES):
        try:
            return requests.request(method, url, **kwargs)
        except (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.SSLError,
        ) as exc:
            last_exc = exc
            time.sleep(min(2 ** attempt, 8))
    raise RuntimeError(f"Replicate 网络连接失败,已重试 {NETWORK_RETRIES} 次: {last_exc}")


def _upload_file(path: Path) -> str:
    """上传音频到 Replicate Files API,返回可作为模型输入的 URL。"""
    with open(path, "rb") as f:
        resp = requests.post(
            f"{API}/files", headers=_headers(),
            files={"content": (path.name, f, "audio/mpeg")}, timeout=300,
        )
    _raise_with_detail(resp)
    url = ((resp.json().get("urls") or {}).get("get") or "").strip()
    if not url:
        raise RuntimeError("Replicate 文件上传未返回 URL")
    return url


def _run_demucs(audio_url: str) -> str:
    """创建 vocals 分离任务并轮询,返回人声轨下载 URL。"""
    resp = requests.post(
        f"{API}/predictions", headers=_headers({"Content-Type": "application/json"}),
        json={
            "version": DEMUCS_VERSION,
            "input": {
                "audio": audio_url,
                "stem": "vocals",
                "model_name": "htdemucs",
                "output_format": "mp3",
                "mp3_bitrate": 192,
            },
        },
        timeout=60,
    )
    _raise_with_detail(resp)
    pred = resp.json()
    pred_url = (pred.get("urls") or {}).get("get") or f"{API}/predictions/{pred['id']}"

    deadline = time.time() + POLL_TIMEOUT
    status = pred.get("status", "starting")
    while time.time() < deadline:
        if status == "succeeded":
            vocals = (pred.get("output") or {}).get("vocals")
            if not vocals:
                raise RuntimeError("分离结果缺少 vocals 轨")
            return vocals
        if status in ("failed", "canceled"):
            raise RuntimeError(f"Replicate 任务失败: {pred.get('error') or status}")
        time.sleep(3.0)
        resp = _request_with_retry("GET", pred_url, headers=_headers(), timeout=30)
        _raise_with_detail(resp)
        pred = resp.json()
        status = pred.get("status", "")
    raise RuntimeError(f"人声分离超时,最后状态: {status}")


def _aliyun_env(name: str) -> str:
    config_values = {
        "ALIYUN_ACCESS_KEY_ID": settings.aliyun_ims.access_key_id,
        "ALIYUN_ACCESS_KEY_SECRET": settings.aliyun_ims.access_key_secret,
        "ALIYUN_OSS_BUCKET": settings.aliyun_ims.oss_bucket,
        "ALIYUN_REGION": settings.aliyun_ims.region,
    }
    value = (os.environ.get(name) or config_values.get(name, "")).strip()
    if not value:
        raise RuntimeError(f"未配置阿里云 IMS 人声分离参数: {name}")
    return value


def _aliyun_client() -> IceClient:
    region = _aliyun_env("ALIYUN_REGION")
    return IceClient(openapi_models.Config(
        access_key_id=_aliyun_env("ALIYUN_ACCESS_KEY_ID"),
        access_key_secret=_aliyun_env("ALIYUN_ACCESS_KEY_SECRET"),
        region_id=region,
        endpoint=f"ice.{region}.aliyuncs.com",
    ))


def _aliyun_bucket() -> tuple[oss2.Bucket, str, str]:
    access_key_id = _aliyun_env("ALIYUN_ACCESS_KEY_ID")
    access_key_secret = _aliyun_env("ALIYUN_ACCESS_KEY_SECRET")
    bucket_name = _aliyun_env("ALIYUN_OSS_BUCKET")
    region = _aliyun_env("ALIYUN_REGION")
    auth = oss2.Auth(access_key_id, access_key_secret)
    bucket = oss2.Bucket(auth, f"https://oss-{region}.aliyuncs.com", bucket_name)
    return bucket, bucket_name, region


def _run_aliyun_music_demix(src_audio: Path, dst: Path, job_id: str, index: int) -> None:
    bucket, bucket_name, _region = _aliyun_bucket()
    client = _aliyun_client()
    ts = int(time.time())
    prefix = f"clipflow-demix/{job_id}/{index}-{ts}"
    input_key = f"{prefix}/input.mp3"
    output_pattern = f"oss://{bucket_name}/{prefix}/output-{{resultType}}.mp3"
    bucket.put_object_from_file(input_key, str(src_audio))

    resp = client.submit_iproduction_job(ice_models.SubmitIProductionJobRequest(
        name=f"clipflow-demix-{job_id}-{index}",
        function_name="MusicDemix",
        input=ice_models.SubmitIProductionJobRequestInput(
            type="OSS",
            media=f"oss://{bucket_name}/{input_key}",
        ),
        output=ice_models.SubmitIProductionJobRequestOutput(
            type="OSS",
            media=output_pattern,
        ),
    ))
    demix_job_id = resp.body.job_id

    deadline = time.time() + POLL_TIMEOUT
    status = ""
    while time.time() < deadline:
        result = client.query_iproduction_job(
            ice_models.QueryIProductionJobRequest(job_id=demix_job_id)
        )
        status = str(result.body.status or "")
        if status.lower() in {"success", "succeeded", "finished"}:
            files = list(result.body.output_files or [])
            vocals_key = next((f for f in files if "vocals" in str(f).lower()), "")
            if not vocals_key:
                raise RuntimeError(f"阿里云人声分离成功但缺少 vocals 输出: {files}")
            bucket.get_object_to_file(vocals_key, str(dst))
            return
        if status.lower() in {"failed", "fail", "canceled"}:
            raise RuntimeError(f"阿里云人声分离任务失败: {result.body.result or status}")
        time.sleep(ALIYUN_POLL_INTERVAL)
    raise RuntimeError(f"阿里云人声分离超时,最后状态: {status}")


def run(job: dict, jdir: Path) -> None:
    work = jdir / "work"
    vocals_map = {}
    with_audio = [(i, m) for i, m in enumerate(job["media"]) if m["has_audio"]]
    for n, (i, media) in enumerate(with_audio):
        job["stages"]["separate"]["message"] = f"阿里云 IMS 分离视频 {n + 1}/{len(with_audio)} 的人声"
        job["stages"]["separate"]["progress"] = int(n / max(len(with_audio), 1) * 100)
        jobstore.save(job)

        src_mp3 = work / f"sep_src_{i}.mp3"
        ffmpeg_util.run(["-i", str(jdir / media["path"]), "-vn", "-ar", "44100",
                         "-ac", "2", "-c:a", "libmp3lame", "-b:a", "128k", str(src_mp3)],
                        desc="提取分离用音轨")
        dst = work / f"vocals_{i}.mp3"
        jobstore.add_usage(job, "aliyun_demix_audio_seconds", float(media.get("duration") or 0))
        jobstore.add_usage(job, "aliyun_demix_requests", 1)
        _run_aliyun_music_demix(src_mp3, dst, job["id"], i)
        vocals_map[str(i)] = f"work/{dst.name}"

    if not vocals_map:
        job["stages"]["separate"]["message"] = "所有视频均无音轨,跳过"
    job["artifacts"]["vocals"] = vocals_map
    job["artifacts"]["vocal_separation_provider"] = "aliyun"
