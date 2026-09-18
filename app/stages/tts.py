"""Generate narration audio and concatenate a full narration track."""
import json
import tempfile
import time
from pathlib import Path

import requests

from .. import ffmpeg_util, jobstore
from ..config import settings
from . import zhuque_client


class NarrationLengthError(RuntimeError):
    """A valid synthesis cannot fit the target at a natural playback speed."""

    def __init__(self, message: str, duration_ratio: float = 1.0):
        super().__init__(message)
        self.duration_ratio = duration_ratio


HTTP = requests.Session()
HTTP.trust_env = False


VOICE_PRESETS = {
    # ElevenLabs fallback presets.
    "english_female": "21m00Tcm4TlvDq8ikWAM",
    "english_male": "pNInz6obpgDQGcFmaJgB",
    "en_female": "21m00Tcm4TlvDq8ikWAM",
    "en_male": "pNInz6obpgDQGcFmaJgB",
    "es_female": "21m00Tcm4TlvDq8ikWAM",
    "es_male": "pNInz6obpgDQGcFmaJgB",
    "ja_female": "21m00Tcm4TlvDq8ikWAM",
    "ja_male": "pNInz6obpgDQGcFmaJgB",
    "ko_female": "21m00Tcm4TlvDq8ikWAM",
    "ko_male": "pNInz6obpgDQGcFmaJgB",
    "fr_female": "21m00Tcm4TlvDq8ikWAM",
    "fr_male": "pNInz6obpgDQGcFmaJgB",
    # Qwen3-TTS Flash voice presets shown in the 8001 test UI.
    "qwen_jennifer": "Jennifer",
    "qwen_aiden": "Aiden",
    "qwen_neil": "Neil",
    "qwen_elias": "Elias",
    "qwen_ryan": "Ryan",
    "qwen_katerina": "Katerina",
    "qwen_chelsie": "Chelsie",
    "qwen_dylan": "Dylan",
    "qwen_jada": "Jada",
    "qwen_sunny": "Sunny",
    "qwen_ethan": "Ethan",
    "qwen_serena": "Serena",
    "qwen_maia": "Maia",
    "qwen_bellona": "Bellona",
    "qwen_eldric": "Eldric Sage",
    # Legacy selections are not shown in the UI. Keep them unmapped so stale
    # cached forms fail clearly instead of silently switching voices.
    "qwen_andre": "Andre",
    "qwen_cherry": "Cherry",
}


def _voice_id(job: dict, provider: str = "") -> str:
    selected = str(job["options"].get("narrator_voice") or settings.tts.default_voice)
    if (provider or settings.tts.provider).lower() == "zhuque":
        return selected
    return VOICE_PRESETS.get(selected, selected)


def _headers() -> dict:
    return {
        "xi-api-key": settings.tts.api_key,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }


LANGUAGE_TYPES = {
    "en-US": "English",
    "es-ES": "Spanish",
    "ja-JP": "Japanese",
    "ko-KR": "Korean",
    "fr-FR": "French",
    "pt-PT": "Portuguese",
    "ru-RU": "Russian",
    "de-DE": "German",
    "zh-CN": "Chinese",
}

ZHUQUE_LANGUAGE_CODES = {
    "en-US": "en",
    "es-ES": "es",
    "ja-JP": "ja",
    "ko-KR": "ko",
    "fr-FR": "fr",
    "pt-PT": "pt",
    "ru-RU": "ru",
    "de-DE": "de",
    "zh-CN": "zh",
}

ZHUQUE_VOICE_PRESETS = {
    "voice_expressive": "English_expressive_narrator",
    "voice_magnetic": "English_magnetic_voiced_man",
    "voice_storyteller": "English_CaptivatingStoryteller",
    "voice_compelling_lady": "English_compelling_lady1",
    "voice_confident_woman": "English_ConfidentWoman",
    "voice_graceful_lady": "English_Graceful_Lady",
    # Backward compatibility for jobs submitted before the MiniMax migration.
    "qwen_jennifer": "English_CalmWoman",
    "qwen_aiden": "English_Trustworth_Man",
    "qwen_neil": "English_expressive_narrator",
    "qwen_ryan": "English_magnetic_voiced_man",
    "qwen_katerina": "English_Graceful_Lady",
    "qwen_elias": "English_compelling_lady1",
}

