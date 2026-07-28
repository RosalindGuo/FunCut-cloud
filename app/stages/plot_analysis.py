"""阶段:剧情理解(plot 模式)—— 文本 LLM 读全部字幕,选出钩子与高光剧情片段。

输入:subtitles 阶段产出的各视频 SRT
输出:work/plot.json
  { "plot_summary": "...",
    "hook": {"video": 0, "start": 61.2, "end": 64.0, "reason": "..."},
    "segments": [{"video": 1, "start": 12.0, "end": 18.5, "reason": "..."}] }

调用 OpenAI 兼容接口(默认阿里云百炼 qwen),带输出校验与重试。
"""
import json
import re
from pathlib import Path

import requests

from ..config import settings

MAX_RETRIES = 2
HOOK_MAX = 3.0
MIN_SEG = 1.5

PROMPT_TEMPLATE = """你是一名短剧爆款混剪师。下面是若干集短剧的对白字幕(带视频编号和时间码,单位秒)。

你的任务:剪出一支约 {target} 秒、无需解说就能看懂的高光剧情混剪。要求:
1. 选 1 个"钩子":全剧最有爆点的瞬间(冲突爆发/身份反转/高能台词),时长不超过 3 秒,将放在成片开头吸引观众
2. 选若干"剧情片段":按叙事逻辑排序(可跨集重排,但观众必须能看懂前因后果)
3. 每个剧情片段必须是 3~10 秒的完整场景(包含连续多句对话及其间隙),严禁选取孤零零的单句碎片;相邻字幕之间的自然停顿也算在场景内,可以把 start 提前到上一句结束、end 延后到下一句开始,让画面有呼吸感
4. 剧情片段总时长尽量控制在 {target} 秒的 80%~110%,优先保留主线剧情,不要为了凑时长加入弱相关片段
5. 切点必须落在字幕句子的边界上,绝不能把一句台词切成半句
6. 每个片段给出简短的选取理由

只输出 JSON,格式如下,不要输出其他任何内容:
{{"plot_summary": "一句话概括剧情",
 "hook": {{"video": 视频编号, "start": 开始秒, "end": 结束秒, "reason": "理由"}},
 "segments": [{{"video": 视频编号, "start": 开始秒, "end": 结束秒, "reason": "理由"}}]}}

字幕内容:
{subtitles}"""

_SRT_TIME = re.compile(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})")


def _srt_to_prompt_lines(srt_text: str, video_index: int) -> str:
    """SRT → 紧凑的 [视频N 12.3-15.6] 台词 格式,省 token。"""
    lines = []
    blocks = re.split(r"\n\s*\n", srt_text.strip())
    for block in blocks:
        rows = [r.strip() for r in block.splitlines() if r.strip()]
        if len(rows) < 3:
            continue
        times = _SRT_TIME.findall(rows[1])
        if len(times) < 2:
            continue
        def sec(t):
            return int(t[0]) * 3600 + int(t[1]) * 60 + int(t[2]) + int(t[3]) / 1000
        start, end = sec(times[0]), sec(times[1])
        text = " ".join(rows[2:])
        lines.append(f"[视频{video_index} {start:.1f}-{end:.1f}] {text}")
    return "\n".join(lines)


