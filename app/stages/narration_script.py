"""Generate multilingual short-drama narration lines from subtitle timelines."""
import json
import math
import re
from pathlib import Path

from .. import jobstore
from ..audio_options import narration_speed
from ..config import settings
from . import safety_audit, zhuque_client
from .http_session import WorkerSession
from .llm_json import parse_json_object


HTTP = WorkerSession()

MAX_RETRIES = 2
_SRT_TIME = re.compile(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})")
_CJK_TEXT = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_SAFETY_ERROR_MARKERS = ("data_inspection_failed", "inappropriate content", "内容安全", "安全拦截")


class LLMContentSafetyError(RuntimeError):
    pass


STYLE_LABELS = {
    "suspense": "suspenseful drama recap",
    "revenge": "fast-paced revenge drama recap",
    "romance": "emotional romance drama recap",
    "fast": "fast-paced short drama recap",
}

PERSPECTIVE_LABELS = {
    "third_person": {
        "name": "third-person narrator",
        "rule": "Use an outside narrator voice. Refer to characters as she/he/they, the heroine, the male lead, the Lu heir, or role-based descriptions. Do not use first-person narration except inside short quoted dialogue.",
    },
    "first_person": {
        "name": "first-person heroine POV",
        "rule": "Tell the recap from the core heroine/protagonist's point of view. Use I/me/my naturally and keep the same narrator identity throughout. Do not switch into another character's POV.",
    },
}

_FIRST_PERSON_RE = re.compile(r"\b(I|me|my|mine|myself|we|us|our|ours)\b", re.IGNORECASE)
_THIRD_PERSON_RE = re.compile(r"\b(she|her|hers|he|him|his|they|them|their|heroine|protagonist|woman|girl|wife|fiancee)\b", re.IGNORECASE)

LANGUAGE_LABELS = {
    "en-US": {"name": "English", "locale": "en-US", "words_per_second": 3.05, "line_rule": "10-24 English words"},
    "es-ES": {"name": "Spanish", "locale": "es-ES", "words_per_second": 2.85, "line_rule": "10-22 Spanish words"},
    "ja-JP": {"name": "Japanese", "locale": "ja-JP", "words_per_second": 3.2, "line_rule": "one clear Japanese sentence"},
    "ko-KR": {"name": "Korean", "locale": "ko-KR", "words_per_second": 3.0, "line_rule": "one clear Korean sentence"},
    "fr-FR": {"name": "French", "locale": "fr-FR", "words_per_second": 2.75, "line_rule": "10-22 French words"},
    "pt-PT": {"name": "Portuguese", "locale": "pt-PT", "words_per_second": 2.75, "line_rule": "10-22 Portuguese words"},
    "ru-RU": {"name": "Russian", "locale": "ru-RU", "words_per_second": 2.65, "line_rule": "10-20 Russian words"},
    "de-DE": {"name": "German", "locale": "de-DE", "words_per_second": 2.65, "line_rule": "10-20 German words"},
    "zh-CN": {"name": "Chinese", "locale": "zh-CN", "words_per_second": 4.2, "line_rule": "one clear Chinese sentence"},
}


def _language_settings(code: str) -> dict:
    language = dict(LANGUAGE_LABELS.get(code, LANGUAGE_LABELS["en-US"]))
    # Oct 30 live Qwen synthesis measured 2.4-2.7 English words/sec. The old
    # 3.05 estimate overfilled short clips before audio could be fitted.
    if (code == "en-US" and settings.tts.provider.lower() == "zhuque"
            and settings.tts.zhuque_model == "qwen-audio-3.0-tts-plus"):
        language["words_per_second"] = 2.6
    return language


