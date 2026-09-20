"""Source audio selection, with compatibility for previously saved jobs."""


def source_audio_mode(options: dict) -> str:
    selected = options.get("source_audio")
    if selected in {"original", "vocals", "none"}:
        return selected
    if options.get("keep_vocals"):
        return "vocals"
    return "original" if options.get("mode") in {"plot", "concat"} else "none"
