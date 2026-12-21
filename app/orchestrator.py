"""任务编排器：多个任务可并行，每条任务按序执行各阶段。

每个阶段独立记录状态;任一阶段失败即终止任务并落盘错误,
中间产物保留在 work/ 目录便于排查与后续单步重试。
"""
import logging
import queue
import re
import sqlite3
import threading
import time
import traceback
from contextlib import nullcontext

from . import credits, jobstore
from .config import settings
from . import call_records
from .audio_options import source_audio_mode
from .stages import (audio_prep, beats, highlights, narration_script,
                     plot_analysis, probe, render, script, separate,
                     safety_audit, subtitles, tail_analysis, tts)

logger = logging.getLogger("clipflow")

_queue: "queue.Queue[str]" = queue.Queue()
_queue_lock = threading.Lock()
_submitted_jobs: set[str] = set()
_started = False
_render_slots = threading.BoundedSemaphore(2)

_STAGE_FUNCS = {
    "probe": probe.run,
    "tail_analysis": tail_analysis.run,
    "audio_prep": audio_prep.run,
    "separate": separate.run,
    "highlights": highlights.run,
    "beats": beats.run,
    "subtitles": subtitles.run,
    "safety_audit": safety_audit.run,
    "plot_analysis": plot_analysis.run,
    "narration_script": narration_script.run,
    "tts": tts.run,
    "script": script.run,
    "render": render.run,
}


def _asr_ready() -> bool:
    if settings.asr.provider == "zhuque":
        from .stages import zhuque_client
        return zhuque_client.configured(settings.zhuque.asr_task_code)
    if settings.asr.provider == "funasr_server":
        return bool(settings.asr.base_url)
    return bool(settings.dashscope_api_key)


def submit(job_id: str) -> None:
    with _queue_lock:
        if job_id not in _submitted_jobs:
            _submitted_jobs.add(job_id)
            _queue.put(job_id)


def start_worker() -> None:
    global _started
    with _queue_lock:
        if _started:
            return
        _started = True
        for index in range(settings.job_workers):
            threading.Thread(target=_worker_loop, name=f"clipflow-worker-{index + 1}", daemon=True).start()
    logger.info("任务处理已启动，最大并发 %s", settings.job_workers)


def restore_queued_jobs(jobs: list[dict]) -> None:
    # Only restore admitted tasks. An interrupted upload can leave a partial
    # job file before the reservation and owner are saved.
    reserved_ids = set(credits.reserved_job_ids())
    for job in reversed(jobs):
        if (job["status"] == "queued" and job["id"] in reserved_ids
                and job.get("billing", {}).get("status") == "reserved"):
            submit(job["id"])


def _worker_loop() -> None:
    while True:
        job_id = _queue.get()
        try:
            _run_job(job_id)
        except Exception:
            logger.error("任务 %s 执行异常:\n%s", job_id, traceback.format_exc())
        finally:
            with _queue_lock:
                _submitted_jobs.discard(job_id)
            _queue.task_done()


def _settle_finished_job(job: dict) -> None:
    success = job["status"] == "done"
    note = "任务完成，确认扣费" if success else "任务失败，积分自动退回"
    if job["status"] == "cancelled":
        note = "排队任务已取消，积分退回"
    if not success and job.get("error") == jobstore.INTERRUPTED_MESSAGE:
        note = "服务重启导致任务中断，积分自动退回"
    for attempt in range(3):
        try:
            credits.settle_job(job["id"], success=success, note=note)
            break
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if attempt == 2 or code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise
            time.sleep(0.25 * (attempt + 1))
    job["billing"] = {**job.get("billing", {}), "status": "charged" if success else "refunded"}
    jobstore.save(job)


def reconcile_finished_job_charges(jobs: list[dict]) -> None:
    pending = set(credits.reserved_job_ids())
    pending.update(job["id"] for job in jobs if job["status"] == "cancelled"
                   and job.get("billing", {}).get("status") == "reserved")
    for job_id in pending:
        try:
            job = jobstore.load(job_id)
            if job is None:
                credits.settle_job(job_id, success=False, note="任务提交中断，积分自动退回")
                continue
            # A submission may have reserved credits just before the service stopped,
            # leaving the initial queued file without a completed admission record.
            if job["status"] == "queued" and job.get("billing", {}).get("status") != "reserved":
                message = "任务提交中断，积分自动退回，请重新提交"
                job["error"] = job["user_error"] = message
                jobstore.finish_job(job, "failed")
            if job["status"] in jobstore.TERMINAL_STATUSES:
                _settle_finished_job(job)
        except (OSError, ValueError, KeyError, sqlite3.Error):
            logger.exception("任务 %s 的积分结算恢复失败", job_id)


