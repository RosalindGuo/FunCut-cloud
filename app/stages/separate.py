"""阶段 3:人声分离(可选)—— 云端 Demucs 提取各视频的人声轨。

调用 Replicate 托管的 HTDemucs 模型(cjwbw/demucs),参考官方文档:
https://replicate.com/docs/topics/predictions
流程:提取音轨 mp3 → Files API 上传 → 创建 prediction(stem=vocals)
→ 轮询 → 下载人声轨到 work/vocals_{i}.mp3。
渲染阶段用"原片人声 + 用户 BGM"双轨混音,实现去原 BGM 留对白的效果。
"""
import time
from pathlib import Path

import requests

from .. import ffmpeg_util, jobstore
from ..config import settings

API = "https://api.replicate.com/v1"
# cjwbw/demucs (HTDemucs v4) 的版本 ID;社区模型必须通过 /predictions + version 调用
DEMUCS_VERSION = "25a173108cff36ef9f80f854c162d01df9e6528be175794b81158fa03836d953"
POLL_TIMEOUT = 900.0
NETWORK_RETRIES = 4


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


def run(job: dict, jdir: Path) -> None:
    work = jdir / "work"
    vocals_map = {}
    with_audio = [(i, m) for i, m in enumerate(job["media"]) if m["has_audio"]]
    for n, (i, media) in enumerate(with_audio):
        job["stages"]["separate"]["message"] = f"分离视频 {n + 1}/{len(with_audio)} 的人声"
        job["stages"]["separate"]["progress"] = int(n / max(len(with_audio), 1) * 100)
        jobstore.save(job)

        src_mp3 = work / f"sep_src_{i}.mp3"
        ffmpeg_util.run(["-i", str(jdir / media["path"]), "-vn", "-ar", "44100",
                         "-ac", "2", "-c:a", "libmp3lame", "-b:a", "128k", str(src_mp3)],
                        desc="提取分离用音轨")
        vocals_url = _run_demucs(_upload_file(src_mp3))
        dst = work / f"vocals_{i}.mp3"
        with _request_with_retry("GET", vocals_url, stream=True, timeout=300) as resp:
            resp.raise_for_status()
            with open(dst, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1 << 16):
                    f.write(chunk)
        vocals_map[str(i)] = f"work/{dst.name}"

    if not vocals_map:
        job["stages"]["separate"]["message"] = "所有视频均无音轨,跳过"
    job["artifacts"]["vocals"] = vocals_map
