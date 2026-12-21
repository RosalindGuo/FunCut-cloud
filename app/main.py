"""clipflow —— 本地 AI 卡点混剪工作台 (FastAPI 入口)。

运行: uv run uvicorn app.main:app --port 8000
"""
import asyncio
import hashlib
from ipaddress import ip_address
import re
import sqlite3
import json
import logging
import math
import os
import shutil
from typing import Annotated, Literal
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Cookie, Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from . import auth, bgm_library, credits, drafts, ffmpeg_util, jobstore, orchestrator, payments, phone_auth, sms_client, temp_media
from .config import ROOT, settings
from . import call_records, fee_ledger
from .audio_options import NARRATION_SPEED_DEFAULT, NARRATION_SPEED_MAX, NARRATION_SPEED_MIN
from .stages import script as script_stage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = FastAPI(title="clipflow")


@app.middleware("http")
async def public_ip_login_redirect(request: Request, call_next):
    path = request.scope["path"].rstrip("/") or "/"
    pages = {"/": "/", "/admin": "/admin", "/static/index.html": "/", "/static/admin.html": "/admin"}
    page = pages.get(path) if request.method in {"GET", "HEAD"} else None
    phone_endpoint = path.startswith("/api/auth/phone/")
    if request.scope["scheme"] != "http" or not (page or phone_endpoint):
        return await call_next(request)

    try:
        public_ip = ip_address(request.url.hostname or "")
        official = urlsplit(settings.temp_media.public_base_url)
    except ValueError:
        return await call_next(request)
    if (not public_ip.is_global or public_ip.is_multicast or official.scheme != "https"
            or not official.hostname or official.hostname == request.url.hostname
            or official.username is not None or official.password is not None):
        return await call_next(request)

    headers = {"Cache-Control": "no-store"}
    if page:
        destination = official._replace(path=page, query=request.url.query, fragment="").geturl()
        return RedirectResponse(destination, status_code=307, headers=headers)
    # An older tab may still be open at the HTTP address. Stop it before it
    # sends or consumes a code that cannot produce a usable Secure cookie.
    destination = official._replace(path="/", query="", fragment="").geturl()
    return JSONResponse(
        {"detail": f"请打开 HTTPS 官网后重新获取验证码并登录。{destination}", "login_url": destination},
        status_code=403,
        headers=headers,
    )


# Emergency submission pause, 2026-10-13. Remove the marker to reopen admissions.
@app.middleware("http")
async def submission_pause_gate(request, call_next):
    path = request.url.path.rstrip("/")
    is_submission = path == "/api/jobs" or bool(re.fullmatch(r"/api/jobs/[^/]+/retry", path))
    if request.method == "POST" and is_submission and (ROOT / "storage/SUBMISSIONS_PAUSED").exists():
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=503, content={"detail": "任务提交已暂停：正在处理朱雀服务接入问题，恢复后可重新提交。此次未创建任务，不扣除积分。"})
    return await call_next(request)


ALLOWED_VIDEO = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".flv", ".ts"}
ALLOWED_AUDIO = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
ALLOWED_IMAGE = {".png", ".jpg", ".jpeg", ".webp"}
MAX_VIDEO_FILES = 30
MAX_SINGLE_UPLOAD_MB = 900
MAX_TOTAL_UPLOAD_MB = 2200


@app.get("/api/internal/media/{relative_path:path}", include_in_schema=False)
def temporary_media(relative_path: str, expires: int, signature: str):
    try:
        path = temp_media.resolve_server_file(relative_path, expires, signature)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (FileNotFoundError, OSError):
        raise HTTPException(status_code=404, detail="临时媒体文件不存在")
    return FileResponse(path)


def _asr_ready() -> bool:
    if settings.asr.provider == "zhuque":
        from .stages import zhuque_client
        return zhuque_client.configured(settings.zhuque.asr_task_code)
    if settings.asr.provider == "funasr_server":
        return bool(settings.asr.base_url)
    return bool(settings.dashscope_api_key)


def _tts_ready(language: str = "en-US") -> bool:
    if settings.tts.provider.lower() == "zhuque":
        from .stages import tts, zhuque_client
        try:
            code, _ = tts.zhuque_tts_route(language)
        except RuntimeError:
            return False
        return zhuque_client.configured(code)
    return bool(settings.dashscope_api_key or settings.llm.api_key or settings.tts.api_key)


@app.on_event("startup")
def _startup() -> None:
    if settings.zhuque.enabled:
        from .stages.zhuque_client import validate_identity
        validate_identity()
    auth.init_db()
    phone_auth.init_db()
    credits.init_db()
    payments.init_db()
    interrupted = jobstore.mark_interrupted_jobs()
    if interrupted:
        logging.warning("已标记 %s 个服务重启中断任务", interrupted)
    jobs = jobstore.list_jobs()
    orchestrator.reconcile_finished_job_charges(jobs)
    orchestrator.restore_queued_jobs(jobs)
    orchestrator.start_worker()


def _safe_name(name: str, fallback: str) -> str:
    stem = Path(name or fallback).name.replace("'", "_").replace('"', "_")
    return stem or fallback


def _upload_size_mb(up: UploadFile | drafts.SavedInput) -> float:
    size = getattr(up, "size", None)
    return round(float(size or 0) / 1024 / 1024, 2)


