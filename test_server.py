"""Test-only admission guard and environment indicator."""
import re
from fastapi.responses import JSONResponse
from app.main import app
from app.config import ROOT, settings

# This marker and the launcher's explicit env opt-in are both required before
# the loopback-only mock can issue a visible test verification code.
app.state.local_phone_test = True

@app.middleware('http')
async def test_admission(request, call_next):
    path = request.url.path.rstrip('/')
    submitting = path == '/api/jobs' or bool(re.fullmatch(r'/api/jobs/[^/]+/retry', path))
    if request.method == 'POST' and submitting and not settings.zhuque.enabled:
        return JSONResponse(status_code=503, content={'detail': '独立测试环境尚未接入新建朱雀任务，暂不执行生成；未创建任务、不扣积分。'})
    response = await call_next(request)
    response.headers['X-FunCut-Environment'] = 'isolated-local-test'
    return response

@app.get('/api/test-environment')
def environment():
    return {'environment': 'isolated-local-test', 'port': 8001,
            'system': settings.zhuque.system, 'system_id': settings.zhuque.system_id,
            'zhuque_enabled': settings.zhuque.enabled, 'mq_enabled': False,
            'separate_database': True, 'tasks_configured': {
                key: bool(getattr(settings.zhuque, key)) for key in
                ['asr_task_code','highlight_task_code','narration_task_code','tts_task_code','multilingual_tts_task_code','safety_task_code','tail_task_code']}}