def cancel_queued_job(job_id: str) -> dict | None:
    with _queue_lock:
        job = jobstore.load(job_id)
        if job and job["status"] == "queued":
            for stage in job.get("stages", {}).values():
                stage.update(status="skipped", message="任务已取消", progress=0)
            jobstore.finish_job(job, "cancelled")
    if job and job["status"] == "cancelled" and job.get("billing", {}).get("status") != "refunded":
        _settle_finished_job(job)
    return job


def _run_job(job_id: str) -> None:
    # The worker and cancellation endpoint must agree on who claims a queued job.
    with _queue_lock:
        job = jobstore.load(job_id)
        if job is None:
            logger.error("任务不存在: %s", job_id)
            return
        if job["status"] != "queued":
            return
        job["status"] = "running"
        job["started_at"] = job.get("started_at") or time.strftime("%Y-%m-%d %H:%M:%S")
        jobstore.save(job)
    jdir = jobstore.job_dir(job_id)

    mode = job["options"].get("mode", "beat")
    for stage_name in jobstore.STAGE_ORDER:
        func = _STAGE_FUNCS[stage_name]
        # New concat jobs always use the optional manual trim, including retries
        # carrying old tail-analysis/script cache entries.
        if stage_name == "tail_analysis":
            note = "自动片尾检测已停用，按手动裁剪设置处理" if mode == "concat" else "仅剧集智能拼接模式使用"
            jobstore.set_stage(job, stage_name, "skipped", note)
            continue
        if stage_name in job.get("reused_stages", []) and not (
            mode == "concat" and stage_name in {"probe", "script", "render"}
        ):
            jobstore.set_stage(job, stage_name, "done", "已复用原任务的成功结果")
            continue
        if mode == "concat" and stage_name in (
            "audio_prep", "highlights", "beats", "subtitles",
            "plot_analysis", "narration_script", "tts",
        ):
            jobstore.set_stage(job, stage_name, "skipped", "剧集智能拼接模式不需要")
            continue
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
        if mode == "narration" and stage_name == "plot_analysis":
            job["stages"][stage_name]["label"] = "剧情理解分析"
            jobstore.set_stage(job, stage_name, "running", "理解剧情脉络", 50)
            jobstore.set_stage(job, stage_name, "done", "剧情理解完成")
            continue
        if mode != "plot" and stage_name == "plot_analysis":
            jobstore.set_stage(job, stage_name, "skipped", "仅剧情模式使用")
            continue
        # 字幕识别:剧情模式必需;卡点模式按用户勾选
        if stage_name == "subtitles":
            if mode != "plot" and not job["options"].get("enable_asr"):
                jobstore.set_stage(job, stage_name, "skipped", "未启用")
                continue
            if not _asr_ready():
                jobstore.set_stage(job, stage_name, "skipped", "未配置字幕识别服务")
                continue
        if stage_name == "safety_audit" and not job["options"].get("enable_safety_audit"):
            jobstore.set_stage(job, stage_name, "skipped", "未启用")
            continue
        # 只有“仅保留人声”需要调用人声分离服务。
        if stage_name == "separate":
            if source_audio_mode(job["options"]) != "vocals":
                jobstore.set_stage(job, stage_name, "skipped", "未启用")
                continue
        stage_capacity = _render_slots if stage_name == "render" else nullcontext()
        if stage_name == "render":
            jobstore.set_stage(job, stage_name, "pending", "等待视频合成资源")
        try:
            with stage_capacity, call_records.stage_context(job_id, stage_name, jdir):
                jobstore.set_stage(job, stage_name, "running")
                logger.info("[%s] 阶段开始: %s", job_id, stage_name)
                func(job, jdir)
        except Exception as exc:
            msg = str(exc)
            logger.error("[%s] 阶段失败 %s: %s\n%s", job_id, stage_name, msg, traceback.format_exc())
            jobstore.set_stage(job, stage_name, "failed", msg[:2000])
            job["status"] = "failed"
            job["error"] = f"{jobstore.STAGE_LABELS[stage_name]}失败: {msg[:500]}"
            job["user_error"] = _friendly_error(stage_name, msg)
            jobstore.finish_job(job, "failed")
            _settle_finished_job(job)
            return
        jobstore.set_stage(job, stage_name, "done")
        logger.info("[%s] 阶段完成: %s", job_id, stage_name)

    jobstore.finish_job(job, "done")
    _settle_finished_job(job)
    logger.info("[%s] 任务完成", job_id)


