"""阶段 3:人声分离(可选)—— 阿里云 IMS MusicDemix 提取各视频的人声轨。

当前 8001 测试版固定走阿里云 IMS。流程:提取音轨 mp3 → 上传 OSS
→ 提交 MusicDemix → 轮询 → 下载 vocals 轨到 work/vocals_{i}.mp3。
渲染阶段用"原片人声 + 用户 BGM"双轨混音,实现去原 BGM 留对白的效果。
"""
import os
import time
from pathlib import Path

import oss2
from alibabacloud_ice20201109.client import Client as IceClient
from alibabacloud_ice20201109 import models as ice_models
from alibabacloud_tea_openapi import models as openapi_models

from .. import ffmpeg_util, jobstore
from ..config import settings

POLL_TIMEOUT = 900.0
ALIYUN_POLL_INTERVAL = 5.0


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


def _oss_object_key(value: str, bucket_name: str) -> str:
    prefix = f"oss://{bucket_name}/"
    return value[len(prefix):] if value.startswith(prefix) else value


def _cleanup_oss_prefix(bucket: oss2.Bucket, prefix: str) -> None:
    try:
        keys = [obj.key for obj in oss2.ObjectIterator(bucket, prefix=prefix)]
        for start in range(0, len(keys), 1000):
            bucket.batch_delete_objects(keys[start:start + 1000])
    except Exception:
        pass


def _run_aliyun_music_demix(src_audio: Path, dst: Path, job_id: str, index: int) -> None:
    bucket, bucket_name, _region = _aliyun_bucket()
    client = _aliyun_client()
    ts = int(time.time())
    prefix = f"clipflow-demix/{job_id}/{index}-{ts}"
    input_key = f"{prefix}/input.mp3"
    output_pattern = f"oss://{bucket_name}/{prefix}/output-{{resultType}}.mp3"
    try:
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
                bucket.get_object_to_file(_oss_object_key(str(vocals_key), bucket_name), str(dst))
                return
            if status.lower() in {"failed", "fail", "canceled"}:
                raise RuntimeError(f"阿里云人声分离任务失败: {result.body.result or status}")
            time.sleep(ALIYUN_POLL_INTERVAL)
        raise RuntimeError(f"阿里云人声分离超时,最后状态: {status}")
    finally:
        _cleanup_oss_prefix(bucket, f"{prefix}/")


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
