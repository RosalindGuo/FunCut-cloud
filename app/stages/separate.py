"""Optional vocal separation stage.

Only the Zhuque processAudio tool is used. OSS supplies temporary input URLs.
"""
import threading
import time
from pathlib import Path

import requests

from .. import ffmpeg_util, jobstore, temp_media
from ..config import settings
from . import zhuque_client

HTTP = requests.Session()
HTTP.trust_env = False
_audio_process_lock = threading.Lock()


def _run_zhuque_audio_process(src_audio: Path, dst: Path, job_id: str, index: int) -> None:
    lifetime = settings.zhuque.timeout + 600
    # The gateway can return crossed results when processAudio jobs overlap.
    with _audio_process_lock, temp_media.published_urls([src_audio], f"audio/{job_id}/{index}", lifetime) as urls:
        ts = int(time.time())
        result_urls = zhuque_client.process_audio(
            urls[0],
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


def _use_zhuque_audio_process() -> bool:
    zq = settings.zhuque
    return bool(zq.audio_process_enabled and zhuque_client.configured_tool())


def run(job: dict, jdir: Path) -> None:
    work = jdir / "work"
    vocals_map = {}
    with_audio = [(i, m) for i, m in enumerate(job["media"]) if m["has_audio"]]
    if with_audio and not _use_zhuque_audio_process():
        raise RuntimeError("朱雀人声分离工具未启用或配置不完整，请检查服务配置")
    provider = "zhuque"

    def process_one(i: int, media: dict) -> tuple[str, str]:
        # Keep uploads compact and match the verified processAudio input.
        src_audio = work / f"sep_src_{i}.mp3"
        ffmpeg_util.run([
            "-i", str(jdir / media["path"]), "-vn", "-ar", "44100", "-ac", "2",
            "-c:a", "libmp3lame", "-b:a", "128k", str(src_audio),
        ], desc="extract audio for Zhuque vocal separation")
        dst = work / f"vocals_{i}.wav"
        _run_zhuque_audio_process(src_audio, dst, job["id"], i)
        return str(i), f"work/{dst.name}"

    total = len(with_audio)
    if total:
        seconds_key = "zhuque_audio_process_seconds"
        requests_key = "zhuque_audio_process_requests"
        for _i, media in with_audio:
            jobstore.add_usage(job, seconds_key, float(media.get("duration") or 0))
            jobstore.add_usage(job, requests_key, 1)
        job["stages"]["separate"]["message"] = "正在处理人声分离"
        job["stages"]["separate"]["progress"] = 0
        jobstore.save(job)
        for completed, (index, media) in enumerate(with_audio, start=1):
            try:
                key, rel = process_one(index, media)
            except Exception as exc:
                raise RuntimeError(f"video {index + 1} vocal separation failed: {exc}") from exc
            vocals_map[key] = rel
            job["stages"]["separate"]["message"] = f"人声分离完成 {completed}/{total}"
            job["stages"]["separate"]["progress"] = int(completed / total * 100)
            jobstore.save(job)

    if not vocals_map:
        job["stages"]["separate"]["message"] = "all videos have no audio, skipped"
    job["artifacts"]["vocals"] = vocals_map
    job["artifacts"]["vocal_separation_provider"] = provider