QWEN_AUDIO_VOICE_PRESETS = {
    "qwen_warm_female": "longanlingxin",
    "qwen_bright_male": "longanlufeng",
    # Keep old saved drafts usable after switching the local test task.
    "voice_expressive": "longanlufeng",
    "voice_magnetic": "longanlufeng",
    "voice_storyteller": "longanlufeng",
    "voice_compelling_lady": "longanlingxin",
    "voice_confident_woman": "longanlingxin",
    "voice_graceful_lady": "longanlingxin",
}

QWEN3_TTS_SUPPORTED = {"Chinese", "English", "German", "Portuguese", "Spanish", "Japanese", "Korean", "French", "Russian"}
ALIYUN_TTS_TIMEOUT = 240
ALIYUN_TTS_RETRIES = 2

STYLE_INSTRUCTIONS = {
    "suspense": "Maintain a controlled suspenseful tone, with clear narration and restrained tension.",
    "revenge": "Use a crisp, confident short-drama recap tone with momentum, but avoid exaggerated acting.",
    "romance": "Use a warm, emotional narrator tone, expressive but not overly dramatic.",
    "fast": "Use a clear, energetic short-video recap pace while keeping pronunciation smooth and natural.",
}

PERSPECTIVE_INSTRUCTIONS = {
    "third_person": "Read as an outside narrator. Keep the delivery formal, stable, and documentary-like.",
    "first_person": "Read as the heroine or protagonist telling her own story. Keep emotion controlled and coherent.",
}

LANGUAGE_INSTRUCTIONS = {
    "English": "Use natural American English pacing. Avoid odd pauses between words. Do not overperform.",
    "Spanish": "Use clear neutral Spanish pacing and smooth sentence flow.",
    "Japanese": "Use a stable narration style with natural Japanese phrasing and moderate pace.",
    "Korean": "Use a stable narration style with natural Korean phrasing and moderate pace.",
    "French": "Use clear neutral French pacing and smooth sentence flow.",
    "Portuguese": "Use clear neutral Portuguese pacing and smooth sentence flow.",
    "Russian": "Use clear neutral Russian pacing and smooth sentence flow.",
    "German": "Use clear neutral German pacing and smooth sentence flow.",
    "Chinese": "Use clear, stable Chinese narration with moderate pace and controlled emotion.",
}


def _qwen_instruction(job: dict, language_type: str) -> str:
    opts = job.get("options") or {}
    style = str(opts.get("narration_style") or "suspense")
    perspective = str(opts.get("narration_perspective") or "third_person")
    parts = [
        "Read in a polished short-drama narrator style.",
        "Prioritize clarity, smooth rhythm, and professional narration over casual conversational acting.",
        LANGUAGE_INSTRUCTIONS.get(language_type, "Use clear neutral narration with smooth sentence flow."),
        STYLE_INSTRUCTIONS.get(style, STYLE_INSTRUCTIONS["suspense"]),
        PERSPECTIVE_INSTRUCTIONS.get(perspective, PERSPECTIVE_INSTRUCTIONS["third_person"]),
        "Keep pauses short and natural. Avoid unnatural word-by-word spacing.",
    ]
    return " ".join(parts)


def _synthesize_elevenlabs(text: str, voice_id: str, out: Path) -> dict:
    resp = HTTP.post(
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
        headers=_headers(),
        json={
            "text": text,
            "model_id": settings.tts.model or "eleven_multilingual_v2",
            "voice_settings": {
                "stability": 0.45,
                "similarity_boost": 0.8,
                "style": 0.25,
                "use_speaker_boost": True,
            },
        },
        timeout=120,
    )
    if resp.status_code >= 400:
        try:
            detail = json.dumps(resp.json(), ensure_ascii=False)[:500]
        except ValueError:
            detail = resp.text[:500]
        raise RuntimeError(f"ElevenLabs API {resp.status_code}: {detail}")
    out.write_bytes(resp.content)
    return {
        "provider": "elevenlabs",
        "model": settings.tts.model or "eleven_multilingual_v2",
        "voice": voice_id,
        "characters": len(text),
    }


