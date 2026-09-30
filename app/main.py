"""clipflow —— 本地 AI 卡点混剪工作台 (FastAPI 入口)。

运行: uv run uvicorn app.main:app --port 8000
"""
import asyncio
import hashlib
import re
import json
import logging
import shutil
from pathlib import Path

from fastapi import Cookie, Depends, FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import auth, bgm_library, credits, jobstore, orchestrator, temp_media
from .config import ROOT, settings
from . import call_records, fee_ledger

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = FastAPI(title="clipflow")

ALLOWED_VIDEO = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".flv", ".ts"}
ALLOWED_AUDIO = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
ALLOWED_IMAGE = {".png", ".jpg", ".jpeg", ".webp"}
TERMINAL = {"done", "failed"}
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
        return bool(
            settings.zhuque.enabled
            and settings.zhuque.base_url
            and settings.zhuque.stream_id
            and settings.zhuque.asr_task_code
        )
    if settings.asr.provider == "funasr_server":
        return bool(settings.asr.base_url)
    return bool(settings.dashscope_api_key)


def _tts_ready() -> bool:
    if settings.tts.provider.lower() == "zhuque":
        return bool(
            settings.zhuque.enabled
            and settings.zhuque.base_url
            and settings.zhuque.stream_id
            and settings.zhuque.tts_task_code
        )
    return bool(settings.dashscope_api_key or settings.llm.api_key or settings.tts.api_key)


@app.on_event("startup")
def _startup() -> None:
    if settings.zhuque.enabled:
        from .stages.zhuque_client import validate_identity
        validate_identity()
    auth.init_db()
    credits.init_db()
    interrupted = jobstore.mark_interrupted_jobs()
    if interrupted:
        logging.warning("已标记 %s 个服务重启中断任务", interrupted)
        failed_ids = set()
        for d in settings.jobs_root.iterdir():
            f = d / "job.json"
            if not f.exists():
                continue
            try:
                job = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if job.get("status") == "failed" and job.get("error") == jobstore.INTERRUPTED_MESSAGE:
                failed_ids.add(str(job.get("id") or d.name))
        refunded = credits.refund_failed_reserved_jobs(failed_ids)
        if refunded:
            logging.warning("已退回 %s 个中断任务的冻结积分", refunded)
    orchestrator.start_worker()


def _safe_name(name: str, fallback: str) -> str:
    stem = Path(name or fallback).name.replace("'", "_").replace('"', "_")
    return stem or fallback


def _upload_size_mb(up: UploadFile) -> float:
    size = getattr(up, "size", None)
    return round(float(size or 0) / 1024 / 1024, 2)


@app.post("/api/auth/register")
def register(response: Response, email: str = Form(...), password: str = Form(...)):
    user = auth.create_user(email, password)
    credits.ensure_account(user.id, grant_trial=True)
    auth.create_session(response, user)
    return {"user": auth.user_payload(user), "credits": credits.account_payload(user)}


@app.post("/api/auth/login")
def login(response: Response, email: str = Form(...), password: str = Form(...)):
    user = auth.authenticate(email, password)
    credits.ensure_account(user.id)
    auth.create_session(response, user)
    return {"user": auth.user_payload(user), "credits": credits.account_payload(user)}


@app.post("/api/auth/reset-password")
def reset_password(email: str = Form(...), password: str = Form(...)):
    auth.reset_password(email, password)
    return {"ok": True}


@app.post("/api/auth/logout")
def logout(response: Response, clipflow_session: str | None = Cookie(None)):
    auth.clear_session(response, clipflow_session)
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: auth.CurrentUser = Depends(auth.get_current_user)):
    return {"user": auth.user_payload(user), "credits": credits.account_payload(user)}


@app.get("/api/admin/overview")
def admin_overview(user: auth.CurrentUser = Depends(auth.get_current_user)):
    auth.require_admin(user)
    users = auth.admin_list_users()
    for item in users:
        item["credits"] = credits.account_payload(auth.CurrentUser(
            id=int(item["id"]),
            email=str(item["email"]),
            role=str(item.get("role") or "user"),
        ))
    jobs = jobstore.list_admin_jobs(auth.admin_job_owners())
    summary = jobstore.admin_summary(jobs)
    summary["total_users"] = len(users)
    return {"summary": summary, "users": users, "jobs": jobs[:10]}


