"""Source audio selection, with compatibility for previously saved jobs."""


NARRATION_SPEED_MIN = 0.5
NARRATION_SPEED_MAX = 2.0
NARRATION_SPEED_DEFAULT = 1.0


def narration_speed(options: dict) -> float:
    try:
        speed = float(options.get("narration_speed", NARRATION_SPEED_DEFAULT))
    except (ValueError, TypeError):
        return NARRATION_SPEED_DEFAULT
    return speed if NARRATION_SPEED_MIN <= speed <= NARRATION_SPEED_MAX else NARRATION_SPEED_DEFAULT


def source_audio_mode(options: dict) -> str:
    selected = options.get("source_audio")
    if selected in {"original", "vocals", "none"}:
        return selected
    if options.get("keep_vocals"):
        return "vocals"
    return "original" if options.get("mode") in {"plot", "concat"} else "none"
