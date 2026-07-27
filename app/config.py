"""读取 config.toml 的全局配置。"""
import tomllib
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class LLMSettings:
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    api_key: str = ""
    model: str = "qwen-plus"
    max_tokens: int = 8192
    timeout: int = 180


@dataclass
class TTSSettings:
    provider: str = "aliyun"
    api_key: str = ""
    model: str = "eleven_multilingual_v2"
    default_voice: str = "qwen_jennifer"
    aliyun_model: str = "qwen3-tts-flash"
    aliyun_voice: str = "Jennifer"


@dataclass
class AliyunIMSSettings:
    access_key_id: str = ""
    access_key_secret: str = ""
    oss_bucket: str = ""
    region: str = "cn-beijing"


@dataclass
class Settings:
    ffmpeg_path: str = ""
    dashscope_api_key: str = ""
    replicate_api_token: str = ""
    storage_dir: str = "storage"
    port: int = 8000
    llm: LLMSettings = field(default_factory=LLMSettings)
    tts: TTSSettings = field(default_factory=TTSSettings)
    aliyun_ims: AliyunIMSSettings = field(default_factory=AliyunIMSSettings)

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
    tts = data.get("tts", {})
    aliyun_ims = data.get("aliyun_ims", {})
    env = os.environ
    return Settings(
        ffmpeg_path=str(env.get("FFMPEG_PATH", app.get("ffmpeg_path", ""))).strip(),
        dashscope_api_key=str(env.get("DASHSCOPE_API_KEY", app.get("dashscope_api_key", ""))).strip(),
        replicate_api_token=str(env.get("REPLICATE_API_TOKEN", app.get("replicate_api_token", ""))).strip(),
        storage_dir=str(env.get("STORAGE_DIR", app.get("storage_dir", "storage"))),
        port=int(env.get("PORT", app.get("port", 8000))),
        llm=LLMSettings(
            base_url=str(env.get("LLM_BASE_URL", llm.get("base_url", LLMSettings.base_url))).strip().rstrip("/"),
            api_key=str(env.get("LLM_API_KEY", llm.get("api_key", ""))).strip(),
            model=str(env.get("LLM_MODEL", llm.get("model", LLMSettings.model))).strip(),
            max_tokens=int(env.get("LLM_MAX_TOKENS", llm.get("max_tokens", LLMSettings.max_tokens))),
            timeout=int(env.get("LLM_TIMEOUT", llm.get("timeout", LLMSettings.timeout))),
        ),
        tts=TTSSettings(
            provider=str(env.get("TTS_PROVIDER", tts.get("provider", TTSSettings.provider))).strip(),
            api_key=str(env.get("TTS_API_KEY", tts.get("api_key", ""))).strip(),
            model=str(env.get("TTS_MODEL", tts.get("model", TTSSettings.model))).strip(),
            default_voice=str(env.get("TTS_DEFAULT_VOICE", tts.get("default_voice", TTSSettings.default_voice))).strip(),
            aliyun_model=str(env.get("ALIYUN_TTS_MODEL", tts.get("aliyun_model", TTSSettings.aliyun_model))).strip(),
            aliyun_voice=str(env.get("ALIYUN_TTS_VOICE", tts.get("aliyun_voice", TTSSettings.aliyun_voice))).strip(),
        ),
        aliyun_ims=AliyunIMSSettings(
            access_key_id=str(env.get("ALIYUN_ACCESS_KEY_ID", aliyun_ims.get("access_key_id", ""))).strip(),
            access_key_secret=str(env.get("ALIYUN_ACCESS_KEY_SECRET", aliyun_ims.get("access_key_secret", ""))).strip(),
            oss_bucket=str(env.get("ALIYUN_OSS_BUCKET", aliyun_ims.get("oss_bucket", ""))).strip(),
            region=str(env.get("ALIYUN_REGION", aliyun_ims.get("region", AliyunIMSSettings.region))).strip(),
        ),
    )


settings = _load()
settings.jobs_root.mkdir(parents=True, exist_ok=True)
