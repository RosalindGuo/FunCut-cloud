"""读取 config.toml 的全局配置。"""
import tomllib
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class LLMSettings:
    provider: str = "dashscope"
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    api_key: str = ""
    model: str = "qwen3.5-omni-plus"
    max_tokens: int = 8192
    timeout: int = 180


@dataclass
class ZhuqueSettings:
    enabled: bool = False
    base_url: str = ""
    system: str = "phoenix"
    system_id: str = "phoenix"
    stream_id: str = ""
    auth_id: str = "-1"
    timeout: int = 180
    submit_timeout: int = 180
    submit_retries: int = 1
    poll_interval: float = 2.0
    narration_task_code: str = ""
    highlight_task_code: str = ""
    tts_task_code: str = ""
    safety_task_code: str = ""
    asr_task_code: str = ""
    tail_task_code: str = ""
    audio_process_enabled: bool = False


@dataclass
class ASRSettings:
    provider: str = "dashscope"
    base_url: str = ""
    timeout: int = 600


@dataclass
class TTSSettings:
    provider: str = "aliyun"
    api_key: str = ""
    model: str = "eleven_multilingual_v2"
    default_voice: str = "voice_expressive"
    aliyun_model: str = "qwen3-tts-flash"
    aliyun_voice: str = "Jennifer"
    zhuque_model: str = "speech2.8-hd"


@dataclass
class AliyunIMSSettings:
    access_key_id: str = ""
    access_key_secret: str = ""
    oss_bucket: str = ""
    region: str = "cn-beijing"


@dataclass
class TempMediaSettings:
    provider: str = "oss"
    public_base_url: str = ""
    signing_secret: str = ""
    url_ttl: int = 1800


@dataclass
class Settings:
    ffmpeg_path: str = ""
    dashscope_api_key: str = ""
    storage_dir: str = "storage"
    port: int = 8000
    llm: LLMSettings = field(default_factory=LLMSettings)
    zhuque: ZhuqueSettings = field(default_factory=ZhuqueSettings)
    asr: ASRSettings = field(default_factory=ASRSettings)
    tts: TTSSettings = field(default_factory=TTSSettings)
    aliyun_ims: AliyunIMSSettings = field(default_factory=AliyunIMSSettings)
    temp_media: TempMediaSettings = field(default_factory=TempMediaSettings)

    @property
    def storage_root(self) -> Path:
        p = Path(self.storage_dir)
        if not p.is_absolute():
            p = ROOT / p
        return p

    @property
    def jobs_root(self) -> Path:
        return self.storage_root / "jobs"


