"""任务编排器:单 worker 线程按序执行流水线各阶段。

每个阶段独立记录状态;任一阶段失败即终止任务并落盘错误,
中间产物保留在 work/ 目录便于排查与后续单步重试。
"""
import logging
import queue
import threading
import traceback

from . import jobstore
from .config import settings
from .stages import (audio_prep, beats, highlights, narration_script,
                     plot_analysis, probe, render, script, separate,
                     subtitles, tts)

logger = logging.getLogger("clipflow")

_queue: "queue.Queue[str]" = queue.Queue()
_started = False

_STAGE_FUNCS = {
    "probe": probe.run,
    "audio_prep": audio_prep.run,
    "separate": separate.run,
    "highlights": highlights.run,
    "beats": beats.run,
    "subtitles": subtitles.run,
    "plot_analysis": plot_analysis.run,
    "narration_script": narration_script.run,
    "tts": tts.run,
    "script": script.run,
    "render": render.run,
}


def submit(job_id: str) -> None:
    _queue.put(job_id)


def start_worker() -> None:
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_worker_loop, name="clipflow-worker", daemon=True).start()
    logger.info("任务 worker 已启动")


def _worker_loop() -> None:
    while True:
        job_id = _queue.get()
        try:
            _run_job(job_id)
        except Exception:
            logger.error("任务 %s 执行异常:\n%s", job_id, traceback.format_exc())
        finally:
            _queue.task_done()


def _run_job(job_id: str) -> None:
    job = jobstore.load(job_id)
    if job is None:
        logger.error("任务不存在: %s", job_id)
        return
    job["status"] = "running"
    jobstore.save(job)
    jdir = jobstore.job_dir(job_id)

    mode = job["options"].get("mode", "beat")
    for stage_name in jobstore.STAGE_ORDER:
        func = _STAGE_FUNCS[stage_name]
        if mode in ("plot", "narration") and stage_name in ("highlights", "beats"):
            jobstore.set_stage(job, stage_name, "skipped", "剧情/解说模式不需要")
            continue
        if mode != "narration" and stage_name in ("narration_script", "tts"):
            jobstore.set_stage(job, stage_name, "skipped", "仅短剧解说模式使用")
            continue
        # 剧情模式不需要节拍/能量高光;卡点模式不需要剧情理解
        if mode == "plot" and stage_name in ("highlights", "beats"):
            jobstore.set_stage(job, stage_name, "skipped", "剧情模式不需要")
            continue
        if mode != "plot" and stage_name == "plot_analysis":
            jobstore.set_stage(job, stage_name, "skipped", "仅剧情模式使用")
            continue
        # 字幕识别:剧情模式必需;卡点模式按用户勾选
        if stage_name == "subtitles":
            if mode != "plot" and not job["options"].get("enable_asr"):
                jobstore.set_stage(job, stage_name, "skipped", "未启用")
                continue
            if not settings.dashscope_api_key:
                jobstore.set_stage(job, stage_name, "skipped", "未配置 API Key")
                continue
        # 未开启人声保留或未配置 token 时跳过人声分离
        if stage_name == "separate":
            if not job["options"].get("keep_vocals") or not settings.replicate_api_token:
                jobstore.set_stage(job, stage_name, "skipped", "未启用或未配置 API Token")
                continue
        jobstore.set_stage(job, stage_name, "running")
        logger.info("[%s] 阶段开始: %s", job_id, stage_name)
        try:
            func(job, jdir)
        except Exception as exc:
            msg = str(exc)
            logger.error("[%s] 阶段失败 %s: %s\n%s", job_id, stage_name, msg, traceback.format_exc())
            jobstore.set_stage(job, stage_name, "failed", msg[:2000])
            job["status"] = "failed"
            job["error"] = f"{jobstore.STAGE_LABELS[stage_name]}失败: {msg[:500]}"
            jobstore.save(job)
            return
        jobstore.set_stage(job, stage_name, "done")
        logger.info("[%s] 阶段完成: %s", job_id, stage_name)

    job["status"] = "done"
    jobstore.save(job)
    logger.info("[%s] 任务完成", job_id)
