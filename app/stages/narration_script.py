"""Generate multilingual short-drama narration lines from subtitle timelines."""
import json
import re
from pathlib import Path

import requests

from .. import jobstore
from ..config import settings

MAX_RETRIES = 2
_SRT_TIME = re.compile(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})")


STYLE_LABELS = {
    "suspense": "suspenseful drama recap",
    "revenge": "fast-paced revenge drama recap",
    "romance": "emotional romance drama recap",
    "fast": "fast-paced short drama recap",
}

LANGUAGE_LABELS = {
    "en-US": {"name": "English", "locale": "en-US", "words_per_second": 2.35, "line_rule": "8-22 English words"},
    "es-ES": {"name": "Spanish", "locale": "es-ES", "words_per_second": 2.25, "line_rule": "8-20 Spanish words"},
    "ja-JP": {"name": "Japanese", "locale": "ja-JP", "words_per_second": 2.1, "line_rule": "one concise Japanese sentence"},
    "ko-KR": {"name": "Korean", "locale": "ko-KR", "words_per_second": 2.15, "line_rule": "one concise Korean sentence"},
    "fr-FR": {"name": "French", "locale": "fr-FR", "words_per_second": 2.2, "line_rule": "8-20 French words"},
    "th-TH": {"name": "Thai", "locale": "th-TH", "words_per_second": 2.0, "line_rule": "one concise Thai sentence"},
}


PROMPT_TEMPLATE = """You are an expert editor for overseas short-drama recap videos.

The product UI is Chinese, but the final narration must be natural {language_name} for overseas short-video audiences.

Source policy:
- Use on-screen subtitles as the primary story source.
- The original audio may be Chinese, English, or another language. Do not rely on audio language.
- First understand the story from the subtitles, then write native {language_name} narration.
- Do not mechanically translate subtitle lines. Create punchy recap narration.

Task:
Create a {language_name} narration plan for a {target_seconds}-second short-drama recap video.
Style: {style}
Output language: {language_name} ({language_code})

Rules:
1. Output JSON only.
2. Each line must map to one source video time range.
3. Put a strong hook first when possible.
4. Each narration line should be {line_rule}.
5. Keep source ranges valid and useful for editing.
6. Prefer conflict, reversal, betrayal, secret identity, emotional breakdown, or cliffhanger moments.
7. The "text" field must be written in {language_name}, not English unless the target language is English.

JSON format:
{{
  "language": "{language_code}",
  "style": "{style}",
  "summary": "one sentence story summary in {language_name}",
  "lines": [
    {{
      "video": 0,
      "source_start": 12.4,
      "source_end": 18.8,
      "text": "native target-language narration line",
      "role": "hook",
      "emotion": "suspense"
    }}
  ]
}}

Subtitle timeline:
{subtitles}
"""


def _sec(match: tuple[str, str, str, str]) -> float:
    return int(match[0]) * 3600 + int(match[1]) * 60 + int(match[2]) + int(match[3]) / 1000


def _srt_to_prompt_lines(srt_text: str, video_index: int) -> str:
    lines = []
    blocks = re.split(r"\n\s*\n", srt_text.strip())
    for block in blocks:
        rows = [r.strip() for r in block.splitlines() if r.strip()]
        if len(rows) < 3:
            continue
        times = _SRT_TIME.findall(rows[1])
        if len(times) < 2:
            continue
        start, end = _sec(times[0]), _sec(times[1])
        text = " ".join(rows[2:])
        lines.append(f"[video {video_index} {start:.1f}-{end:.1f}] {text}")
    return "\n".join(lines)


def _call_llm(prompt: str) -> dict:
    resp = requests.post(
        f"{settings.llm.base_url}/chat/completions",
        headers={
            "Authorization": f"Bearer {settings.llm.api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": settings.llm.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": settings.llm.max_tokens,
            "temperature": 0.75,
            "response_format": {"type": "json_object"},
        },
        timeout=settings.llm.timeout,
    )
    if resp.status_code >= 400:
        try:
            detail = json.dumps(resp.json().get("error") or {}, ensure_ascii=False)[:300]
        except ValueError:
            detail = resp.text[:300]
        raise RuntimeError(f"LLM API {resp.status_code}: {detail}")
    return json.loads(resp.json()["choices"][0]["message"]["content"])


