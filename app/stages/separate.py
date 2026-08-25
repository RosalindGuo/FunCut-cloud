"""Optional vocal separation stage.

The default provider is Aliyun IMS MusicDemix. In the 8001 test build we can
switch to the company Zhuque audio gateway with zhuque.audio_process_enabled.
"""
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import oss2
import requests
from alibabacloud_ice20201109.client import Client as IceClient
from alibabacloud_ice20201109 import models as ice_models
from alibabacloud_tea_openapi import models as openapi_models

from .. import ffmpeg_util, jobstore
from ..config import settings
from . import zhuque_client

POLL_TIMEOUT = 900.0
ALIYUN_POLL_INTERVAL = 5.0
MAX_DEMIX_WORKERS = 2
HTTP = requests.Session()
HTTP.trust_env = False


def _aliyun_env(name: str) -> str:
    config_values = {
        "ALIYUN_ACCESS_KEY_ID": settings.aliyun_ims.access_key_id,
        "ALIYUN_ACCESS_KEY_SECRET": settings.aliyun_ims.access_key_secret,
        "ALIYUN_OSS_BUCKET": settings.aliyun_ims.oss_bucket,
        "ALIYUN_REGION": settings.aliyun_ims.region,
    }
    value = (os.environ.get(name) or config_values.get(name, "")).strip()
    if not value:
        raise RuntimeError(f"Aliyun vocal separation parameter is missing: {name}")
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
    session = oss2.Session()
    session.session.trust_env = False
    bucket = oss2.Bucket(
        auth,
        f"https://oss-{region}.aliyuncs.com",
        bucket_name,
        session=session,
    )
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
                    raise RuntimeError(f"Aliyun demix succeeded but returned no vocals output: {files}")
                bucket.get_object_to_file(_oss_object_key(str(vocals_key), bucket_name), str(dst))
                return
            if status.lower() in {"failed", "fail", "canceled"}:
                raise RuntimeError(f"Aliyun demix task failed: {result.body.result or status}")
            time.sleep(ALIYUN_POLL_INTERVAL)
        raise RuntimeError(f"Aliyun demix timed out, last status: {status}")
    finally:
        _cleanup_oss_prefix(bucket, f"{prefix}/")


def _run_zhuque_audio_process(src_audio: Path, dst: Path, job_id: str, index: int) -> None:
    bucket, _bucket_name, _region = _aliyun_bucket()
    ts = int(time.time())
    prefix = f"clipflow-zhuque-audio/{job_id}/{index}-{ts}"
    input_key = f"{prefix}/input{src_audio.suffix.lower()}"
    try:
        bucket.put_object_from_file(input_key, str(src_audio))
        signed_url = bucket.sign_url("GET", input_key, settings.zhuque.timeout + 600)
        result_urls = zhuque_client.process_audio(
            signed_url,
            client_request_id=f"funcut-audio-{job_id}-{index}-{ts}",
            audio_type=1,
            container="wav",
        )
        result_url = result_urls[0]
        with HTTP.get(result_url, stream=True, timeout=min(120, settings.zhuque.timeout)) as resp:
            if resp.status_code >= 400:
                raise RuntimeError(f"Zhuque audio result download failed {resp.status_code}: {resp.text[:300]}")
            with dst.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=1024 * 512):
                    if chunk:
                        fh.write(chunk)
        if not dst.exists() or dst.stat().st_size <= 0:
            raise RuntimeError("Zhuque audio result is empty")
    finally:
        _cleanup_oss_prefix(bucket, f"{prefix}/")


def _use_zhuque_audio_process() -> bool:
    zq = settings.zhuque
    return bool(zq.enabled and zq.audio_process_enabled and zq.base_url and zq.stream_id)


def run(job: dict, jdir: Path) -> None:
    work = jdir / "work"
    vocals_map = {}
    with_audio = [(i, m) for i, m in enumerate(job["media"]) if m["has_audio"]]
    use_zhuque = _use_zhuque_audio_process()
    provider = "zhuque" if use_zhuque else "aliyun"

    def process_one(i: int, media: dict) -> tuple[str, str]:
        if use_zhuque:
            # Match the MP3 input format used by the last verified successful
            # Zhuque separation run and keep uploads compact for long sources.
            src_audio = work / f"sep_src_{i}.mp3"
            ffmpeg_util.run([
                "-i", str(jdir / media["path"]), "-vn", "-ar", "44100", "-ac", "2",
                "-c:a", "libmp3lame", "-b:a", "128k", str(src_audio),
            ], desc="extract audio for Zhuque vocal separation")
            dst = work / f"vocals_{i}.wav"
            _run_zhuque_audio_process(src_audio, dst, job["id"], i)
        else:
            src_audio = work / f"sep_src_{i}.mp3"
            ffmpeg_util.run([
                "-i", str(jdir / media["path"]), "-vn", "-ar", "44100", "-ac", "2",
                "-c:a", "libmp3lame", "-b:a", "128k", str(src_audio),
            ], desc="extract audio for vocal separation")
            dst = work / f"vocals_{i}.mp3"
            _run_aliyun_music_demix(src_audio, dst, job["id"], i)
        return str(i), f"work/{dst.name}"

    total = len(with_audio)
    if total:
        seconds_key = "zhuque_audio_process_seconds" if use_zhuque else "aliyun_demix_audio_seconds"
        requests_key = "zhuque_audio_process_requests" if use_zhuque else "aliyun_demix_requests"
        for _i, media in with_audio:
            jobstore.add_usage(job, seconds_key, float(media.get("duration") or 0))
            jobstore.add_usage(job, requests_key, 1)
        # Zhuque processAudio can return crossed results when multiple audio
        # jobs are submitted in parallel. Keep it serial until the gateway side
        # confirms concurrent calls are isolated by client_request_id.
        workers = 1 if use_zhuque else min(MAX_DEMIX_WORKERS, total)
        job["stages"]["separate"]["message"] = f"{provider} vocal separation running, max {workers} parallel"
        job["stages"]["separate"]["progress"] = 0
        jobstore.save(job)
        completed = 0
        pool = ThreadPoolExecutor(max_workers=workers)
        failed = False
        try:
            futures = {pool.submit(process_one, i, media): i for i, media in with_audio}
            for future in as_completed(futures):
                video_index = futures[future]
                try:
                    key, rel = future.result()
                except Exception as exc:
                    failed = True
                    for pending in futures:
                        pending.cancel()
                    raise RuntimeError(f"video {video_index + 1} vocal separation failed: {exc}") from exc
                vocals_map[key] = rel
                completed += 1
                job["stages"]["separate"]["message"] = f"vocal separation completed {completed}/{total}"
                job["stages"]["separate"]["progress"] = int(completed / max(total, 1) * 100)
                jobstore.save(job)
        finally:
            pool.shutdown(wait=not failed, cancel_futures=failed)

    if not vocals_map:
        job["stages"]["separate"]["message"] = "all videos have no audio, skipped"
    job["artifacts"]["vocals"] = vocals_map
    job["artifacts"]["vocal_separation_provider"] = provider