def _budget_line_count(target: float, minimum: int) -> int:
    return max(1, min(math.ceil(target / 8.0), max(1, minimum // 6)))


def _budget_line_rule(target: float, minimum: int, maximum: int) -> str:
    count = _budget_line_count(target, minimum)
    low, high = max(1, minimum // count), math.ceil(maximum / count)
    return (f"Use {count} narration lines in total, approximately {low}-{high} "
            f"target-language words/characters per line. The total across ALL lines "
            f"must remain {minimum}-{maximum}; preserve the final story hook.")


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
Narration perspective: {perspective_name}
Perspective rule: {perspective_rule}
Output language: {language_name} ({language_code})

Rules:
1. Output JSON only.
2. Each line must map to one source video time range.
3. Put a strong hook first when possible.
4. Each narration line should be {line_rule}.
5. Keep source ranges valid and useful for editing.
6. Prefer conflict, reversal, betrayal, secret identity, emotional breakdown, or cliffhanger moments.
7. The "text" field must be written in {language_name}, not English unless the target language is English.
8. If source subtitles contain Chinese names, company names, or places, romanize them or replace them with natural {language_name} descriptions such as "the heroine", "the Lu heir", or "the Qiao family business".
9. Use the natural writing system of the target language. Japanese may contain Kanji. For languages other than Chinese and Japanese, translate or romanize Chinese source names in "summary" and line "text".
10. Keep the narration perspective consistent across all lines. Do not mix first-person and third-person narration.
11. Make the final narration suitable for public short-video platforms. Avoid graphic violence, explicit sexual wording, hate, self-harm, illegal instructions, or real-person harassment. When the source contains risky content, summarize it in neutral drama terms.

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


def _sanitize_subtitle_lines(text: str) -> str:
    """Reduce policy-triggering wording while preserving story structure."""
    replacements = {
        "强奸": "严重伤害",
        "強奸": "严重伤害",
        "性侵": "严重伤害",
        "裸": "私密",
        "床戏": "亲密冲突",
        "自杀": "崩溃",
        "杀人": "伤害他人",
        "杀了": "伤害了",
        "杀死": "伤害",
        "血腥": "激烈",
        "尸体": "现场",
        "毒品": "违禁物",
        "吸毒": "接触违禁物",
        "rape": "serious harm",
        "raped": "serious harm",
        "naked": "private",
        "suicide": "breakdown",
        "kill": "hurt",
        "murder": "crime",
        "corpse": "scene",
        "drug": "restricted item",
    }
    cleaned = text
    for src, dst in replacements.items():
        cleaned = re.sub(re.escape(src), dst, cleaned, flags=re.IGNORECASE)
    return cleaned


def _safety_prompt(prompt: str) -> str:
    cleaned = _sanitize_subtitle_lines(prompt)
    return (
        "Safety rewrite mode:\n"
        "The source drama may contain intense conflict. Do not repeat graphic, explicit, or policy-sensitive wording. "
        "First internally convert risky source wording into neutral plot descriptions, then produce a compliant recap. "
        "Keep all output suitable for public short-video platforms.\n\n"
        + cleaned
    )


def _call_llm(prompt: str) -> dict:
    resp = HTTP.post(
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
        message = f"LLM API {resp.status_code}: {detail}"
        if any(marker in message.lower() for marker in _SAFETY_ERROR_MARKERS):
            raise LLMContentSafetyError(message)
        raise RuntimeError(message)
    return parse_json_object(resp.json()["choices"][0]["message"]["content"])


def _call_zhuque(variables: dict) -> dict:
    prompt = str(variables.get("subtitle_timeline") or "")
    if variables.get("revision_instructions"):
        prompt += "\n" + str(variables["revision_instructions"])
    if variables.get("min_spoken_units") and variables.get("max_spoken_units"):
        prompt += (
            "\n\nMandatory length for this request: "
            f"{variables['target_duration_seconds']} seconds in {variables['target_language_name']}. "
            f"The TOTAL spoken text across ALL lines must contain {variables['min_spoken_units']}"
            f"-{variables['max_spoken_units']} target-language words/characters, NOT per line. "
            "Count only lines[].text, excluding the summary. Fit this total budget by expanding or "
            "compressing as requested in the measured feedback. Preserve the final story hook. "
            "Check the total before returning JSON; never pad with repeated or invented events."
        )
        if variables.get("target_language_code") == "en-US" and variables.get("target_spoken_units"):
            prompt += "\n\n" + _english_length_instructions(
                int(variables["target_spoken_units"]),
                int(variables["min_spoken_units"]),
                int(variables["max_spoken_units"]),
            )
    template_variables = dict(variables)
    template_variables["subtitle_timeline"] = "Use the subtitle timeline provided in the user prompt."
    max_tokens = 4000
    if variables.get("max_spoken_units") and variables.get("min_spoken_units"):
        # Long recaps need room for both spoken words and the per-line JSON
        # source ranges. A fixed 4000-token ceiling can truncate 5-10 min plans.
        maximum = int(variables["max_spoken_units"])
        line_count = _budget_line_count(float(variables["target_duration_seconds"]),
                                        int(variables["min_spoken_units"]))
        max_tokens = min(8192, max(4000, maximum * 2 + line_count * 56 + 512))
    return zhuque_client.call_text_task(
        settings.zhuque.narration_task_code,
        template_variables,
        prompt=prompt,
        thinking="disabled",
        max_tokens=max_tokens,
    )


def _spoken_units(text: str, language_code: str) -> int:
    if language_code in {"zh-CN", "ja-JP", "ko-KR"}:
        compact = re.sub(r"\s+", "", text)
        return len(compact)
    return len(re.findall(r"[^\W_]+(?:[-'’][^\W_]+)*", text, flags=re.UNICODE))


def _plan_spoken_units(plan: dict, language_code: str) -> int:
    lines = plan.get("lines")
    if not isinstance(lines, list):
        return 0
    return sum(_spoken_units(str(line.get("text") or ""), language_code)
               for line in lines if isinstance(line, dict))


def _english_length_instructions(preferred: int, minimum: int, maximum: int) -> str:
    return (
        f"English narration word budget: aim for {preferred} total English words; "
        f"the requested range is {minimum}-{maximum} words across all lines[].text combined. "
        "Do not aim for the upper limit. Reserve room for natural pauses and the final story hook. "
        "Count English words, not characters or model tokens; exclude summary and JSON metadata. "
        "Use concise complete sentences. Remove redundant setup, repeated facts and filler before "
        "removing any essential cause, reversal or consequence. Preserve the final story hook; "
        "do not truncate sentences or invent a different ending. Count the spoken words again "
        "before returning the complete JSON plan."
    )


def _english_revision_instructions(plan: dict, problems: list[str], language: dict,
                                   minimum: int, maximum: int, preferred: int) -> str:
    actual = _plan_spoken_units(plan, "en-US")
    estimate = actual / float(language["words_per_second"])
    if actual > maximum:
        operation = (
            f"Shorten/compress the previous draft from {actual} to about {preferred} words: "
            f"remove at least {actual - preferred} words to reach that target. "
            f"It is {actual - maximum} words above the requested maximum of {maximum}; "
            "do not repeat the overlong draft or add new story beats."
        )
    elif actual < minimum:
        operation = (
            f"Expand the previous draft from {actual} to about {preferred} words: "
            f"add approximately {preferred - actual} words using only facts supported by the subtitles. "
            "Do not pad with repeated sentences, invented events or a new ending."
        )
    else:
        operation = f"Keep the total close to {preferred} words while fixing the validation problems."
    return (
        "Revise the previous draft instead of generating a different story.\n"
        f"Previous draft spoken word count: {actual} English words; estimated speech: {estimate:.1f}s "
        f"at the planning rate of {language['words_per_second']} words/second (not measured audio).\n"
        f"{operation}\n"
        f"{_english_length_instructions(preferred, minimum, maximum)}\n"
        "Preserve the core facts, their causal order, the narrator perspective and the final story hook. "
        "Keep valid safe source ranges for retained story beats; change a range only if validation requires it.\n"
        "Validation problems:\n- " + "\n- ".join(problems[:6])
    )


def _revision_instructions(plan: dict, problems: list[str], language: dict,
                           minimum: int, maximum: int, preferred: int) -> str:
    if language["locale"] == "en-US":
        return _english_revision_instructions(plan, problems, language, minimum, maximum, preferred)
    actual = _plan_spoken_units(plan, language["locale"])
    unit = "characters" if language["locale"] in {"zh-CN", "ja-JP", "ko-KR"} else "words"
    if actual < minimum:
        operation = (f"Expand the previous draft from {actual} to about {preferred} {unit}; "
                     f"add approximately {max(0, preferred - actual)} {unit} using only supported story facts.")
    elif actual > maximum:
        operation = (f"Shorten/compress the previous draft from {actual} to about {preferred} {unit}; "
                     f"remove approximately {max(0, actual - preferred)} redundant {unit}.")
    else:
        operation = f"Keep about {preferred} {unit} while fixing the measured audio or source-range problems."
    return (
        "Revise this preceding accepted draft instead of inventing a different story.\n"
        f"Previous spoken text: {actual} {language['name']} {unit}. {operation}\n"
        f"Keep the total within {minimum}-{maximum} {unit}. Preserve the causal order, narrator perspective, "
        "complete sentences and the FULL final story hook/ending. Do not repeat content or invent events. "
        "Keep valid safe source ranges for retained story beats; change a range only when required.\n"
        "Measured audio/validation feedback:\n- " + "\n- ".join(problems[:6])
    )


def _record_attempt(journal: dict, out: Path, *, attempt: int, generation_round: int,
                    plan: dict | None, problems: list[str], language: dict,
                    minimum: int, maximum: int, preferred: int) -> None:
    units = _plan_spoken_units(plan, language["locale"]) if plan is not None else None
    journal["attempts"].append({
        "attempt": attempt,
        "generation_round": generation_round,
        "language": language["locale"],
        "spoken_units": units,
        "estimated_seconds": round(units / float(language["words_per_second"]), 2) if units is not None else None,
        "min_spoken_units": minimum,
        "max_spoken_units": maximum,
        "target_spoken_units": preferred,
        "status": "rejected" if problems else "accepted",
        "problems": list(problems),
        "plan": plan,
    })
    temporary = out.with_suffix(out.suffix + ".tmp")
    temporary.write_text(json.dumps(journal, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(out)


def _validate(plan: dict, media: list[dict], target: float, language_code: str = "en-US", perspective_code: str = "third_person", spoken_units_target: float | None = None) -> list[str]:
    problems = []
    lines = plan.get("lines")
    if not isinstance(lines, list) or not lines:
        return ["lines is empty"]
    total = 0.0
    spoken_units = 0
    reject_cjk = language_code not in {"zh-CN", "ja-JP"}
    summary = str(plan.get("summary") or "")
    if reject_cjk and _CJK_TEXT.search(summary):
        problems.append("summary contains Chinese characters; romanize or translate all names/terms")
    for i, line in enumerate(lines):
        if not isinstance(line, dict):
            problems.append(f"lines[{i}] is not an object")
            continue
        text = str(line.get("text") or "").strip()
        if not text:
            problems.append(f"lines[{i}].text is empty")
        if reject_cjk and _CJK_TEXT.search(text):
            problems.append(f"lines[{i}].text contains Chinese characters; romanize or translate all names/terms")
        spoken_units += _spoken_units(text, language_code)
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
    language = _language_settings(language_code)
    spoken_target_seconds = (spoken_units_target / language["words_per_second"]
                             if spoken_units_target else target)
    estimated_spoken_seconds = spoken_units / max(float(language["words_per_second"]), 0.1)
    # This is a prediction, not measured audio. Use the same natural tempo
    # envelope as TTS; the final decision is made from synthesized durations.
    if estimated_spoken_seconds < spoken_target_seconds * 0.85:
        min_units = math.ceil(spoken_target_seconds * float(language["words_per_second"]) * 0.9)
        problems.append(
            f"narration is too short: estimated {estimated_spoken_seconds:.1f}s for target {target:.0f}s; "
            f"write at least {min_units} target-language words/characters"
        )
    if estimated_spoken_seconds > spoken_target_seconds * 1.15:
        max_units = int(spoken_target_seconds * float(language["words_per_second"]) * 1.08)
        problems.append(
            f"narration is too long: estimated {estimated_spoken_seconds:.1f}s for target {target:.0f}s; "
            f"write no more than {max_units} target-language words/characters"
        )
    return problems


def _normalize_plan(plan: dict) -> tuple[dict, str]:
    """Coerce LLM JSON scalar types before validation and rendering."""
    fixed = dict(plan)
    lines = fixed.get("lines")
    if not isinstance(lines, list):
        return fixed, ""
    changed = False
    normalized_lines = []
    for line in lines:
        if not isinstance(line, dict):
            normalized_lines.append(line)
            continue
        normalized = dict(line)
        try:
            normalized["video"] = int(normalized["video"])
            normalized["source_start"] = round(float(normalized["source_start"]), 3)
            normalized["source_end"] = round(float(normalized["source_end"]), 3)
        except (KeyError, TypeError, ValueError):
            normalized_lines.append(line)
            continue
        if normalized != line:
            changed = True
        normalized_lines.append(normalized)
    fixed["lines"] = normalized_lines
    return fixed, "已自动修正 LLM 输出字段类型" if changed else ""


def run(job: dict, jdir: Path, length_feedback: str = "", spoken_units_target: float | None = None) -> None:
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
    language = _language_settings(language_code)
    speed = narration_speed(opts)
    language["words_per_second"] *= speed
    min_words = max(1, math.ceil(target * language["words_per_second"] * 0.9))
    max_words = max(min_words, int(target * language["words_per_second"] * 1.08))
    if spoken_units_target:
        min_words = max(1, math.ceil(spoken_units_target * 0.9))
        max_words = max(min_words, int(spoken_units_target * 1.08))
    preferred_words = min(max_words, max(min_words, round(
        spoken_units_target or target * language["words_per_second"])))
    line_rule = _budget_line_rule(target, min_words, max_words)
    style = STYLE_LABELS.get(opts.get("narration_style"), STYLE_LABELS["suspense"])
    perspective_code = opts.get("narration_perspective") or "third_person"
    if perspective_code not in PERSPECTIVE_LABELS:
        perspective_code = "third_person"
    perspective = PERSPECTIVE_LABELS[perspective_code]
    safety_exclusions = (safety_audit.exclusions_prompt(job, jdir)
                         if opts.get("enable_safety_audit") and opts.get("safety_action") == "auto_remove" else "")
    subtitle_timeline = "\n".join(parts)
    if safety_exclusions:
        subtitle_timeline += "\n\n" + safety_exclusions
    if length_feedback:
        subtitle_timeline += "\n\nPrevious audio/footage validation failed. Revise the script:\n" + length_feedback
    prompt = PROMPT_TEMPLATE.format(
        target_seconds=int(target),
        style=style,
        perspective_name=perspective["name"],
        perspective_rule=perspective["rule"],
        language_name=language["name"],
        language_code=language["locale"],
        line_rule=line_rule,
        subtitles=subtitle_timeline,
    )
    zhuque_variables = {
        "target_language_name": language["name"],
        "target_language_code": language["locale"],
        "target_duration_seconds": int(target),
        "narration_style": style,
        "narration_perspective_name": perspective["name"],
        "narration_perspective_rule": perspective["rule"],
        "line_rule": line_rule,
        "min_spoken_units": min_words,
        "max_spoken_units": max_words,
        "subtitle_timeline": subtitle_timeline,
    }
    zhuque_variables["target_spoken_units"] = preferred_words
    prompt += (
        f"\n\nLength control:\n"
        f"- The final narration audio must fit about {target:.0f} seconds.\n"
        f"- Write {min_words}-{max_words} total target-language words/characters or equivalent spoken length.\n"
        f"- This word-count target is mandatory; do not return a short recap.\n"
        f"- Use enough lines to fill the requested duration while keeping each line natural.\n"
        f"- Do not exceed {max_words} total target-language words/characters or equivalent spoken length."
    )
    if language_code == "en-US":
        prompt += "\n\n" + _english_length_instructions(preferred_words, min_words, max_words)

    # Keep rejected drafts as well as accepted ones, including later rewrites
    # based on measured TTS duration. No credentials or signed media URLs here.
    attempts_path = jdir / "work" / "narration_attempts.json"
    journal = {"version": 1, "attempts": []}
    if attempts_path.exists():
        journal = json.loads(attempts_path.read_text(encoding="utf-8"))
    generation_round = 1 + max((int(item.get("generation_round", 1))
                               for item in journal["attempts"]), default=0)

    def record_attempt(number: int, plan: dict | None, problems: list[str]) -> None:
        _record_attempt(journal, attempts_path, attempt=number,
                        generation_round=generation_round, plan=plan, problems=problems,
                        language=language, minimum=min_words, maximum=max_words,
                        preferred=preferred_words)
        job["artifacts"]["narration_attempts"] = "work/narration_attempts.json"
        jobstore.save(job)

    last_problems: list[str] = []
    previous_plan: dict | None = None
    if length_feedback:
        prior_path = job["artifacts"].get("narration_script")
        if prior_path and (jdir / prior_path).exists():
            prior = json.loads((jdir / prior_path).read_text(encoding="utf-8"))
            if isinstance(prior, dict) and isinstance(prior.get("lines"), list) and prior["lines"]:
                previous_plan = prior
                last_problems = ["Previous audio/footage validation failed: " + length_feedback]
    used_safety_retry = False
    for attempt in range(MAX_RETRIES + 1):
        job["stages"]["narration_script"]["message"] = f"生成解说文案 {attempt + 1}/{MAX_RETRIES + 1}"
        jobstore.save(job)
        attempt_prompt = prompt
        revision_instructions = ""
        if last_problems:
            attempt_prompt += "\n\nFix these validation problems:\n- " + "\n- ".join(last_problems[:6])
            if previous_plan:
                attempt_prompt += "\nPrevious draft to revise; preserve correct facts and safe footage. Expand or shorten only as needed to meet the spoken length; do not repeat sentences or invent facts:\n" + json.dumps(previous_plan, ensure_ascii=False)
                revision_instructions = _revision_instructions(
                    previous_plan, last_problems, language, min_words, max_words, preferred_words)
                attempt_prompt += "\n\n" + revision_instructions
        try:
            if zhuque_client.configured(settings.zhuque.narration_task_code):
                attempt_variables = dict(zhuque_variables)
                if last_problems:
                    attempt_variables["subtitle_timeline"] += "\n\nFix these validation problems:\n- " + "\n- ".join(last_problems[:6])
                    if previous_plan:
                        attempt_variables["subtitle_timeline"] += "\nPrevious draft to revise; preserve correct facts and safe footage. Expand or shorten only as needed to meet the spoken length; do not repeat sentences or invent facts:\n" + json.dumps(previous_plan, ensure_ascii=False)
                if revision_instructions:
                    attempt_variables["revision_instructions"] = revision_instructions
                jobstore.add_usage(job, "zhuque_llm_requests", 1)
                jobstore.add_usage(job, "zhuque_llm_prompt_characters", len(json.dumps(attempt_variables, ensure_ascii=False)))
                plan = _call_zhuque(attempt_variables)
            else:
                jobstore.add_usage(job, "aliyun_llm_requests", 1)
                jobstore.add_usage(job, "aliyun_llm_prompt_characters", len(attempt_prompt))
                plan = _call_llm(attempt_prompt)
        except LLMContentSafetyError as exc:
            if used_safety_retry:
                raise RuntimeError("素材内容触发安全限制，安全改写后仍无法生成解说文案") from exc
            used_safety_retry = True
            job["stages"]["narration_script"]["message"] = "剧情内容较敏感，正在安全改写后重新生成"
            jobstore.save(job)
            safe_prompt = _safety_prompt(prompt)
            if last_problems:
                safe_prompt += "\n\nAlso fix these validation problems:\n- " + "\n- ".join(last_problems[:6])
            if revision_instructions:
                safe_prompt += "\n\n" + revision_instructions
            jobstore.add_usage(job, "aliyun_llm_requests", 1)
            jobstore.add_usage(job, "aliyun_llm_prompt_characters", len(safe_prompt))
            try:
                plan = _call_llm(safe_prompt)
            except LLMContentSafetyError as retry_exc:
                raise RuntimeError("素材内容触发安全限制，安全改写后仍无法生成解说文案") from retry_exc
            except (json.JSONDecodeError, KeyError) as exc:
                last_problems = [f"Safe rewrite did not return valid JSON: {exc}"]
                record_attempt(attempt + 1, None, last_problems)
                continue
        except (json.JSONDecodeError, KeyError) as exc:
            last_problems = [f"LLM did not return valid JSON: {exc}"]
            record_attempt(attempt + 1, None, last_problems)
            continue
        plan, normalize_note = _normalize_plan(plan)
        if opts.get("enable_safety_audit") and opts.get("safety_action") == "auto_remove":
            before = len(plan.get("lines") or [])
            plan["lines"] = [
                line for line in (plan.get("lines") or [])
                if not safety_audit.overlaps_block(
                    job,
                    jdir,
                    int(line.get("video", 0)),
                    float(line.get("source_start", 0)),
                    float(line.get("source_end", 0)),
                )
            ]
            removed = before - len(plan["lines"])
            if removed:
                normalize_note = "；".join(filter(None, [normalize_note, f"已移除 {removed} 句风险画面对应解说"]))
        previous_plan = plan
        validation_units = spoken_units_target or target * language["words_per_second"]
        last_problems = _validate(plan, job["media"], target, language["locale"], perspective_code, validation_units)
        record_attempt(attempt + 1, plan, last_problems)
        if not last_problems:
            plan["language"] = language["locale"]
            plan["language_name"] = language["name"]
            plan["perspective"] = perspective_code
            plan["perspective_name"] = perspective["name"]
            out = jdir / "work" / "narration_script.json"
            out.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
            job["artifacts"]["narration_script"] = "work/narration_script.json"
            message = f"对应语言解说 {len(plan['lines'])} 句"
            job["stages"]["narration_script"]["message"] = f"{message}；{normalize_note}" if normalize_note else message
            return
    raise RuntimeError("对应语言解说稿校验未通过: " + "; ".join(last_problems[:5]))