@app.post("/api/auth/logout")
def logout(request: Request, response: Response, clipflow_session: str | None = Cookie(None)):
    auth.clear_session(response, clipflow_session, secure=_session_cookie_secure(request))
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: auth.CurrentUser = Depends(auth.get_current_user)):
    return {"user": auth.user_payload(user), "credits": credits.account_payload(user)}


class PhoneCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    phone: str = Field(min_length=1, max_length=32)
    purpose: Literal["login", "bind"] = "login"


class PhoneVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    phone: str = Field(min_length=1, max_length=32)
    code: str = Field(pattern=r"^[0-9]{6}$")


def _trusted_local_phone_context(request: Request) -> bool:
    """Local test privileges require the opt-in, loopback-only wrapper."""
    return (
        os.environ.get("FUNCUT_LOCAL_PHONE_TEST") == "1"
        and getattr(request.app.state, "local_phone_test", False) is True
        and settings.port == 8001
        and request.client is not None
        and request.client.host in {"127.0.0.1", "::1"}
        and request.url.hostname in {"localhost", "127.0.0.1", "::1"}
        and not any(name.lower() == "forwarded" or name.lower().startswith("x-forwarded-")
                    for name in request.headers)
    )


def _local_phone_test(request: Request) -> bool:
    """Real SMS, even if misconfigured, must never fall back to mock codes."""
    return _trusted_local_phone_context(request) and not settings.sms.enabled


def _session_cookie_secure(request: Request) -> bool:
    """Only the explicit local HTTP wrapper may use a non-Secure cookie."""
    return not (request.url.scheme == "http" and _trusted_local_phone_context(request))


@app.get("/api/auth/phone/status")
def phone_login_status(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    test_mode = _local_phone_test(request)
    enabled = test_mode or sms_client.configured()
    return {"enabled": enabled, "test_mode": test_mode,
            "registration_review_required": phone_auth.registration_review_required(),
            "message": ("本地测试：不发送真实短信" if test_mode else
                        "验证码5分钟内有效，请填写最新收到的短信验证码。" if enabled else
                        "短信验证码服务暂未配置，请联系管理员。")}


@app.post("/api/auth/phone/code")
def phone_login_code(
    body: PhoneCodeRequest, request: Request, response: Response,
    clipflow_session: str | None = Cookie(None),
):
    _same_origin_json(request)
    user_id = None
    if body.purpose == "bind":
        user_id = auth.get_current_user(clipflow_session).id
    response.headers["Cache-Control"] = "no-store"
    return phone_auth.request_code(body.phone, body.purpose, user_id,
                                   local_test=_local_phone_test(request),
                                   requester_key=request.client.host if request.client else "unknown")


@app.post("/api/auth/phone/login")
def phone_login(body: PhoneVerifyRequest, request: Request, response: Response):
    _same_origin_json(request)
    response.headers["Cache-Control"] = "no-store"
    result = phone_auth.verify_login(body.phone, body.code, local_test=_local_phone_test(request))
    if isinstance(result, dict):
        return {"registration_pending": True, "user": result["user"], "message": result["message"]}
    credits.ensure_account(result.id)
    auth.create_session(response, result, secure=_session_cookie_secure(request))
    return {"user": auth.user_payload(result), "credits": credits.account_payload(result)}


@app.post("/api/auth/phone/bind")
def phone_login_bind(
    body: PhoneVerifyRequest, request: Request, response: Response,
    user: auth.CurrentUser = Depends(auth.get_current_user),
):
    _same_origin_json(request)
    response.headers["Cache-Control"] = "no-store"
    updated = phone_auth.bind_phone(user, body.phone, body.code, local_test=_local_phone_test(request))
    return {"user": auth.user_payload(updated), "credits": credits.account_payload(updated)}


@app.get("/api/admin/overview")
def admin_overview(user: auth.CurrentUser = Depends(auth.get_current_user)):
    auth.require_admin(user)
    users = auth.admin_list_users()
    for item in users:
        item["credits"] = _admin_user_credit_payload(item)
    jobs = jobstore.list_admin_jobs(auth.admin_job_owners())
    summary = jobstore.admin_summary(jobs)
    summary["total_users"] = len(users)
    summary["pending_users"] = sum(item["status"] == "pending" for item in users)
    return {"summary": summary, "users": users, "jobs": jobs[:10]}


@app.get("/api/admin/users")
def admin_users(user: auth.CurrentUser = Depends(auth.get_current_user)):
    auth.require_admin(user)
    users = auth.admin_list_users()
    for item in users:
        item["credits"] = _admin_user_credit_payload(item)
    return users


def _admin_user_credit_payload(item: dict) -> dict:
    if item.get("status") in {"pending", "rejected"}:
        # Listing applicants must not open credit accounts or grant a trial.
        with credits._connect() as conn:
            account = conn.execute(
                "SELECT balance, frozen, trial_granted_at FROM credit_accounts WHERE user_id = ?",
                (int(item["id"]),),
            ).fetchone()
        return {
            "user_id": int(item["id"]),
            "balance": int(account["balance"]) if account else 0,
            "frozen": int(account["frozen"]) if account else 0,
            "trial_granted": bool(account and account["trial_granted_at"]),
            "trial_granted_at": credits._utc_text_to_beijing(account["trial_granted_at"]) if account else "",
        }
    return credits.account_payload(auth.CurrentUser(
        id=int(item["id"]), email=str(item["email"]),
        role=str(item.get("role") or "user"), status=str(item.get("status") or "active"),
    ))


@app.get("/api/admin/jobs")
def admin_jobs(user: auth.CurrentUser = Depends(auth.get_current_user)):
    auth.require_admin(user)
    return jobstore.list_admin_jobs(auth.admin_job_owners())


@app.get("/api/credits/me")
def my_credits(user: auth.CurrentUser = Depends(auth.get_current_user)):
    return {
        "account": credits.account_payload(user),
        "transactions": credits.list_transactions(user.id, limit=30),
        "plans": credits.plans_payload(),
    }


@app.get("/api/credits/plans")
def credit_plans():
    return credits.plans_payload()


class PaymentOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: str = Field(min_length=1, max_length=64)


def _same_origin_json(request: Request, action: str = "账号") -> None:
    """Browser authentication and payment mutations accept same-origin JSON."""
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, f"请使用 JSON 提交{action}请求")
    if request.headers.get("sec-fetch-site", "") in {"cross-site", "same-site"}:
        raise HTTPException(403, f"请从当前网站发起{action}请求")
    origin = request.headers.get("origin")
    if origin:
        def origin_parts(value):
            parsed = urlsplit(value)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("invalid origin")
            return (parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80))
        try:
            expected_origin = origin_parts(str(request.base_url))
            public_base = settings.temp_media.public_base_url
            if public_base:
                public_origin = origin_parts(public_base)
                # TLS may terminate at the reverse proxy while the app receives
                # HTTP. Trust the configured HTTPS origin only for that host;
                # never derive this permission from forwarded request headers.
                if public_origin[0] == "https" and expected_origin[1] == public_origin[1]:
                    expected_origin = public_origin
            valid = origin_parts(origin) == expected_origin
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(403, f"请从当前网站发起{action}请求")


