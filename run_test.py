"""Launch the isolated local instance without inherited production settings."""
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
source = (ROOT / 'app/config.py').read_text(encoding='utf-8')
keys = set(re.findall(r'env\.get\("([A-Z_]+)"', source))
for key in list(os.environ):
    if key in keys or key.startswith(('ZHUQUE_', 'FUNCUT_FEE_', 'ALIYUN_', 'DASHSCOPE_', 'LLM_', 'TTS_', 'ASR_', 'TEMP_MEDIA_')):
        os.environ.pop(key, None)
os.environ['STORAGE_DIR'] = str(ROOT / 'storage')
os.environ['PORT'] = '8001'
os.environ['FUNCUT_LOCAL_PHONE_TEST'] = '1'
os.environ['FUNCUT_PHONE_REGISTRATION_REVIEW_REQUIRED'] = '0'

from app.config import settings
assert settings.storage_root.resolve() == ROOT / 'storage'
assert settings.zhuque.system == 'zhangshi'
assert settings.zhuque.system_id == 'zhangshi'
assert not any(key.startswith(('FUNCUT_FEE_', 'ZHUQUE_COST_MQ_')) for key in os.environ)
assert not settings.zhuque.tail_task_code

import uvicorn
uvicorn.run('test_server:app', host='127.0.0.1', port=8001, reload=False)
