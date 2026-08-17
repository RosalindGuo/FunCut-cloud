"""Helpers for parsing LLM JSON responses that may include markdown wrappers."""
import json


def parse_json_object(content: str) -> dict:
    text = (content or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].lstrip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    decoder = json.JSONDecoder()
    candidates = [text]
    first_object = text.find("{")
    if first_object > 0:
        candidates.append(text[first_object:])

    last_error: Exception | None = None
    for candidate in candidates:
        try:
            value, _ = decoder.raw_decode(candidate)
        except json.JSONDecodeError as exc:
            last_error = exc
            continue
        if not isinstance(value, dict):
            raise json.JSONDecodeError("LLM JSON root is not an object", candidate, 0)
        return value

    if last_error:
        raise last_error
    raise json.JSONDecodeError("empty LLM response", text, 0)