def _payment_mutation(request: Request) -> None:
    _same_origin_json(request, "支付")


def _payment_payload(order: dict) -> dict:
    return {**order, "qr_url": f"/api/payments/orders/{order['out_trade_no']}/qrcode"}


def _payment_call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except payments.PaymentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None


@app.get("/api/payments/status")
def payment_status(response: Response, clipflow_session: str | None = Cookie(None)):
    response.headers["Cache-Control"] = "no-store"
    user_id = None
    if clipflow_session:
        try:
            user_id = auth.get_current_user(clipflow_session).id
        except HTTPException:
            pass
    return payments.payment_capabilities(user_id)


@app.post("/api/payments/orders")
def payment_create_order(
    body: PaymentOrderRequest, request: Request, response: Response,
    user: auth.CurrentUser = Depends(auth.get_current_user),
):
    _payment_mutation(request)
    response.headers["Cache-Control"] = "no-store"
    return _payment_payload(_payment_call(payments.create_native_order, user.id, body.plan_id))


@app.get("/api/payments/orders/{out_trade_no}")
def payment_get_order(
    out_trade_no: str, response: Response,
    user: auth.CurrentUser = Depends(auth.get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    return _payment_payload(_payment_call(payments.get_order, user.id, out_trade_no))


@app.post("/api/payments/orders/{out_trade_no}/refresh")
def payment_refresh_order(
    out_trade_no: str, request: Request, response: Response,
    user: auth.CurrentUser = Depends(auth.get_current_user),
):
    _payment_mutation(request)
    response.headers["Cache-Control"] = "no-store"
    return _payment_payload(_payment_call(payments.get_order, user.id, out_trade_no, refresh=True))


@app.get("/api/payments/orders/{out_trade_no}/qrcode", include_in_schema=False)
def payment_qrcode(out_trade_no: str, user: auth.CurrentUser = Depends(auth.get_current_user)):
    order = _payment_call(payments.get_order, user.id, out_trade_no)
    if order.get("status") != "NOTPAY" or not order.get("code_url"):
        raise HTTPException(409, "当前订单无需扫码，请刷新支付状态")
    # Encode locally: the payment URL must never be sent to a QR-code service.
    import io
    import qrcode
    from qrcode.image.svg import SvgPathFillImage
    buffer = io.BytesIO()
    qrcode.make(order["code_url"], image_factory=SvgPathFillImage, border=4).save(buffer)
    return Response(buffer.getvalue(), media_type="image/svg+xml", headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


@app.post("/api/payments/wechat/notify", include_in_schema=False)
async def payment_notification(request: Request):
    raw_body = bytearray()
    async for chunk in request.stream():
        raw_body.extend(chunk)
        if len(raw_body) > 1024 * 1024:
            return JSONResponse(status_code=400, content={"code": "FAIL", "message": "支付通知过大"})
    try:
        await run_in_threadpool(payments.handle_notification, bytes(raw_body), request.headers)
    except payments.PaymentError as exc:
        return JSONResponse(status_code=exc.status_code, content={"code": "FAIL", "message": exc.detail})
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@app.get("/api/admin/credits/transactions")
def admin_credit_transactions(user: auth.CurrentUser = Depends(auth.get_current_user)):
    auth.require_admin(user)
    return credits.list_transactions(limit=120)


@app.post("/api/admin/credits/adjust")
def admin_adjust_credits(
    user_id: int = Form(...),
    amount: int = Form(...),
    note: str = Form(""),
    user: auth.CurrentUser = Depends(auth.get_current_user),
):
    auth.require_admin(user)
    return credits.admin_adjust(user_id, amount, note, user)


@app.post("/api/admin/users/status")
def admin_set_user_status(
    user_id: int = Form(...),
    status: str = Form(...),
    user: auth.CurrentUser = Depends(auth.get_current_user),
):
    auth.require_admin(user)
    return auth.admin_set_user_status(user_id, status, user)


@app.post("/api/admin/users/review")
def admin_review_user(
    user_id: int = Form(...),
    decision: str = Form(...),
    note: str = Form(""),
    user: auth.CurrentUser = Depends(auth.get_current_user),
):
    auth.require_admin(user)
    return auth.admin_review_user(user_id, decision, user, note)


@app.post("/api/jobs")
async def create_job(
    user: auth.CurrentUser = Depends(auth.get_current_user),
    videos: list[UploadFile] | None = File(None),
    bgm: UploadFile | None = File(None),
    bgm_source: str = Form("upload"),
    bgm_library_id: str = Form(""),
    outro: UploadFile | None = File(None),
    dedupe_overlay: UploadFile | None = File(None),
    mode: str = Form("beat"),
    task_name: Annotated[str, Form(max_length=jobstore.TASK_NAME_LIMIT)] = "",
    target_duration: float = Form(30.0),
    quoted_credits: int | None = Form(None),
    pricing_version: str = Form(""),
    concat_trim_enabled: bool = Form(False),
    concat_trim_seconds: float = Form(2.0),
    orientation: str = Form("landscape"),
    enable_asr: bool = Form(False),
    keep_vocals: bool = Form(False),
    source_audio: str = Form(""),
    source_volume: float | None = Form(None),
    enable_safety_audit: bool = Form(False),
    mask_enabled: bool = Form(False),
    mask_x: float = Form(10), mask_y: float = Form(78),
    mask_w: float = Form(80), mask_h: float = Form(14),
    bgm_volume: float = Form(0.6),
    voice_volume: float = Form(1.0),
    subtitle_language: str = Form("en"),
    audio_language: str = Form("zh"),
    target_narration_language: str = Form("en-US"),
    narration_style: str = Form("suspense"),
    narration_perspective: str = Form("third_person"),
    narrator_voice: str = Form("voice_expressive"),
    narration_speed: Annotated[
        float, Form(ge=NARRATION_SPEED_MIN, le=NARRATION_SPEED_MAX, multiple_of=0.05, allow_inf_nan=False)
    ] = NARRATION_SPEED_DEFAULT,
    generate_narration_subtitles: bool = Form(True),
    narration_subtitle_position: str = Form("middle"),
    narration_subtitle_size: str = Form("medium"),
    dedupe_enabled: bool = Form(False),
    dedupe_frame_sample: str = Form("off"),
    dedupe_mirror: bool = Form(False),
    dedupe_zoom: float = Form(0.0),
    dedupe_brightness: float = Form(0.0),
    dedupe_contrast: float = Form(1.0),
    dedupe_saturation: float = Form(1.0),
    dedupe_effect: str = Form("none"),
    overlay_enabled: bool = Form(False),
    overlay_x: float = Form(65), overlay_y: float = Form(8),
    overlay_w: float = Form(25), overlay_h: float = Form(25),
    overlay_opacity: float = Form(0.65),
    text_overlay_enabled: bool = Form(False),
    text_overlay_content: str = Form(""),
    text_overlay_x: float = Form(50.0),
    text_overlay_y: float = Form(87.0),
    text_overlay_size: int = Form(42),
    text_overlay_opacity: float = Form(0.75),
    draft_source_job_id: Annotated[str, Form(max_length=32)] = "",
    draft_media: Annotated[str, Form(max_length=1024)] = "",
):
    videos = videos or []
    saved_bgm = None
    if draft_source_job_id:
        source = await asyncio.to_thread(drafts.failed_source, draft_source_job_id, user)
        videos, originals = await asyncio.to_thread(drafts.selected_inputs, source, draft_media, videos, MAX_VIDEO_FILES)
        bgm = bgm or originals.get("bgm")
        outro = outro or originals.get("outro")
        dedupe_overlay = dedupe_overlay or originals.get("dedupe_overlay")
        if bgm_source == "library" and "bgm" in originals:
            bgm_info = source.get("artifacts", {}).get("bgm_source") or {}
            original_id = source.get("options", {}).get("bgm_library_id") or bgm_info.get("id") or ""
            if original_id != bgm_library_id:
                raise HTTPException(400, "草稿背景音乐已变更，请重新选择系统曲目")
            saved_bgm = bgm_info
    elif draft_media:
        raise HTTPException(400, "缺少草稿来源，请重新恢复草稿")
    if not videos:
        raise HTTPException(400, "至少上传一个视频")
    if len(videos) > MAX_VIDEO_FILES:
        raise HTTPException(400, f"单次最多上传 {MAX_VIDEO_FILES} 个视频，请拆分任务后再提交")
    try:
        known_sizes = [(up.filename, _upload_size_mb(up)) for up in videos]
    except FileNotFoundError as exc:
        raise HTTPException(410, "原素材已不可用，请重新上传") from exc
    too_large = next((name for name, size in known_sizes if size > MAX_SINGLE_UPLOAD_MB), None)
    if too_large:
        raise HTTPException(400, f"单个视频超过 {MAX_SINGLE_UPLOAD_MB}MB，请压缩后再上传: {too_large}")
    if sum(size for _, size in known_sizes) > MAX_TOTAL_UPLOAD_MB:
        raise HTTPException(400, f"单次上传总大小超过 {MAX_TOTAL_UPLOAD_MB}MB，请减少素材数量后重试")
    mode = mode if mode in ("beat", "plot", "narration", "concat") else "beat"
    if source_audio not in ("", "original", "vocals", "none"):
        raise HTTPException(400, "请选择有效的原视频音频选项")
    if mode in ("plot", "narration"):
        if not _asr_ready():
            raise HTTPException(400, "剧情混剪需要配置字幕识别服务")
        from .stages import zhuque_client
        task_code = (settings.zhuque.highlight_task_code if mode == "plot"
                     else settings.zhuque.narration_task_code)
        zhuque_llm_ready = zhuque_client.configured(task_code)
        if not settings.llm.api_key and not zhuque_llm_ready:
            raise HTTPException(400, "剧情混剪需要配置 LLM API Key(config.toml [llm] 段)")
    if mode == "narration" and not _tts_ready(target_narration_language):
        raise HTTPException(400, "短剧解说需要配置当前语言的配音生成服务")
    from .stages import zhuque_client
    safety_audit_ready = zhuque_client.configured(settings.zhuque.safety_task_code)
    if enable_safety_audit and not safety_audit_ready:
        raise HTTPException(400, "敏感内容检测尚未配置，未创建任务；请配置检测服务或关闭该选项后提交")
    clean_text_overlay_content = text_overlay_content.strip()[:120]
    options = {
        "mode": mode,
        "task_name": jobstore.normalize_task_name(task_name) or jobstore.name_from_video(videos[0].filename or ""),
        "concat_trim_enabled": mode == "concat" and concat_trim_enabled,
        "concat_trim_seconds": (
            concat_trim_seconds if mode == "concat" and concat_trim_enabled
            else concat_trim_seconds if math.isfinite(concat_trim_seconds) and concat_trim_seconds > 0 else 2.0
        ),
        "target_duration": max(5.0, min(target_duration, 600.0)),
        "orientation": orientation if orientation in ("landscape", "portrait") else "landscape",
        "enable_asr": enable_asr or mode in ("plot", "narration"),
        "keep_vocals": source_audio == "vocals" if source_audio else keep_vocals,
        "source_audio": source_audio,
        "source_volume": max(0.0, min(source_volume if source_volume is not None else voice_volume, 2.0)),
        "enable_safety_audit": enable_safety_audit,
        "safety_platform": "general",
        "safety_standard": "community",
        "safety_action": "auto_remove",
        "mask_enabled": mask_enabled,
        "mask_x": mask_x, "mask_y": mask_y, "mask_w": mask_w, "mask_h": mask_h,
        "bgm_volume": max(0.0, min(bgm_volume, 2.0)),
        "bgm_source": bgm_source if bgm_source in ("library", "upload", "none") else "upload",
        "bgm_library_id": bgm_library_id.strip()[:120],
        "voice_volume": max(0.0, min(voice_volume, 2.0)),
        "subtitle_language": subtitle_language,
        "audio_language": audio_language,
        "target_narration_language": (
            target_narration_language
            if target_narration_language in ("en-US", "es-ES", "ja-JP", "ko-KR", "fr-FR", "pt-PT", "ru-RU", "de-DE", "zh-CN")
            else "en-US"
        ),
        "narration_style": narration_style,
        "narration_perspective": (
            narration_perspective
            if narration_perspective in ("third_person", "first_person")
            else "third_person"
        ),
        "narrator_voice": narrator_voice,
        "narration_speed": narration_speed,
        "generate_narration_subtitles": generate_narration_subtitles,
        "narration_subtitle_position": (
            narration_subtitle_position
            if narration_subtitle_position in ("bottom", "middle", "top")
            else "middle"
        ),
        "narration_subtitle_size": (
            narration_subtitle_size
            if narration_subtitle_size in ("small", "medium", "large")
            else "medium"
        ),
        "dedupe_enabled": dedupe_enabled,
        "dedupe_frame_sample": (
            dedupe_frame_sample if dedupe_frame_sample in ("off", "light", "medium", "strong") else "off"
        ),
        "dedupe_mirror": dedupe_mirror,
        "dedupe_zoom": max(0.0, min(float(dedupe_zoom), 6.0)),
        "dedupe_brightness": max(-0.25, min(float(dedupe_brightness), 0.25)),
        "dedupe_contrast": max(0.75, min(float(dedupe_contrast), 1.35)),
        "dedupe_saturation": max(0.6, min(float(dedupe_saturation), 1.6)),
        "dedupe_effect": dedupe_effect if dedupe_effect in ("none", "grain", "vignette", "soft") else "none",
        "overlay_enabled": overlay_enabled,
        "overlay_x": max(0.0, min(float(overlay_x), 100.0)),
        "overlay_y": max(0.0, min(float(overlay_y), 100.0)),
        "overlay_w": max(2.0, min(float(overlay_w), 100.0)),
        "overlay_h": max(2.0, min(float(overlay_h), 100.0)),
        "overlay_opacity": max(0.0, min(float(overlay_opacity), 1.0)),
        "text_overlay_enabled": bool(text_overlay_enabled or clean_text_overlay_content),
        "text_overlay_content": clean_text_overlay_content,
        "text_overlay_x": max(0.0, min(float(text_overlay_x), 100.0)),
        "text_overlay_y": max(0.0, min(float(text_overlay_y), 100.0)),
        "text_overlay_size": max(18, min(int(text_overlay_size), 96)),
        "text_overlay_opacity": max(0.0, min(float(text_overlay_opacity), 1.0)),
    }
    try:
        script_stage.concat_trim_seconds(options)
    except ValueError as exc:
        raise HTTPException(400, f"{exc}，未冻结积分") from exc
    job = jobstore.create_job(options)
    if draft_source_job_id:
        job["draft_source_job_id"] = draft_source_job_id
    jdir = jobstore.job_dir(job["id"])

    try:
        for i, up in enumerate(videos):
            ext = Path(up.filename or "").suffix.lower()
            if ext not in ALLOWED_VIDEO:
                raise HTTPException(400, f"不支持的视频格式: {up.filename}")
            dst = jdir / "input" / f"v{i}_{_safe_name(up.filename, f'video{i}.mp4')}"
            await asyncio.to_thread(drafts.copy_input, up, dst)
            job["inputs"]["videos"].append(f"input/{dst.name}")

        if (options["bgm_source"] == "upload" or saved_bgm is not None) and bgm and bgm.filename:
            ext = Path(bgm.filename).suffix.lower()
            if ext not in ALLOWED_AUDIO:
                raise HTTPException(400, f"不支持的音频格式: {bgm.filename}")
            dst = jdir / "input" / f"bgm_{_safe_name(bgm.filename, 'bgm.mp3')}"
            await asyncio.to_thread(drafts.copy_input, bgm, dst)
            job["inputs"]["bgm"] = f"input/{dst.name}"
            job["artifacts"]["bgm_source"] = (
                {**saved_bgm, "type": "library", "id": bgm_library_id} if saved_bgm is not None
                else {"type": "upload", "name": bgm.filename}
            )
        elif options["bgm_source"] == "library" and options["bgm_library_id"]:
            try:
                rel, track = bgm_library.copy_track_to_job(options["bgm_library_id"], jdir / "input")
            except FileNotFoundError:
                raise HTTPException(400, "选择的系统 BGM 暂不可用，请换一首或改为上传 BGM")
            job["inputs"]["bgm"] = rel
            job["artifacts"]["bgm_source"] = {
                "type": "library",
                "id": track.get("id"),
                "title": track.get("title"),
                "artist": track.get("artist"),
                "source": track.get("source"),
                "license": track.get("license"),
                "source_url": track.get("source_url"),
            }

        if outro and outro.filename:
            ext = Path(outro.filename).suffix.lower()
            if ext not in ALLOWED_VIDEO:
                raise HTTPException(400, f"不支持的片尾视频格式: {outro.filename}")
            dst = jdir / "input" / f"outro_{_safe_name(outro.filename, 'outro.mp4')}"
            await asyncio.to_thread(drafts.copy_input, outro, dst)
            job["inputs"]["outro"] = f"input/{dst.name}"

        if dedupe_overlay and dedupe_overlay.filename:
            ext = Path(dedupe_overlay.filename).suffix.lower()
            if ext not in ALLOWED_VIDEO | ALLOWED_IMAGE:
                raise HTTPException(400, f"不支持的去重素材格式: {dedupe_overlay.filename}")
            dst = jdir / "input" / f"dedupe_{_safe_name(dedupe_overlay.filename, 'overlay.png')}"
            await asyncio.to_thread(drafts.copy_input, dedupe_overlay, dst)
            job["inputs"]["dedupe_overlay"] = f"input/{dst.name}"
        options["input_duration_seconds"] = await asyncio.to_thread(_verified_input_duration, job)
        options["pricing_version"] = credits.pricing_rules_payload()["version"]
        billing = credits.pricing_preview(options)
        _require_matching_quote(quoted_credits, pricing_version, billing, options["input_duration_seconds"])
        _persist_admitted_job(job, user.id, billing)
    except FileNotFoundError as exc:
        shutil.rmtree(jdir, ignore_errors=True)
        raise HTTPException(410, "原素材已不可用，请重新上传") from exc
    except Exception:
        shutil.rmtree(jdir, ignore_errors=True)
        raise
    orchestrator.submit(job["id"])
    return {"id": job["id"], "billing": job["billing"], "credits": credits.account_payload(user)}


@app.get("/api/jobs")
def list_jobs(user: auth.CurrentUser = Depends(auth.get_current_user)):
    return jobstore.list_jobs(auth.list_owned_job_ids(user))


@app.get("/api/voices")
def list_voices():
    voices = []
    for language in ("en-US", "es-ES", "ja-JP", "ko-KR", "fr-FR", "pt-PT", "ru-RU", "de-DE", "zh-CN"):
        if settings.tts.zhuque_model == "qwen-audio-3.0-tts-plus" and language in {"en-US", "zh-CN"}:
            voices.extend([
                {"id": "qwen_warm_female", "name": "温暖叙事女声", "language": language, "provider": "zhuque"},
                {"id": "qwen_bright_male", "name": "明亮剧情男声", "language": language, "provider": "zhuque"},
            ])
        elif language not in {"en-US", "zh-CN"} and settings.zhuque.multilingual_tts_task_code:
            voices.extend([
                {"id": "multilingual_female", "name": "叙事女声", "language": language, "provider": "zhuque"},
                {"id": "multilingual_male", "name": "剧情男声", "language": language, "provider": "zhuque"},
            ])
        else:
            voices.extend([
                {"id": "voice_expressive", "name": "通用剧情男声", "language": language, "provider": "zhuque"},
                {"id": "voice_magnetic", "name": "悬疑磁性男声", "language": language, "provider": "zhuque"},
                {"id": "voice_storyteller", "name": "沉浸剧情男声", "language": language, "provider": "zhuque"},
                {"id": "voice_compelling_lady", "name": "清晰质感女声", "language": language, "provider": "zhuque"},
                {"id": "voice_confident_woman", "name": "强势剧情女声", "language": language, "provider": "zhuque"},
                {"id": "voice_graceful_lady", "name": "成熟优雅女声", "language": language, "provider": "zhuque"},
            ])
    return voices


@app.get("/api/bgm")
def list_bgm():
    return bgm_library.list_tracks()


@app.get("/api/bgm/{track_id}/audio")
def bgm_audio(track_id: str):
    try:
        path = bgm_library.track_file(track_id)
    except FileNotFoundError:
        raise HTTPException(404, "BGM 不存在或未放入本地文件")
    return FileResponse(path, filename=path.name, media_type="audio/mpeg")


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, user: auth.CurrentUser = Depends(auth.get_current_user)):
    job = jobstore.load(job_id)
    if job is None:
        raise HTTPException(404, "任务不存在")
    auth.require_job_access(job_id, user)
    trace = call_records.read(jobstore.job_dir(job_id))
    job["zhuque_tracking"] = {key: trace[key] for key in ("tracking_status", "task_ids", "unresolved_submissions")}
    job["name"] = jobstore.display_name(job)
    return job


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str, user: auth.CurrentUser = Depends(auth.get_current_user)):
    auth.require_job_access(job_id, user, owner_only=True)
    try:
        job = orchestrator.cancel_queued_job(job_id)
    except (OSError, sqlite3.Error) as error:
        logging.exception("取消任务 %s 时未能确认结算", job_id)
        raise HTTPException(503, "暂时无法确认取消或积分退回，请刷新任务状态后重试。") from error
    if job is None:
        raise HTTPException(404, "任务不存在")
    if job["status"] != "cancelled":
        raise HTTPException(409, "任务已开始处理或已结束，仅排队中的任务可以取消。")
    job["name"] = jobstore.display_name(job)
    return {"job": job, "credits": credits.account_payload(user)}


@app.get("/api/jobs/{job_id}/draft")
def read_job_draft(job_id: str, response: Response, user: auth.CurrentUser = Depends(auth.get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    return drafts.describe(drafts.failed_source(job_id, user))


@app.get("/api/jobs/{job_id}/draft/media/{kind}/{index}")
def read_draft_media(job_id: str, kind: str, index: int, user: auth.CurrentUser = Depends(auth.get_current_user)):
    asset = drafts.original_input(drafts.failed_source(job_id, user), kind, index)
    return FileResponse(asset.path, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@app.get("/api/admin/jobs/{job_id}/zhuque-calls")
def admin_zhuque_calls(job_id: str, user: auth.CurrentUser = Depends(auth.get_current_user)):
    auth.require_admin(user)
    if jobstore.load(job_id) is None:
        raise HTTPException(404, "任务不存在")
    return call_records.read(jobstore.job_dir(job_id))


@app.get("/api/admin/zhuque-fees/status")
def admin_zhuque_fee_status(user: auth.CurrentUser = Depends(auth.get_current_user)):
    auth.require_admin(user)
    return fee_ledger.status()


@app.get("/api/admin/jobs/{job_id}/zhuque-fees")
def admin_zhuque_fees(job_id: str, user: auth.CurrentUser = Depends(auth.get_current_user)):
    auth.require_admin(user)
    if jobstore.load(job_id) is None:
        raise HTTPException(404, "任务不存在")
    return fee_ledger.summary(job_id)


def _verified_input_duration(job: dict) -> float:
    """Price saved primary video files, never browser metadata or cached probe results."""
    input_root = (jobstore.job_dir(job["id"]) / "input").resolve()
    videos = (job.get("inputs") or {}).get("videos") or []
    if not videos:
        raise HTTPException(400, "缺少视频素材，未冻结积分，请重新上传")
    durations = []
    for video_number, relative in enumerate(videos, 1):
        path = (jobstore.job_dir(job["id"]) / relative).resolve()
        if not path.is_relative_to(input_root) or not path.is_file():
            raise HTTPException(400, "视频素材不存在或不可读取，未冻结积分，请重新上传")
        try:
            info = ffmpeg_util.probe(path)
            duration = float(info.get("duration") or 0)
            if not math.isfinite(duration) or duration <= 0 or not info.get("width") or not info.get("height"):
                raise ValueError("Invalid video duration or video stream")
        except Exception as exc:
            logging.warning("Billing media probe failed for job %s", job["id"], exc_info=True)
            raise HTTPException(400, "无法确认视频素材时长，未冻结积分，请检查素材后重新上传") from exc
        if job.get("options", {}).get("mode") == "concat":
            try:
                script_stage.concat_video_end(job["options"], duration, video_number)
            except ValueError as exc:
                raise HTTPException(400, f"{exc}；未冻结积分") from exc
        durations.append(duration)
    total = math.fsum(durations)
    if not math.isfinite(total):
        raise HTTPException(400, "无法确认素材总时长，未冻结积分，请重新上传")
    return total


def _require_matching_quote(
    quoted_credits: int | None, pricing_version: str, billing: dict, input_duration_seconds: float,
) -> None:
    if pricing_version != billing["pricing_version"] or quoted_credits != billing["amount"]:
        raise HTTPException(409, {
            "message": "积分报价已更新或素材时长与预估不同，未扣除积分；请刷新页面并确认新报价后重新提交",
            "pricing_version": billing["pricing_version"],
            "quoted_credits": billing["amount"],
            "breakdown": billing["breakdown"],
            "billing": billing,
            "input_duration_seconds": input_duration_seconds,
        })


def _persist_admitted_job(job: dict, user_id: int, billing: dict) -> None:
    job_id = job["id"]
    credits.reserve_for_job(user_id, job_id, billing)
    try:
        auth.bind_job(job_id, user_id)
        job["billing"] = {**billing, "status": "reserved"}
        jobstore.save(job)
    except Exception:
        try:
            credits.settle_job(job_id, success=False, note="任务提交中断，积分自动退回")
        except Exception:
            logging.exception("任务 %s 提交失败后积分退回失败", job_id)
        try:
            auth.unbind_job(job_id, user_id)
        except Exception:
            logging.exception("任务 %s 提交失败后归属清理失败", job_id)
        raise


@app.post("/api/jobs/{job_id}/retry")
def retry_failed_job(
    job_id: str,
    user: auth.CurrentUser = Depends(auth.get_current_user),
    quoted_credits: int | None = Form(None),
    pricing_version: str = Form(""),
):
    source = jobstore.load(job_id)
    if source is None:
        raise HTTPException(404, "任务不存在")
    auth.require_job_access(job_id, user)
    if source.get("status") != "failed":
        raise HTTPException(400, "只有失败任务可以从草稿重新生成")

    try:
        job = jobstore.clone_failed_job(source)
    except FileNotFoundError as exc:
        raise HTTPException(410, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    try:
        job["options"].setdefault("enable_safety_audit", False)
        job["options"]["input_duration_seconds"] = _verified_input_duration(job)
        job["options"]["pricing_version"] = credits.pricing_rules_payload()["version"]
        billing = credits.pricing_preview(job["options"])
        _require_matching_quote(quoted_credits, pricing_version, billing, job["options"]["input_duration_seconds"])
        _persist_admitted_job(job, user.id, billing)
    except Exception:
        shutil.rmtree(jobstore.job_dir(job["id"]), ignore_errors=True)
        raise
    orchestrator.submit(job["id"])
    return {
        "id": job["id"],
        "draft_source_job_id": job_id,
        "billing": job["billing"],
        "credits": credits.account_payload(user),
    }


@app.get("/api/jobs/{job_id}/events")
async def job_events(job_id: str, user: auth.CurrentUser = Depends(auth.get_current_user)):
    if jobstore.load(job_id) is None:
        raise HTTPException(404, "任务不存在")
    auth.require_job_access(job_id, user)

    async def stream():
        while True:
            job = jobstore.load(job_id)
            if job is None:
                break
            job["name"] = jobstore.display_name(job)
            yield f"data: {json.dumps(job, ensure_ascii=False)}\n\n"
            if job["status"] in jobstore.TERMINAL_STATUSES:
                break
            await asyncio.sleep(1.0)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


@app.get("/api/jobs/{job_id}/download")
def download(job_id: str, user: auth.CurrentUser = Depends(auth.get_current_user), preview: bool = False):
    job = jobstore.load(job_id)
    if job is None or not job["artifacts"].get("final"):
        raise HTTPException(404, "成品尚未生成")
    auth.require_job_access(job_id, user)
    path = jobstore.job_dir(job_id) / job["artifacts"]["final"]
    return FileResponse(path, filename=jobstore.export_filename(job), media_type="video/mp4",
                        content_disposition_type="inline" if preview else "attachment")


@app.get("/api/jobs/{job_id}/artifact")
def artifact(job_id: str, name: str, user: auth.CurrentUser = Depends(auth.get_current_user)):
    auth.require_job_access(job_id, user)
    jdir = jobstore.job_dir(job_id).resolve()
    target = (jdir / name).resolve()
    if not target.is_relative_to(jdir) or not target.is_file():
        raise HTTPException(404, "产物不存在")
    if user.role != "admin" and target == (jdir / call_records.FILENAME).resolve():
        raise HTTPException(404, "产物不存在")
    return FileResponse(target, filename=target.name)


app.mount("/static", StaticFiles(directory=str(ROOT / "static")), name="static")


def _ui_page(filename: str, assets: tuple[str, ...]) -> HTMLResponse:
    html = (ROOT / "static" / filename).read_text(encoding="utf-8")
    if filename == "index.html":
        if (getattr(app.state, "local_phone_test", False) is True
                and os.environ.get("FUNCUT_LOCAL_PHONE_TEST") == "1" and settings.port == 8001):
            html = html.replace('<span class="version-pill">Beta</span>',
                                '<span class="version-pill">本地测试环境</span>', 1)
        config = json.dumps(credits.pricing_rules_payload(), ensure_ascii=False).replace("<", "\\u003c")
        html = html.replace("</head>", f'<script type="application/json" id="pricing-config">{config}</script>\n</head>', 1)
    for name in assets:
        version = hashlib.sha256((ROOT / "static" / name).read_bytes()).hexdigest()[:16]
        html = re.sub(r"/static/" + re.escape(name) + r'(?:\?v=[^"\s]*)?', f"/static/{name}?v={version}", html)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/", response_class=HTMLResponse)
def index():
    return _ui_page("index.html", ("app.js", "style.css", "workspace-theme.css", "workspace-ui.js"))


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return _ui_page("admin.html", ("admin.js", "style.css", "workspace-theme.css", "admin.css"))
