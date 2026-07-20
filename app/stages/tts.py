"""Generate narration audio with ElevenLabs and concatenate a full narration track."""
import json
import textwrap
from pathlib import Path

import requests

from .. import ffmpeg_util, jobstore
from ..config import settings


VOICE_PRESETS = {
    # First v2.2 pass: expose language-specific presets while reusing stable
    # multilingual voices. Dedicated locale voices can replace these IDs later.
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
    "th_female": "21m00Tcm4TlvDq8ikWAM",
    "th_male": "pNInz6obpgDQGcFmaJgB",
}


def _voice_id(job: dict) -> str:
    selected = str(job["options"].get("narrator_voice") or settings.tts.default_voice)
    return VOICE_PRESETS.get(selected, selected)


def _headers() -> dict:
    return {
        "xi-api-key": settings.tts.api_key,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }


def _synthesize(text: str, voice_id: str, out: Path) -> None:
    resp = requests.post(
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


def _wrap_subtitle(text: str, language: str) -> str:
    if language in {"ja-JP", "ko-KR", "th-TH"}:
        return "\n".join(textwrap.wrap(text, width=18, break_long_words=True))
    return "\n".join(textwrap.wrap(text, width=42, break_long_words=True))


def _write_srt(lines: list[dict], out: Path, language: str) -> None:
    blocks = []
    cursor = 0.0
    for i, line in enumerate(lines, start=1):
        duration = float(line.get("duration") or 0)
        start, end = cursor, cursor + duration
        text = str(line.get("text") or "").strip()
        wrapped = _wrap_subtitle(text, language)
        blocks.append(f"{i}\n{_srt_time(start)} --> {_srt_time(end)}\n{wrapped}\n")
        line["subtitle_start"] = round(start, 3)
        line["subtitle_end"] = round(end, 3)
        cursor = end
    out.write_text("\n".join(blocks), encoding="utf-8")


def run(job: dict, jdir: Path) -> None:
    if settings.tts.provider.lower() != "elevenlabs":
        raise RuntimeError("当前仅支持 ElevenLabs 配音")
    if not settings.tts.api_key:
        raise RuntimeError("缺少 ElevenLabs API Key,请在 config.toml [tts] 中配置 api_key")

    plan_path = job["artifacts"].get("narration_script")
    if not plan_path:
        raise RuntimeError("缺少对应语言解说稿")
    plan = json.loads((jdir / plan_path).read_text(encoding="utf-8"))
    language = str(plan.get("language") or job["options"].get("target_narration_language") or "en-US")
    lines = plan.get("lines") or []
    if not lines:
        raise RuntimeError("对应语言解说稿为空")

    work = jdir / "work"
    voice_id = _voice_id(job)
    audio_files = []
    kept_lines = []
    total = len(lines)
    target = float(job["options"].get("target_duration") or 30)
    hard_max = target * 1.15
    actual_total = 0.0
    for i, line in enumerate(lines):
        text = str(line.get("text") or "").strip()
        if not text:
            continue
        out = work / f"narration_{i:03d}.mp3"
        job["stages"]["tts"]["message"] = f"生成对应语言配音 {i + 1}/{total}"
        job["stages"]["tts"]["progress"] = int(i / max(total, 1) * 100)
        jobstore.save(job)
        _synthesize(text, voice_id, out)
        info = ffmpeg_util.probe(out)
        duration = round(float(info["duration"]), 3)
        if audio_files and actual_total + duration > hard_max:
            job["stages"]["tts"]["message"] = f"配音已按目标时长截断到 {actual_total:.1f}s"
            break
        if not audio_files and duration > hard_max:
            duration = round(hard_max, 3)
            job["stages"]["tts"]["message"] = f"首句配音超过上限,已按 {hard_max:.1f}s 裁切"
        line["audio"] = f"work/{out.name}"
        line["duration"] = duration
        audio_files.append(out)
        kept_lines.append(line)
        actual_total += duration

    if not audio_files:
        raise RuntimeError("未生成任何对应语言配音音频")
    full = work / "narration_full.mp3"
    _concat_audio(audio_files, full)
    full_info = ffmpeg_util.probe(full)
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
    out_json = work / "narration_tts.json"
    out_json.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    job["artifacts"]["tts"] = f"work/{out_json.name}"
    job["artifacts"]["narration_audio"] = f"work/{full.name}"
    job["artifacts"]["narration_subtitles"] = f"work/{subtitle_file.name}"
    job["stages"]["tts"]["message"] = f"配音 {len(audio_files)} 句,{full_info['duration']:.1f}s"