def _call_llm(prompt: str) -> dict:
    resp = requests.post(
        f"{settings.llm.base_url}/chat/completions",
        headers={"Authorization": f"Bearer {settings.llm.api_key}",
                 "Content-Type": "application/json"},
        json={
            "model": settings.llm.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": settings.llm.max_tokens,
            "temperature": 0.7,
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
    content = resp.json()["choices"][0]["message"]["content"]
    return json.loads(content)


def _validate(plot: dict, media: list[dict], target: float) -> list[str]:
    """返回问题列表,空列表表示合格。"""
    problems = []
    n = len(media)

    def check_clip(clip: dict, name: str, max_len: float | None = None):
        if not isinstance(clip, dict):
            problems.append(f"{name} 不是对象")
            return
        vi = clip.get("video")
        if not isinstance(vi, int) or not (0 <= vi < n):
            problems.append(f"{name}.video 编号无效: {vi!r}")
            return
        try:
            start, end = float(clip["start"]), float(clip["end"])
        except (KeyError, TypeError, ValueError):
            problems.append(f"{name} 缺少有效的 start/end")
            return
        duration = media[vi]["duration"]
        if not (0 <= start < end <= duration + 0.5):
            problems.append(f"{name} 时间码越界: {start}-{end} (视频{vi}长{duration:.1f}s)")
        if end - start < 0.5:
            problems.append(f"{name} 过短: {end - start:.1f}s")
        if max_len and end - start > max_len + 0.51:
            problems.append(f"{name} 超过 {max_len}s 上限: {end - start:.1f}s")

    check_clip(plot.get("hook"), "hook", max_len=HOOK_MAX)
    segments = plot.get("segments")
    if not isinstance(segments, list) or not segments:
        problems.append("segments 为空")
    else:
        for i, seg in enumerate(segments):
            check_clip(seg, f"segments[{i}]")
        total = sum(float(s.get("end", 0)) - float(s.get("start", 0))
                    for s in segments if isinstance(s, dict))
        if total < target * 0.6:
            problems.append(f"剧情片段总时长过短: {total:.1f}s,须达到目标 {target}s 的 80% 以上")
        if total > target * 1.15:
            problems.append(
                f"剧情片段总时长超标: {total:.1f}s,不得超过目标 {target}s 的 110%,请删减次要片段"
            )
    return problems


def _normalize_clip(clip: dict) -> dict:
    fixed = dict(clip)
    fixed["video"] = int(fixed["video"])
    fixed["start"] = round(float(fixed["start"]), 3)
    fixed["end"] = round(float(fixed["end"]), 3)
    return fixed


def _normalize_plot(plot: dict) -> tuple[dict, str]:
    """Coerce LLM JSON scalar types before validation and rendering."""
    fixed = dict(plot)
    changed = False

    hook = fixed.get("hook")
    if isinstance(hook, dict):
        try:
            normalized = _normalize_clip(hook)
            if normalized != hook:
                changed = True
            fixed["hook"] = normalized
        except (KeyError, TypeError, ValueError):
            pass

    segments = fixed.get("segments")
    if isinstance(segments, list):
        normalized_segments = []
        for seg in segments:
            if not isinstance(seg, dict):
                normalized_segments.append(seg)
                continue
            try:
                normalized = _normalize_clip(seg)
                if normalized != seg:
                    changed = True
                normalized_segments.append(normalized)
            except (KeyError, TypeError, ValueError):
                normalized_segments.append(seg)
        fixed["segments"] = normalized_segments

    return fixed, "已自动修正 LLM 输出字段类型" if changed else ""


def _fit_duration(plot: dict, media: list[dict], target: float) -> tuple[dict, str]:
    """Trim LLM-selected plot segments to the target budget instead of failing."""
    segments = plot.get("segments")
    if not isinstance(segments, list):
        return plot, ""
    budget = target * 1.10
    fitted = []
    total = 0.0
    dropped = 0
    trimmed = False
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        try:
            vi = int(seg["video"])
            start = max(0.0, float(seg["start"]))
            end = min(float(seg["end"]), float(media[vi]["duration"]))
        except (KeyError, TypeError, ValueError, IndexError):
            fitted.append(seg)
            continue
        dur = end - start
        if dur <= 0:
            continue
        remaining = budget - total
        if remaining <= 0:
            dropped += 1
            continue
        if dur > remaining:
            if remaining >= MIN_SEG:
                new_seg = dict(seg)
                new_seg["video"] = vi
                new_seg["start"] = round(start, 3)
                new_seg["end"] = round(start + remaining, 3)
                new_seg["reason"] = str(new_seg.get("reason") or "") + "（已按目标时长自动裁剪）"
                fitted.append(new_seg)
                total += remaining
                trimmed = True
            else:
                dropped += 1
            continue
        new_seg = dict(seg)
        new_seg["video"] = vi
        new_seg["start"] = round(start, 3)
        new_seg["end"] = round(end, 3)
        fitted.append(new_seg)
        total += dur
    if len(fitted) == len(segments) and not trimmed:
        return plot, ""
    fixed = dict(plot)
    fixed["segments"] = fitted
    note = f"已按目标时长自动适配: 保留 {len(fitted)} 段"
    if dropped:
        note += f", 删除 {dropped} 段"
    if trimmed:
        note += ", 裁剪 1 段"
    note += f", 剧情片段约 {total:.1f}s"
    return fixed, note


def _fit_hook(plot: dict, media: list[dict]) -> tuple[dict, str]:
    hook = plot.get("hook")
    if not isinstance(hook, dict):
        return plot, ""
    try:
        vi = int(hook["video"])
        start = max(0.0, float(hook["start"]))
        end = min(float(hook["end"]), float(media[vi]["duration"]))
    except (KeyError, TypeError, ValueError, IndexError):
        return plot, ""
    if end <= start:
        return plot, ""
    fixed = dict(plot)
    fixed_hook = dict(hook)
    fixed_hook["video"] = vi
    fixed_hook["start"] = round(start, 3)
    if end - start <= HOOK_MAX + 0.01:
        fixed_hook["end"] = round(end, 3)
        fixed["hook"] = fixed_hook
        return fixed, ""
    fixed_hook["end"] = round(start + HOOK_MAX, 3)
    fixed_hook["reason"] = str(fixed_hook.get("reason") or "") + "（已自动压缩钩子时长）"
    fixed["hook"] = fixed_hook
    return fixed, f"钩子已自动压缩到 {HOOK_MAX:.0f}s"


def run(job: dict, jdir: Path) -> None:
    srt_map = job["artifacts"].get("subtitles") or {}
    parts = []
    for key in sorted(srt_map, key=int):
        srt_text = (jdir / srt_map[key]).read_text(encoding="utf-8")
        lines = _srt_to_prompt_lines(srt_text, int(key))
        if lines:
            parts.append(lines)
    if not parts:
        raise RuntimeError("素材中没有识别到任何对白,剧情模式无法工作;请改用卡点混剪模式")

    target = float(job["options"].get("target_duration") or 30)
    prompt = PROMPT_TEMPLATE.format(target=int(target), subtitles="\n".join(parts))

    last_problems: list[str] = []
    for attempt in range(MAX_RETRIES + 1):
        job["stages"]["plot_analysis"]["message"] = f"LLM 分析中(第 {attempt + 1} 次)"
        from .. import jobstore
        jobstore.save(job)
        # 重试时把上一轮的问题反馈给 LLM,而不是原样重问
        attempt_prompt = prompt
        if last_problems:
            attempt_prompt += ("\n\n注意:你上一次的输出存在以下问题,必须修正:\n- "
                               + "\n- ".join(last_problems[:5]))
        try:
            jobstore.add_usage(job, "aliyun_llm_requests", 1)
            jobstore.add_usage(job, "aliyun_llm_prompt_characters", len(attempt_prompt))
            plot = _call_llm(attempt_prompt)
        except (json.JSONDecodeError, KeyError) as exc:
            last_problems = [f"返回内容不是有效 JSON: {exc}"]
            continue
        fit_note = ""
        plot, normalize_note = _normalize_plot(plot)
        plot, hook_note = _fit_hook(plot, job["media"])
        plot, fit_note = _fit_duration(plot, job["media"], target)
        fit_note = "；".join(note for note in (normalize_note, hook_note, fit_note) if note)
        last_problems = _validate(plot, job["media"], target)
        if not last_problems:
            out = jdir / "work" / "plot.json"
            out.write_text(json.dumps(plot, ensure_ascii=False, indent=2), encoding="utf-8")
            job["artifacts"]["plot"] = "work/plot.json"
            job["stages"]["plot_analysis"]["message"] = (
                fit_note or f"钩子1个 + 剧情片段{len(plot['segments'])}个 | {plot.get('plot_summary', '')[:60]}"
            )
            return
    raise RuntimeError("LLM 输出校验未通过: " + "; ".join(last_problems[:5]))