def _validate(plan: dict, media: list[dict], target: float) -> list[str]:
    problems = []
    lines = plan.get("lines")
    if not isinstance(lines, list) or not lines:
        return ["lines is empty"]
    total = 0.0
    for i, line in enumerate(lines):
        if not isinstance(line, dict):
            problems.append(f"lines[{i}] is not an object")
            continue
        text = str(line.get("text") or "").strip()
        if not text:
            problems.append(f"lines[{i}].text is empty")
        vi = line.get("video")
        if not isinstance(vi, int) or vi < 0 or vi >= len(media):
            problems.append(f"lines[{i}].video is invalid: {vi!r}")
            continue
        try:
            start = float(line["source_start"])
            end = float(line["source_end"])
        except (KeyError, TypeError, ValueError):
            problems.append(f"lines[{i}] has invalid source_start/source_end")
            continue
        if not (0 <= start < end <= float(media[vi]["duration"]) + 0.5):
            problems.append(f"lines[{i}] time range is out of bounds")
        dur = end - start
        if dur < 0.8:
            problems.append(f"lines[{i}] source range is too short")
        total += dur
    if total < target * 0.45:
        problems.append(f"selected source duration is too short: {total:.1f}s")
    return problems


def run(job: dict, jdir: Path) -> None:
    srt_map = job["artifacts"].get("subtitles") or {}
    parts = []
    for key in sorted(srt_map, key=int):
        text = (jdir / srt_map[key]).read_text(encoding="utf-8")
        lines = _srt_to_prompt_lines(text, int(key))
        if lines:
            parts.append(lines)
    if not parts:
        raise RuntimeError("没有识别到可用于生成对应语言解说的字幕文本")

    opts = job["options"]
    target = float(opts.get("target_duration") or 30)
    language_code = opts.get("target_narration_language") or "en-US"
    language = LANGUAGE_LABELS.get(language_code, LANGUAGE_LABELS["en-US"])
    min_words = max(35, int(target * language["words_per_second"] * 0.85))
    max_words = max(45, int(target * language["words_per_second"] * 1.15))
    style = STYLE_LABELS.get(opts.get("narration_style"), STYLE_LABELS["suspense"])
    prompt = PROMPT_TEMPLATE.format(
        target_seconds=int(target),
        style=style,
        language_name=language["name"],
        language_code=language["locale"],
        line_rule=language["line_rule"],
        subtitles="\n".join(parts),
    )
    prompt += (
        f"\n\nLength control:\n"
        f"- The final narration audio must fit about {target:.0f} seconds.\n"
        f"- Write about {min_words}-{max_words} total target-language words or equivalent spoken length.\n"
        f"- Prefer fewer, punchier lines over long explanations.\n"
        f"- Do not exceed {max_words} total target-language words or equivalent spoken length."
    )

    last_problems: list[str] = []
    for attempt in range(MAX_RETRIES + 1):
        job["stages"]["narration_script"]["message"] = f"生成对应语言解说稿 {attempt + 1}/{MAX_RETRIES + 1}"
        jobstore.save(job)
        attempt_prompt = prompt
        if last_problems:
            attempt_prompt += "\n\nFix these validation problems:\n- " + "\n- ".join(last_problems[:6])
        try:
            plan = _call_llm(attempt_prompt)
        except (json.JSONDecodeError, KeyError) as exc:
            last_problems = [f"LLM did not return valid JSON: {exc}"]
            continue
        last_problems = _validate(plan, job["media"], target)
        if not last_problems:
            plan["language"] = language["locale"]
            plan["language_name"] = language["name"]
            out = jdir / "work" / "narration_script.json"
            out.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
            job["artifacts"]["narration_script"] = "work/narration_script.json"
            job["stages"]["narration_script"]["message"] = f"对应语言解说 {len(plan['lines'])} 句"
            return
    raise RuntimeError("对应语言解说稿校验未通过: " + "; ".join(last_problems[:5]))