@app.get("/api/admin/users")
def admin_users(user: auth.CurrentUser = Depends(auth.get_current_user)):
    auth.require_admin(user)
    users = auth.admin_list_users()
    for item in users:
        item["credits"] = credits.account_payload(auth.CurrentUser(
            id=int(item["id"]),
            email=str(item["email"]),
            role=str(item.get("role") or "user"),
        ))
    return users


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


@app.post("/api/jobs")
async def create_job(
    user: auth.CurrentUser = Depends(auth.get_current_user),
    videos: list[UploadFile] = File(...),
    bgm: UploadFile | None = File(None),
    bgm_source: str = Form("upload"),
    bgm_library_id: str = Form(""),
    outro: UploadFile | None = File(None),
    dedupe_overlay: UploadFile | None = File(None),
    mode: str = Form("beat"),
    target_duration: float = Form(30.0),
    orientation: str = Form("landscape"),
    enable_asr: bool = Form(False),
    keep_vocals: bool = Form(False),
    source_audio: str = Form(""),
    source_volume: float | None = Form(None),
    enable_safety_audit: bool = Form(True),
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
):
    if not videos:
        raise HTTPException(400, "至少上传一个视频")
    if len(videos) > MAX_VIDEO_FILES:
        raise HTTPException(400, f"单次最多上传 {MAX_VIDEO_FILES} 个视频，请拆分任务后再提交")
    known_sizes = [_upload_size_mb(up) for up in videos if _upload_size_mb(up) > 0]
    if known_sizes:
        too_large = [up.filename for up in videos if _upload_size_mb(up) > MAX_SINGLE_UPLOAD_MB]
        if too_large:
            raise HTTPException(400, f"单个视频超过 {MAX_SINGLE_UPLOAD_MB}MB，请压缩后再上传: {too_large[0]}")
        if sum(known_sizes) > MAX_TOTAL_UPLOAD_MB:
            raise HTTPException(400, f"单次上传总大小超过 {MAX_TOTAL_UPLOAD_MB}MB，请减少素材数量后重试")
    mode = mode if mode in ("beat", "plot", "narration", "concat") else "beat"
    if source_audio not in ("", "original", "vocals", "none"):
        raise HTTPException(400, "请选择有效的原视频音频选项")
    if mode in ("plot", "narration"):
        if not _asr_ready():
            raise HTTPException(400, "剧情混剪需要配置字幕识别服务")
        zhuque_llm_ready = (
            settings.zhuque.enabled
            and settings.zhuque.base_url
            and settings.zhuque.stream_id
            and (
                (mode == "plot" and settings.zhuque.highlight_task_code)
                or (mode == "narration" and settings.zhuque.narration_task_code)
            )
        )
        if not settings.llm.api_key and not zhuque_llm_ready:
            raise HTTPException(400, "剧情混剪需要配置 LLM API Key(config.toml [llm] 段)")
    if mode == "narration" and not _tts_ready():
        raise HTTPException(400, "短剧解说需要配置配音生成服务")
    safety_audit_ready = bool(
        settings.zhuque.enabled
        and settings.zhuque.base_url
        and settings.zhuque.stream_id
        and settings.zhuque.safety_task_code
    )
    # Keep existing creation flows available during rolling deployments. The
    # audit becomes active as soon as its Zhuque task code is configured.
    enable_safety_audit = enable_safety_audit and safety_audit_ready
    clean_text_overlay_content = text_overlay_content.strip()[:120]
    options = {
        "mode": mode,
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
    job = jobstore.create_job(options)
    auth.bind_job(job["id"], user.id)
    jdir = jobstore.job_dir(job["id"])

    for i, up in enumerate(videos):
        ext = Path(up.filename or "").suffix.lower()
        if ext not in ALLOWED_VIDEO:
            raise HTTPException(400, f"不支持的视频格式: {up.filename}")
        dst = jdir / "input" / f"v{i}_{_safe_name(up.filename, f'video{i}.mp4')}"
        with dst.open("wb") as f:
            shutil.copyfileobj(up.file, f)
        job["inputs"]["videos"].append(f"input/{dst.name}")

    if options["bgm_source"] == "upload" and bgm and bgm.filename:
        ext = Path(bgm.filename).suffix.lower()
        if ext not in ALLOWED_AUDIO:
            raise HTTPException(400, f"不支持的音频格式: {bgm.filename}")
        dst = jdir / "input" / f"bgm_{_safe_name(bgm.filename, 'bgm.mp3')}"
        with dst.open("wb") as f:
            shutil.copyfileobj(bgm.file, f)
        job["inputs"]["bgm"] = f"input/{dst.name}"
        job["artifacts"]["bgm_source"] = {"type": "upload", "name": bgm.filename}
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
        with dst.open("wb") as f:
            shutil.copyfileobj(outro.file, f)
        job["inputs"]["outro"] = f"input/{dst.name}"

    if dedupe_overlay and dedupe_overlay.filename:
        ext = Path(dedupe_overlay.filename).suffix.lower()
        if ext not in ALLOWED_VIDEO | ALLOWED_IMAGE:
            raise HTTPException(400, f"不支持的去重素材格式: {dedupe_overlay.filename}")
        dst = jdir / "input" / f"dedupe_{_safe_name(dedupe_overlay.filename, 'overlay.png')}"
        with dst.open("wb") as f:
            shutil.copyfileobj(dedupe_overlay.file, f)
        job["inputs"]["dedupe_overlay"] = f"input/{dst.name}"

    billing = credits.pricing_preview(options)
    credits.reserve_for_job(user.id, job["id"], billing)
    job["billing"] = {
        "amount": billing["amount"],
        "label": billing["label"],
        "rule": billing["rule"],
        "status": "reserved",
    }
    jobstore.save(job)
    orchestrator.submit(job["id"])
    return {"id": job["id"], "billing": job["billing"], "credits": credits.account_payload(user)}


@app.get("/api/jobs")
def list_jobs(user: auth.CurrentUser = Depends(auth.get_current_user)):
    return jobstore.list_jobs(auth.list_owned_job_ids(user))


@app.get("/api/voices")
def list_voices():
    voices = []
    for language in ("en-US", "es-ES", "ja-JP", "ko-KR", "fr-FR", "pt-PT", "ru-RU", "de-DE", "zh-CN"):
        if settings.tts.zhuque_model == "qwen-audio-3.0-tts-plus":
            voices.extend([
                {"id": "qwen_warm_female", "name": "温暖叙事女声", "language": language, "provider": "zhuque"},
                {"id": "qwen_bright_male", "name": "明亮剧情男声", "language": language, "provider": "zhuque"},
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
    return job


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


@app.post("/api/jobs/{job_id}/retry")
def retry_failed_job(job_id: str, user: auth.CurrentUser = Depends(auth.get_current_user)):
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

    billing = credits.pricing_preview(job["options"])
    try:
        credits.reserve_for_job(user.id, job["id"], billing)
    except Exception:
        shutil.rmtree(jobstore.job_dir(job["id"]), ignore_errors=True)
        raise
    auth.bind_job(job["id"], user.id)
    job["billing"] = {
        "amount": billing["amount"],
        "label": billing["label"],
        "rule": billing["rule"],
        "status": "reserved",
    }
    jobstore.save(job)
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
            yield f"data: {json.dumps(job, ensure_ascii=False)}\n\n"
            if job["status"] in TERMINAL:
                break
            await asyncio.sleep(1.0)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


@app.get("/api/jobs/{job_id}/download")
def download(job_id: str, user: auth.CurrentUser = Depends(auth.get_current_user)):
    job = jobstore.load(job_id)
    if job is None or not job["artifacts"].get("final"):
        raise HTTPException(404, "成品尚未生成")
    auth.require_job_access(job_id, user)
    path = jobstore.job_dir(job_id) / job["artifacts"]["final"]
    return FileResponse(path, filename=f"clipflow_{job_id}.mp4", media_type="video/mp4")


@app.get("/api/jobs/{job_id}/artifact")
def artifact(job_id: str, name: str, user: auth.CurrentUser = Depends(auth.get_current_user)):
    auth.require_job_access(job_id, user)
    jdir = jobstore.job_dir(job_id).resolve()
    target = (jdir / name).resolve()
    if not str(target).startswith(str(jdir)) or not target.is_file():
        raise HTTPException(404, "产物不存在")
    return FileResponse(target, filename=target.name)


app.mount("/static", StaticFiles(directory=str(ROOT / "static")), name="static")


@app.get("/", response_class=HTMLResponse)
def index():
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    for name in ("app.js", "style.css"):
        version = hashlib.sha256((ROOT / "static" / name).read_bytes()).hexdigest()[:16]
        html = re.sub(r"/static/" + re.escape(name) + r'(?:\?v=[^"\s]*)?', f"/static/{name}?v={version}", html)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return (ROOT / "static" / "admin.html").read_text(encoding="utf-8")