def _load() -> Settings:
    cfg_file = ROOT / "config.toml"
    data = {}
    if cfg_file.exists():
        data = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
    app = data.get("app", {})
    llm = data.get("llm", {})
    zhuque = data.get("zhuque", {})
    asr = data.get("asr", {})
    tts = data.get("tts", {})
    aliyun_ims = data.get("aliyun_ims", {})
    temp_media = data.get("temp_media", {})
    env = os.environ
    return Settings(
        ffmpeg_path=str(env.get("FFMPEG_PATH", app.get("ffmpeg_path", ""))).strip(),
        dashscope_api_key=str(env.get("DASHSCOPE_API_KEY", app.get("dashscope_api_key", ""))).strip(),
        storage_dir=str(env.get("STORAGE_DIR", app.get("storage_dir", "storage"))),
        port=int(env.get("PORT", app.get("port", 8000))),
        llm=LLMSettings(
            provider=str(env.get("LLM_PROVIDER", llm.get("provider", LLMSettings.provider))).strip(),
            base_url=str(env.get("LLM_BASE_URL", llm.get("base_url", LLMSettings.base_url))).strip().rstrip("/"),
            api_key=str(env.get("LLM_API_KEY", llm.get("api_key", ""))).strip(),
            model=str(env.get("LLM_MODEL", llm.get("model", LLMSettings.model))).strip(),
            max_tokens=int(env.get("LLM_MAX_TOKENS", llm.get("max_tokens", LLMSettings.max_tokens))),
            timeout=int(env.get("LLM_TIMEOUT", llm.get("timeout", LLMSettings.timeout))),
        ),
        zhuque=ZhuqueSettings(
            enabled=str(env.get("ZHUQUE_ENABLED", zhuque.get("enabled", ZhuqueSettings.enabled))).lower() in {"1", "true", "yes", "on"},
            base_url=str(env.get("ZHUQUE_BASE_URL", zhuque.get("base_url", ""))).strip().rstrip("/"),
            system=str(env.get("ZHUQUE_SYSTEM", zhuque.get("system", ZhuqueSettings.system))).strip(),
            system_id=str(env.get("ZHUQUE_SYSTEM_ID", zhuque.get("system_id", ZhuqueSettings.system_id))).strip(),
            stream_id=str(env.get("ZHUQUE_STREAM_ID", zhuque.get("stream_id", ""))).strip(),
            auth_id=str(env.get("ZHUQUE_AUTH_ID", zhuque.get("auth_id", ZhuqueSettings.auth_id))).strip(),
            timeout=int(env.get("ZHUQUE_TIMEOUT", zhuque.get("timeout", ZhuqueSettings.timeout))),
            submit_timeout=int(env.get("ZHUQUE_SUBMIT_TIMEOUT", zhuque.get("submit_timeout", ZhuqueSettings.submit_timeout))),
            submit_retries=int(env.get("ZHUQUE_SUBMIT_RETRIES", zhuque.get("submit_retries", ZhuqueSettings.submit_retries))),
            poll_interval=float(env.get("ZHUQUE_POLL_INTERVAL", zhuque.get("poll_interval", ZhuqueSettings.poll_interval))),
            narration_task_code=str(env.get("ZHUQUE_NARRATION_TASK_CODE", zhuque.get("narration_task_code", ""))).strip(),
            highlight_task_code=str(env.get("ZHUQUE_HIGHLIGHT_TASK_CODE", zhuque.get("highlight_task_code", ""))).strip(),
            tts_task_code=str(env.get("ZHUQUE_TTS_TASK_CODE", zhuque.get("tts_task_code", ""))).strip(),
            safety_task_code=str(env.get("ZHUQUE_SAFETY_TASK_CODE", zhuque.get("safety_task_code", ""))).strip(),
            asr_task_code=str(env.get("ZHUQUE_ASR_TASK_CODE", zhuque.get("asr_task_code", ""))).strip(),
            tail_task_code=str(env.get("ZHUQUE_TAIL_TASK_CODE", zhuque.get("tail_task_code", ""))).strip(),
            audio_process_enabled=str(env.get("ZHUQUE_AUDIO_PROCESS_ENABLED", zhuque.get("audio_process_enabled", ZhuqueSettings.audio_process_enabled))).lower() in {"1", "true", "yes", "on"},
        ),
        asr=ASRSettings(
            provider=str(env.get("ASR_PROVIDER", asr.get("provider", ASRSettings.provider))).strip().lower(),
            base_url=str(env.get("ASR_BASE_URL", asr.get("base_url", ""))).strip().rstrip("/"),
            timeout=int(env.get("ASR_TIMEOUT", asr.get("timeout", ASRSettings.timeout))),
        ),
        tts=TTSSettings(
            provider=str(env.get("TTS_PROVIDER", tts.get("provider", TTSSettings.provider))).strip(),
            api_key=str(env.get("TTS_API_KEY", tts.get("api_key", ""))).strip(),
            model=str(env.get("TTS_MODEL", tts.get("model", TTSSettings.model))).strip(),
            default_voice=str(env.get("TTS_DEFAULT_VOICE", tts.get("default_voice", TTSSettings.default_voice))).strip(),
            aliyun_model=str(env.get("ALIYUN_TTS_MODEL", tts.get("aliyun_model", TTSSettings.aliyun_model))).strip(),
            aliyun_voice=str(env.get("ALIYUN_TTS_VOICE", tts.get("aliyun_voice", TTSSettings.aliyun_voice))).strip(),
            zhuque_model=str(env.get("ZHUQUE_TTS_MODEL", tts.get("zhuque_model", TTSSettings.zhuque_model))).strip(),
        ),
        aliyun_ims=AliyunIMSSettings(
            access_key_id=str(env.get("ALIYUN_ACCESS_KEY_ID", aliyun_ims.get("access_key_id", ""))).strip(),
            access_key_secret=str(env.get("ALIYUN_ACCESS_KEY_SECRET", aliyun_ims.get("access_key_secret", ""))).strip(),
            oss_bucket=str(env.get("ALIYUN_OSS_BUCKET", aliyun_ims.get("oss_bucket", ""))).strip(),
            region=str(env.get("ALIYUN_REGION", aliyun_ims.get("region", AliyunIMSSettings.region))).strip(),
        ),
        temp_media=TempMediaSettings(
            provider=str(env.get("TEMP_MEDIA_PROVIDER", temp_media.get("provider", TempMediaSettings.provider))).strip().lower(),
            public_base_url=str(env.get("PUBLIC_BASE_URL", temp_media.get("public_base_url", ""))).strip().rstrip("/"),
            signing_secret=str(env.get("TEMP_MEDIA_SIGNING_SECRET", temp_media.get("signing_secret", ""))).strip(),
            url_ttl=int(env.get("TEMP_MEDIA_URL_TTL", temp_media.get("url_ttl", TempMediaSettings.url_ttl))),
        ),
    )


settings = _load()
settings.jobs_root.mkdir(parents=True, exist_ok=True)