def _dashscope_key() -> str:
    return settings.dashscope_api_key or settings.llm.api_key or settings.tts.api_key


def _synthesize_aliyun_qwen(text: str, language: str, voice: str, out: Path, job: dict) -> dict:
    api_key = _dashscope_key()
    if not api_key:
        raise RuntimeError("缺少阿里云百炼 API Key，无法测试阿里 TTS")
    language_type = LANGUAGE_TYPES.get(language, "English")
    if language_type not in QWEN3_TTS_SUPPORTED:
        raise RuntimeError(f"{settings.tts.aliyun_model} 暂不支持 {language_type} 系统音色")

    model = "qwen3-tts-flash"
    qwen_input = {
        "text": text,
        "voice": voice or settings.tts.aliyun_voice or "Neil",
        "language_type": language_type,
    }

    last_exc: Exception | None = None
    resp = None
    for attempt in range(ALIYUN_TTS_RETRIES + 1):
        try:
            resp = HTTP.post(
                "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={"model": model, "input": qwen_input},
                timeout=ALIYUN_TTS_TIMEOUT,
            )
            break
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_exc = exc
            if attempt >= ALIYUN_TTS_RETRIES:
                raise RuntimeError(
                    f"Aliyun TTS 请求超时/连接失败,已重试 {attempt + 1} 次: {exc}"
                ) from exc
            time.sleep(1.5 * (attempt + 1))
    if resp is None:
        raise RuntimeError(f"Aliyun TTS 请求失败: {last_exc}")
    if resp.status_code >= 400:
        try:
            detail = json.dumps(resp.json(), ensure_ascii=False)[:500]
        except ValueError:
            detail = resp.text[:500]
        raise RuntimeError(f"Aliyun TTS API {resp.status_code}: {detail}")
    data = resp.json()
    audio_url = (((data.get("output") or {}).get("audio") or {}).get("url") or "").strip()
    if not audio_url:
        raise RuntimeError(f"Aliyun TTS 未返回音频 URL: {json.dumps(data, ensure_ascii=False)[:500]}")

    wav_resp = HTTP.get(audio_url, timeout=ALIYUN_TTS_TIMEOUT)
    if wav_resp.status_code >= 400:
        raise RuntimeError(f"Aliyun TTS 音频下载失败: HTTP {wav_resp.status_code}")

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp.write(wav_resp.content)
        tmp_path = Path(tmp.name)
    try:
        ffmpeg_util.run(
            ["-i", str(tmp_path), "-vn", "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", str(out)],
            desc="阿里 TTS 音频转码",
        )
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass

    usage = data.get("usage") or {}
    return {
        "provider": "aliyun",
        "model": model,
        "voice": voice or settings.tts.aliyun_voice or "Neil",
        "language_type": language_type,
        "characters": usage.get("characters", len(text)),
        "request_id": data.get("request_id", ""),
    }


def _find_audio_url(value) -> str:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("http://") or stripped.startswith("https://"):
            return stripped
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return ""
        return _find_audio_url(parsed)
    if isinstance(value, list):
        for item in value:
            found = _find_audio_url(item)
            if found:
                return found
        return ""
    if isinstance(value, dict):
        for key in ("audio_url", "url", "audio", "file_url", "download_url"):
            found = _find_audio_url(value.get(key))
            if found:
                return found
        for key in ("audios", "extra", "result", "data", "output"):
            found = _find_audio_url(value.get(key))
            if found:
                return found
    return ""