def _friendly_error(stage_name: str, message: str) -> str:
    text = message.lower()
    if "此code不属于您的业务系统" in message or "找不到对应的资源配置" in message:
        return "朱雀任务的业务系统、任务编号或资源绑定未匹配，调用未完成。请联系管理员核对配置，积分已退回。"
    if "prohibited_content" in text:
        return "审核模型因内容限制拒绝处理送审画面，未生成审核结论。请联系管理员复核或调整素材后重试。"
    if "narration is too short" in text or "narration is too long" in text:
        return "解说文案长度与目标时长不匹配，自动修改后仍未达标。请重试或调整目标时长。"
    if "成片安全复查未通过" in message:
        return "剪辑结果未通过安全边界复查，任务已停止。请重试，若仍失败请联系管理员。"
    if "解说安全画面不足" in message:
        return "移除风险画面后，可用画面无法覆盖解说配音。系统已尝试重新选段，请增加相关剧情素材或缩短时长后重试，积分已退回。"
    if "解说配音时长未达标" in message or "解说音画时长不一致" in message:
        if timing := re.match(r"解说配音时长未达标：(实测\d+\.\d{2}秒，目标\d+\.\d{2}秒，语速\d+\.\d{2}倍)；", message):
            return f"自动调整后解说时长仍未达标（{timing[1]}）。请调整解说语速或目标时长后重试，积分已退回。"
        return "解说配音与目标时长未能匹配，请调整解说语速或目标时长后重试，积分已退回。"
    if stage_name == "script" and "卡点对白保护缺少有效字幕" in message:
        return "完整对白剪辑需要有效的字幕时间轴。请重新识别字幕后再生成，冻结积分已退回。"
    if stage_name == "script" and any(marker in message for marker in (
        "完整对白无法", "没有可用于完整对白", "卡点完整对白选段达到处理上限",
    )):
        return "未找到能填满目标时长的完整对白片段。请调整时长或增加素材，冻结积分已退回。"
    if "不重复镜头不足" in message or "卡点安全镜头时长不足" in message or "没有可用的高光片段" in message:
        return "可用且不重复的镜头不足以填满目标时长，请增加不同画面的素材或缩短时长后重试，积分已退回。"
    if "安全删减后没有可用于拼接" in message:
        return "移除风险画面后，没有足够的完整片段可以拼接，请增加其他素材后重试，积分已退回。"
    if "安全筛选后无法组成完整剧情" in message:
        return "移除风险画面后，系统尝试重新选段仍未能组成要求时长的完整视频。请增加其他剧情素材或缩短目标时长后重试，积分已退回。"
    if any(marker in message for marker in ("剧情有效时长不足", "剪辑脚本有效时长不足", "total selected duration is too short")):
        return "系统未能选出足够的连贯剧情来达到目标时长，请增加素材或缩短目标时长后重试，积分已退回。"
    if stage_name == "separate" and (
        "system/operator/operator_id" in text or "朱雀音频调用身份缺少" in message
    ):
        return "人声分离服务配置异常，请联系管理员处理，或将“原视频音频”改为“保留完整原声”或“关闭原声”后继续生成。"
    if "不支持的任务类型: 15" in message:
        return "人声分离服务暂不可用，请将“原视频音频”改为“保留完整原声”或“关闭原声”后继续生成，或联系管理员处理。"
    if "安全限制" in message or "data_inspection_failed" in text or "inappropriate content" in text:
        return "素材剧情内容触发安全限制，系统已尝试安全改写但仍未生成成功，请更换素材或减少敏感片段后重试。"
    if stage_name == "subtitles" and ("多次尝试仍失败" in message or "connection reset" in text or "connection aborted" in text):
        return "字幕识别服务暂时不稳定，系统已自动重试但仍未成功，请稍后重新提交。"
    if "api key" in text or "accesskey" in text or "unauthorized" in text:
        return "服务配置异常，请检查对应 API Key 或云服务权限后重试。"
    if "rate limit" in text or "requests rate limit" in text:
        return "云服务请求过于频繁，请稍后重试。"
    if "timeout" in text or "timed out" in text or "超时" in text:
        return "云服务处理超时，请稍后重试，或减少本次上传素材数量。"
    if "proxy" in text or "connection" in text or "连接" in text:
        return "网络连接异常，请稍后重试。"
    if "musicdemix" in text or "人声分离" in text:
        return "人声分离失败，请换一条素材或稍后重试。"
    if stage_name == "safety_audit":
        return "发布安全审核未完成，请检查审核任务配置或稍后重试。"
    if "llm" in text or "json" in text or stage_name in {"plot_analysis", "narration_script"}:
        return "剧情理解生成失败，请减少素材数量或重新提交任务。"
    if "ffmpeg" in text or "渲染" in text or "exit" in text:
        return "视频渲染失败，请降低目标时长或减少素材数量后重试。"
    return f"{jobstore.STAGE_LABELS.get(stage_name, '任务阶段')}失败，请调整素材后重试。"
