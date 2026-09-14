"""Publish private job files through short-lived URLs for external AI tasks."""
from __future__ import annotations

import hashlib
import hmac
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlencode
from uuid import uuid4

import oss2

from .config import settings


def _server_ready() -> None:
    cfg = settings.temp_media
    if not cfg.public_base_url:
        raise RuntimeError("公网临时文件服务缺少 PUBLIC_BASE_URL")
    if len(cfg.signing_secret) < 32:
        raise RuntimeError("公网临时文件服务缺少安全的 TEMP_MEDIA_SIGNING_SECRET")


def _relative_path(path: Path) -> str:
    root = settings.storage_root.resolve()
    resolved = path.resolve(strict=True)
    try:
        relative = resolved.relative_to(root)
    except ValueError as exc:
        raise RuntimeError("临时媒体文件不在任务存储目录中") from exc
    return relative.as_posix()


def _signature(relative_path: str, expires: int) -> str:
    message = f"{relative_path}\n{expires}".encode("utf-8")
    return hmac.new(
        settings.temp_media.signing_secret.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()


def server_url(path: Path, ttl: int | None = None) -> str:
    _server_ready()
    relative_path = _relative_path(path)
    expires = int(time.time()) + max(60, int(ttl or settings.temp_media.url_ttl))
    query = urlencode({"expires": expires, "signature": _signature(relative_path, expires)})
    encoded_path = quote(relative_path, safe="/")
    return f"{settings.temp_media.public_base_url}/api/internal/media/{encoded_path}?{query}"


def resolve_server_file(relative_path: str, expires: int, signature: str) -> Path:
    _server_ready()
    if expires < int(time.time()):
        raise PermissionError("临时下载地址已过期")
    clean_path = relative_path.replace("\\", "/").lstrip("/")
    expected = _signature(clean_path, expires)
    if not hmac.compare_digest(expected, signature):
        raise PermissionError("临时下载地址签名无效")
    root = settings.storage_root.resolve()
    path = (root / clean_path).resolve(strict=True)
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise PermissionError("临时下载路径无效") from exc
    if not path.is_file():
        raise FileNotFoundError(clean_path)
    return path


def _oss_bucket() -> oss2.Bucket:
    cfg = settings.aliyun_ims
    if not all((cfg.access_key_id, cfg.access_key_secret, cfg.oss_bucket, cfg.region)):
        raise RuntimeError("OSS 临时媒体存储配置不完整")
    session = oss2.Session()
    session.session.trust_env = False
    return oss2.Bucket(
        oss2.Auth(cfg.access_key_id, cfg.access_key_secret),
        f"https://oss-{cfg.region}.aliyuncs.com",
        cfg.oss_bucket,
        session=session,
    )


@contextmanager
def published_urls(paths: list[Path], namespace: str, ttl: int | None = None):
    """Yield externally reachable URLs and clean up provider-side copies."""
    lifetime = max(60, int(ttl or settings.temp_media.url_ttl))
    if settings.temp_media.provider == "server":
        yield [server_url(path, lifetime) for path in paths]
        return
    if settings.temp_media.provider != "oss":
        raise RuntimeError(f"不支持的临时媒体存储方式: {settings.temp_media.provider}")

    bucket = _oss_bucket()
    prefix = f"funcut-temp/{namespace.strip('/')}/{uuid4().hex}"
    keys: list[str] = []
    try:
        urls = []
        for index, path in enumerate(paths):
            key = f"{prefix}/{index:03d}{path.suffix.lower()}"
            bucket.put_object_from_file(key, str(path))
            keys.append(key)
            urls.append(bucket.sign_url("GET", key, lifetime))
        yield urls
    finally:
        if keys:
            try:
                bucket.batch_delete_objects(keys)
            except Exception:
                pass