def _synthesize_zhuque_tts(
    text: str,
    language: str,
    voice: str,
    out: Path,
    job: dict,
    line_index: int | None = None,
) -> dict:
    task_code = settings.zhuque.tts_task_code
    if not zhuque_client.configured(task_code):
        raise RuntimeError("缺少朱雀 TTS 配置: ZHUQUE_TTS_TASK_CODE / ZHUQUE_BASE_URL / ZHUQUE_STREAM_ID")

    voice_name = voice or settings.tts.default_voice
    model = settings.tts.zhuque_model or "speech2.8-hd"
    is_qwen_audio = model == "qwen-audio-3.0-tts-plus"
    if is_qwen_audio:
        voice_id = QWEN_AUDIO_VOICE_PRESETS.get(voice_name, voice_name)
        if voice_id not in {"longanlingxin", "longanlufeng"}:
            voice_id = "longanlingxin"
    else:
        voice_id = ZHUQUE_VOICE_PRESETS.get(voice_name, "English_expressive_narrator")
    gender = {
        "English_magnetic_voiced_man": "男",
        "English_compelling_lady1": "女",
        "English_ConfidentWoman": "女",
        "English_Graceful_Lady": "女",
        "English_CalmWoman": "女",
        "English_Trustworth_Man": "男",
    }.get(voice_id, "")
    accepted_task = {}

    def record_accepted_task(task_no: str, client_request_id: str) -> None:
        accepted_task.update({"task_no": task_no, "client_request_id": client_request_id})
        tasks = job.setdefault("external_tasks", {}).setdefault("zhuque_tts", [])
        record = {
            "task_no": task_no,
            "client_request_id": client_request_id,
            "line_index": line_index,
            "status": "submitted",
            "submitted_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        if not any(item.get("task_no") == task_no for item in tasks):
            tasks.append(record)
        jobstore.save(job)

    result = zhuque_client.call_audio_task(
        task_code,
        text,
        speed="1.0",
        voice_id=voice_id,
        vol="60" if is_qwen_audio else "1.0",
        text_lang=ZHUQUE_LANGUAGE_CODES.get(language, "en"),
        gender=gender,
        emo_vec="calm",
        pitch_rate=1 if is_qwen_audio else 0,
        output_audio_format="wav",
        extra_json={"funcut_language": language, "funcut_voice_preset": voice_name},
        parameter_schema="qwen_audio_3" if is_qwen_audio else "legacy",
        on_task_accepted=record_accepted_task,
    )
    if accepted_task:
        for item in job.get("external_tasks", {}).get("zhuque_tts", []):
            if item.get("task_no") == accepted_task["task_no"]:
                item["status"] = "completed"
                item["completed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                break
        jobstore.save(job)
    audio_url = _find_audio_url(result)
    if not audio_url:
        raise RuntimeError(f"Zhuque TTS 未返回音频 URL: {json.dumps(result, ensure_ascii=False)[:500]}")

    audio_resp = HTTP.get(audio_url, timeout=settings.zhuque.timeout)
    if audio_resp.status_code >= 400:
        raise RuntimeError(f"Zhuque TTS 音频下载失败: HTTP {audio_resp.status_code}")

    suffix = ".mp3"
    content_type = (audio_resp.headers.get("Content-Type") or "").lower()
    if "wav" in content_type or audio_url.lower().split("?")[0].endswith(".wav"):
        suffix = ".wav"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(audio_resp.content)
        tmp_path = Path(tmp.name)
    try:
        audio_codec = (
            ["-c:a", "pcm_s16le"]
            if out.suffix.lower() == ".wav"
            else ["-c:a", "libmp3lame", "-b:a", "192k"]
        )
        ffmpeg_util.run(
            ["-i", str(tmp_path), "-vn", "-ar", "44100", "-ac", "2",
             *audio_codec, str(out)],
            desc="朱雀 TTS 音频转码",
        )
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass

    return {
        "provider": "zhuque",
        "model": model,
        "task_code": task_code,
        "voice": voice_name,
        "voice_id": voice_id,
        "language": language,
        "characters": len(text),
        "audio_duration": result.get("audio_duration"),
        "audio_size_mb": result.get("audio_size_mb"),
        "task_no": result.get("task_no", ""),
    }


def _synthesize(
    text: str,
    language: str,
    voice_id: str,
    out: Path,
    job: dict,
    line_index: int | None = None,
) -> dict:
    if settings.tts.provider.lower() == "zhuque":
        return _synthesize_zhuque_tts(text, language, voice_id, out, job, line_index)
    return _synthesize_aliyun_qwen(text, language, voice_id, out, job)


def _concat_audio(files: list[Path], out: Path) -> None:
    concat = out.parent / "narration_concat.txt"
    concat.write_text("\n".join(f"file '{f.name}'" for f in files), encoding="utf-8")
    ffmpeg_util.run(
        ["-f", "concat", "-safe", "0", "-i", str(concat), "-c", "copy", str(out)],
        desc="拼接对应语言解说音频",
    )


def _srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1_000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _write_srt(lines: list[dict], out: Path, language: str) -> None:
    blocks = []
    cursor = 0.0
    for i, line in enumerate(lines, start=1):
        duration = float(line.get("duration") or 0)
        start, end = cursor, cursor + duration
        text = str(line.get("text") or "").strip()
        # Keep exactly the text sent to TTS here. Visual wrapping and paging
        # happen once in the renderer so line breaks can never alter words.
        subtitle_text = " ".join(text.split())
        blocks.append(f"{i}\n{_srt_time(start)} --> {_srt_time(end)}\n{subtitle_text}\n")
        line["subtitle_start"] = round(start, 3)
        line["subtitle_end"] = round(end, 3)
        cursor = end
    out.write_text("\n".join(blocks), encoding="utf-8")


def run(job: dict, jdir: Path) -> None:
    from . import narration_script, script
    for attempt in range(2):
        try:
            _run(job, jdir)
            return
        except (NarrationLengthError, script.NarrationFootageError) as exc:
            if attempt:
                if isinstance(exc, script.NarrationFootageError):
                    raise RuntimeError("解说安全画面不足：自动重新选段后仍无法覆盖配音，请增加相关素材或缩短目标时长") from exc
                raise RuntimeError("解说配音时长未达标：自动调整文案后仍未满足目标时长，请缩短时长或更换素材") from exc
            job["stages"]["tts"]["message"] = "配音时长或安全画面不足，正在调整文案并重新配音"
            jobstore.save(job)
            spoken_target = None
            if isinstance(exc, NarrationLengthError):
                prior = json.loads((jdir / job["artifacts"]["narration_script"]).read_text(encoding="utf-8"))
                units = sum(narration_script._spoken_units(str(line.get("text") or ""), prior.get("language", "en-US"))
                            for line in prior.get("lines", []))
                spoken_target = units * min(2.0, max(0.5, 1.0 / max(exc.duration_ratio, 0.01)))
            narration_script.run(job, jdir, length_feedback=str(exc), spoken_units_target=spoken_target)


def _fit_audio_duration(lines: list[dict], files: list[Path], target: float) -> str:
    """Fit with modest tempo changes, preserving all spoken lines and endings."""
    actual = sum(line["duration"] for line in lines)
    rate = actual / target
    if not 0.85 <= rate <= 1.15:
        raise NarrationLengthError(
            f"Actual synthesized audio is {actual:.2f}s for a {target:.2f}s target. "
            f"Rewrite to approximately {target / max(actual, 0.01):.2f} times the previous spoken length; "
            "keep the full ending and use shorter, natural sentences.", duration_ratio=rate,
        )
    if abs(actual - target) < 0.1:
        return ""
    for line, path in zip(lines, files):
        adjusted = path.with_name(path.stem + "_fit" + path.suffix)
        ffmpeg_util.run(["-i", str(path), "-af", f"atempo={rate:.8f}", str(adjusted)], desc="按目标时长调整解说语速")
        adjusted.replace(path)
        line["duration"] = round(float(ffmpeg_util.probe(path)["duration"]), 3)
    return f"已微调解说语速（{rate:.2f}倍），保留全部解说内容"


def _run(job: dict, jdir: Path) -> None:
    provider = settings.tts.provider.lower() or "aliyun"
    if provider == "zhuque":
        if not zhuque_client.configured(settings.zhuque.tts_task_code):
            raise RuntimeError("缺少朱雀 TTS 配置，无法生成配音")
    elif not _dashscope_key():
        raise RuntimeError("缺少阿里云百炼 API Key，无法测试阿里 TTS")

    plan_path = job["artifacts"].get("narration_script")
    if not plan_path:
        raise RuntimeError("missing narration script artifact")
    plan = json.loads((jdir / plan_path).read_text(encoding="utf-8"))
    language = str(plan.get("language") or job["options"].get("target_narration_language") or "en-US")
    lines = plan.get("lines") or []
    if not lines:
        raise RuntimeError("narration script is empty")

    work = jdir / "work"
    voice_id = _voice_id(job, provider)
    audio_files = []
    kept_lines = []
    total = len(lines)
    target = float(job["options"].get("target_duration") or 30)
    hard_max = target * 1.15
    tts_meta = []
    audio_suffix = ".wav" if provider == "zhuque" else ".mp3"
    for i, line in enumerate(lines):
        text = str(line.get("text") or "").strip()
        if not text:
            continue
        out = work / f"narration_{i:03d}{audio_suffix}"
        job["stages"]["tts"]["message"] = f"生成对应语言配音 {i + 1}/{total}"
        job["stages"]["tts"]["progress"] = int(i / max(total, 1) * 100)
        jobstore.save(job)
        meta = _synthesize(text, language, voice_id, out, job, i)
        info = ffmpeg_util.probe(out)
        duration = round(float(info["duration"]), 3)
        line["audio"] = f"work/{out.name}"
        line["duration"] = duration
        line["tts_provider"] = meta.get("provider", provider)
        line["tts_model"] = meta.get("model", "")
        audio_files.append(out)
        kept_lines.append(line)
        tts_meta.append(meta)
        # Count every successful synthesis, including attempts later rewritten.
        usage_prefix = "zhuque_tts" if provider == "zhuque" else "aliyun_tts"
        jobstore.add_usage(job, f"{usage_prefix}_requests", 1)
        jobstore.add_usage(job, f"{usage_prefix}_characters", int(meta.get("characters") or 0))
        jobstore.add_usage(job, f"{usage_prefix}_audio_seconds", duration)

    if not audio_files:
        raise RuntimeError("未生成任何对应语言配音音频")
    tempo_note = _fit_audio_duration(kept_lines, audio_files, target)
    full = work / f"narration_full{audio_suffix}"
    _concat_audio(audio_files, full)
    full_info = ffmpeg_util.probe(full)
    if not target * 0.9 <= float(full_info["duration"]) <= target * 1.15:
        raise NarrationLengthError(f"Actual combined audio is {full_info['duration']:.2f}s for a {target:.2f}s target; revise the spoken length.",
                                   duration_ratio=float(full_info["duration"]) / target)
    subtitle_file = work / "narration_subtitles.srt"
    _write_srt(kept_lines, subtitle_file, language)
    plan["lines"] = kept_lines
    plan["audio"] = f"work/{full.name}"
    plan["subtitles"] = f"work/{subtitle_file.name}"
    plan["audio_duration"] = round(float(full_info["duration"]), 3)
    plan["target_duration"] = target
    plan["max_duration"] = round(hard_max, 3)
    plan["voice"] = job["options"].get("narrator_voice") or settings.tts.default_voice
    plan["voice_preset"] = plan["voice"]
    actual_providers = sorted({str(item.get("provider") or "") for item in tts_meta if item.get("provider")})
    actual_models = sorted({str(item.get("model") or "") for item in tts_meta if item.get("model")})
    plan["tts_provider"] = "+".join(actual_providers) or settings.tts.provider
    plan["tts_model"] = "+".join(actual_models) or (
        settings.tts.aliyun_model
    )
    plan["tts_config_provider"] = settings.tts.provider
    plan["tts_config_model"] = settings.tts.zhuque_model if provider == "zhuque" else settings.tts.aliyun_model
    plan["tts_requests"] = len(tts_meta)
    plan["tts_characters"] = sum(int(item.get("characters") or 0) for item in tts_meta)
    plan["tts_meta"] = tts_meta
    out_json = work / "narration_tts.json"
    out_json.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    job["artifacts"]["tts"] = f"work/{out_json.name}"
    job["artifacts"]["narration_audio"] = f"work/{full.name}"
    job["artifacts"]["narration_subtitles"] = f"work/{subtitle_file.name}"
    job["stages"]["tts"]["message"] = f"配音 {len(audio_files)} 句,{full_info['duration']:.1f}s" + (f"；{tempo_note}" if tempo_note else "")
    from . import script
    script._narration_segments(job, jdir)
