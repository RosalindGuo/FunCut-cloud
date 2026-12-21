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
    system: str = "zhangshi"
    system_id: str = "zhangshi"
    model_api_key: str = field(default="", repr=False)
    tool_api_key: str = field(default="", repr=False)
    # Gateway auth-id, also sent as processAudio's existing operator_id.
    auth_id: str = "-1"
    timeout: int = 180
    submit_timeout: int = 180
    submit_retries: int = 1
    poll_interval: float = 2.0
    narration_task_code: str = ""
    highlight_task_code: str = ""
    tts_task_code: str = ""
    multilingual_tts_task_code: str = ""
    safety_task_code: str = ""
    asr_task_code: str = ""
    tail_task_code: str = ""
    audio_process_enabled: bool = False
    operator: str = ""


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
    zhuque_multilingual_model: str = "speech2.8-hd"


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
class WechatPaySettings:
    enabled: bool = False
    appid: str = ""
    mchid: str = ""
    api_v3_key_file: str = field(default="", repr=False)
    merchant_private_key_file: str = field(default="", repr=False)
    merchant_certificate_file: str = ""
    merchant_serial_no: str = ""
    wechatpay_public_key_file: str = ""
    wechatpay_public_key_id: str = ""
    notify_url: str = ""
    timeout: int = 20
    payment_window_minutes: int = 120


@dataclass
class SMSSettings:
    enabled: bool = False
    base_url: str = ""
    sign_key_file: str = field(default="", repr=False)
    timeout: int = 10


@dataclass
class Settings:
    ffmpeg_path: str = ""
    dashscope_api_key: str = ""
    storage_dir: str = "storage"
    port: int = 8000
    job_workers: int = 5
    llm: LLMSettings = field(default_factory=LLMSettings)
    zhuque: ZhuqueSettings = field(default_factory=ZhuqueSettings)
    asr: ASRSettings = field(default_factory=ASRSettings)
    tts: TTSSettings = field(default_factory=TTSSettings)
    aliyun_ims: AliyunIMSSettings = field(default_factory=AliyunIMSSettings)
    temp_media: TempMediaSettings = field(default_factory=TempMediaSettings)
    wechatpay: WechatPaySettings = field(default_factory=WechatPaySettings)
    sms: SMSSettings = field(default_factory=SMSSettings)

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
    wechatpay = data.get("wechatpay", {})
    sms = data.get("sms", {})
    env = os.environ

    def zhuque_api_key(env_name: str, config_name: str) -> str:
        value = env.get(env_name, zhuque.get(config_name, ""))
        return value.strip() if isinstance(value, str) else ""

    return Settings(
        ffmpeg_path=str(env.get("FFMPEG_PATH", app.get("ffmpeg_path", ""))).strip(),
        dashscope_api_key=str(env.get("DASHSCOPE_API_KEY", app.get("dashscope_api_key", ""))).strip(),
        storage_dir=str(env.get("STORAGE_DIR", app.get("storage_dir", "storage"))),
        port=int(env.get("PORT", app.get("port", 8000))),
        job_workers=max(1, min(5, int(env.get("FUNCUT_JOB_WORKERS", app.get("job_workers", Settings.job_workers))))),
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
            model_api_key=zhuque_api_key("ZHUQUE_MODEL_API_KEY", "model_api_key"),
            tool_api_key=zhuque_api_key("ZHUQUE_TOOL_API_KEY", "tool_api_key"),
            auth_id=str(env.get("ZHUQUE_AUTH_ID", zhuque.get("auth_id", ZhuqueSettings.auth_id))).strip(),
            operator=env.get("ZHUQUE_OPERATOR", zhuque.get("operator", "")),
            timeout=int(env.get("ZHUQUE_TIMEOUT", zhuque.get("timeout", ZhuqueSettings.timeout))),
            submit_timeout=int(env.get("ZHUQUE_SUBMIT_TIMEOUT", zhuque.get("submit_timeout", ZhuqueSettings.submit_timeout))),
            submit_retries=int(env.get("ZHUQUE_SUBMIT_RETRIES", zhuque.get("submit_retries", ZhuqueSettings.submit_retries))),
            poll_interval=float(env.get("ZHUQUE_POLL_INTERVAL", zhuque.get("poll_interval", ZhuqueSettings.poll_interval))),
            narration_task_code=str(env.get("ZHUQUE_NARRATION_TASK_CODE", zhuque.get("narration_task_code", ""))).strip(),
            highlight_task_code=str(env.get("ZHUQUE_HIGHLIGHT_TASK_CODE", zhuque.get("highlight_task_code", ""))).strip(),
            tts_task_code=str(env.get("ZHUQUE_TTS_TASK_CODE", zhuque.get("tts_task_code", ""))).strip(),
            multilingual_tts_task_code=str(env.get("ZHUQUE_MULTILINGUAL_TTS_TASK_CODE", zhuque.get("multilingual_tts_task_code", ""))).strip(),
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
            zhuque_multilingual_model=str(env.get("ZHUQUE_MULTILINGUAL_TTS_MODEL", tts.get("zhuque_multilingual_model", TTSSettings.zhuque_multilingual_model))).strip(),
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
        wechatpay=WechatPaySettings(
            enabled=str(env.get("WECHATPAY_ENABLED", wechatpay.get("enabled", False))).lower() in {"1", "true", "yes", "on"},
            appid=str(env.get("WECHATPAY_APPID", wechatpay.get("appid", ""))).strip(),
            mchid=str(env.get("WECHATPAY_MCHID", wechatpay.get("mchid", ""))).strip(),
            api_v3_key_file=str(env.get("WECHATPAY_API_V3_KEY_FILE", wechatpay.get("api_v3_key_file", ""))).strip(),
            merchant_private_key_file=str(env.get("WECHATPAY_MERCHANT_PRIVATE_KEY_FILE", wechatpay.get("merchant_private_key_file", ""))).strip(),
            merchant_certificate_file=str(env.get("WECHATPAY_MERCHANT_CERTIFICATE_FILE", wechatpay.get("merchant_certificate_file", ""))).strip(),
            merchant_serial_no=str(env.get("WECHATPAY_MERCHANT_SERIAL_NO", wechatpay.get("merchant_serial_no", ""))).strip(),
            wechatpay_public_key_file=str(env.get("WECHATPAY_PUBLIC_KEY_FILE", wechatpay.get("wechatpay_public_key_file", ""))).strip(),
            wechatpay_public_key_id=str(env.get("WECHATPAY_PUBLIC_KEY_ID", wechatpay.get("wechatpay_public_key_id", ""))).strip(),
            notify_url=str(env.get("WECHATPAY_NOTIFY_URL", wechatpay.get("notify_url", ""))).strip(),
            timeout=int(env.get("WECHATPAY_TIMEOUT", wechatpay.get("timeout", 20))),
            payment_window_minutes=int(env.get("WECHATPAY_WINDOW_MINUTES", wechatpay.get("payment_window_minutes", 120))),
        ),
        sms=SMSSettings(
            enabled=str(env.get("SMS_ENABLED", sms.get("enabled", False))).lower() in {"1", "true", "yes", "on"},
            base_url=str(env.get("SMS_BASE_URL", sms.get("base_url", ""))).strip().rstrip("/"),
            sign_key_file=str(env.get("SMS_SIGN_KEY_FILE", sms.get("sign_key_file", ""))).strip(),
            timeout=int(env.get("SMS_TIMEOUT", sms.get("timeout", 10))),
        ),
    )


settings = _load()
settings.jobs_root.mkdir(parents=True, exist_ok=True)
