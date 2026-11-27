import json
import os
import tempfile
from pathlib import Path


def _parse_int_env(name: str, default: int, *, minimum: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    if minimum is not None and value < minimum:
        return minimum
    return value


def _parse_float_env(name: str, default: float, *, minimum: float | None = None) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    if minimum is not None and value < minimum:
        return minimum
    return value


class Config:
    _instance = None
    _SETUP_COMMAND = (
        'claude mcp add-json grok-search --scope user '
        '\'{"type":"stdio","command":"uvx","args":["--from",'
        '"git+https://github.com/fcki1984/GrokSearch@main","grok-search"],'
        '"env":{"GROK_API_URL":"your-api-url","GROK_API_KEY":"your-api-key"}}\''
    )
    _DEFAULT_MODEL = "grok-chat-fast"

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._config_file = None
            cls._instance._runtime_model = None
        return cls._instance

    @property
    def config_file(self) -> Path:
        if self._config_file is None:
            config_dir = Path.home() / ".config" / "grok-search"
            try:
                config_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                config_dir = Path.cwd() / ".grok-search"
                config_dir.mkdir(parents=True, exist_ok=True)
            self._config_file = config_dir / "config.json"
        return self._config_file

    def _load_config_file(self) -> dict:
        if not self.config_file.exists():
            return {}
        try:
            with open(self.config_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}

    def _save_config_file(self, config_data: dict) -> None:
        try:
            self.config_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.config_file, "w", encoding="utf-8") as f:
                json.dump(config_data, f, ensure_ascii=False, indent=2)
        except OSError as e:
            raise ValueError(f"无法保存配置文件: {str(e)}")

    @property
    def debug_enabled(self) -> bool:
        return os.getenv("GROK_DEBUG", "false").strip().lower() in ("true", "1", "yes")

    @property
    def retry_max_attempts(self) -> int:
        return _parse_int_env("GROK_RETRY_MAX_ATTEMPTS", 3, minimum=0)

    @property
    def retry_multiplier(self) -> float:
        return _parse_float_env("GROK_RETRY_MULTIPLIER", 1.0, minimum=0.0)

    @property
    def retry_max_wait(self) -> int:
        return _parse_int_env("GROK_RETRY_MAX_WAIT", 10, minimum=0)

    @property
    def grok_api_url(self) -> str:
        url = (os.getenv("GROK_API_URL") or "").strip()
        if not url:
            raise ValueError(
                f"Grok API URL 未配置！\n"
                f"请使用以下命令配置 MCP 服务器：\n{self._SETUP_COMMAND}"
            )
        return url

    @property
    def grok_api_key(self) -> str:
        key = (os.getenv("GROK_API_KEY") or "").strip()
        if not key:
            raise ValueError(
                f"Grok API Key 未配置！\n"
                f"请使用以下命令配置 MCP 服务器：\n{self._SETUP_COMMAND}"
            )
        return key

    @property
    def tavily_enabled(self) -> bool:
        return os.getenv("TAVILY_ENABLED", "true").strip().lower() in ("true", "1", "yes")

    @property
    def tavily_api_url(self) -> str:
        return (os.getenv("TAVILY_API_URL") or "https://api.tavily.com").strip()

    @property
    def tavily_api_key(self) -> str | None:
        key = os.getenv("TAVILY_API_KEY")
        return key.strip() if key and key.strip() else None

    @property
    def firecrawl_api_url(self) -> str:
        return (os.getenv("FIRECRAWL_API_URL") or "https://api.firecrawl.dev/v2").strip()

    @property
    def firecrawl_api_key(self) -> str | None:
        key = os.getenv("FIRECRAWL_API_KEY")
        return key.strip() if key and key.strip() else None

    @property
    def log_level(self) -> str:
        return os.getenv("GROK_LOG_LEVEL", "INFO").strip().upper()

    @property
    def log_dir(self) -> Path:
        log_dir_str = os.getenv("GROK_LOG_DIR", "logs").strip() or "logs"
        log_dir = Path(log_dir_str)
        if log_dir.is_absolute():
            return log_dir

        home_log_dir = Path.home() / ".config" / "grok-search" / log_dir_str
        try:
            home_log_dir.mkdir(parents=True, exist_ok=True)
            return home_log_dir
        except OSError:
            pass

        cwd_log_dir = Path.cwd() / log_dir_str
        try:
            cwd_log_dir.mkdir(parents=True, exist_ok=True)
            return cwd_log_dir
        except OSError:
            pass

        tmp_log_dir = Path(tempfile.gettempdir()) / "grok-search" / log_dir_str
        tmp_log_dir.mkdir(parents=True, exist_ok=True)
        return tmp_log_dir

    def apply_model_suffix(self, model: str) -> str:
        try:
            url = self.grok_api_url
        except ValueError:
            return model
        if "openrouter" in url.lower() and ":online" not in model:
            return f"{model}:online"
        return model

    def _apply_model_suffix(self, model: str) -> str:
        return self.apply_model_suffix(model)

    @property
    def grok_model(self) -> str:
        if self._runtime_model is not None:
            return self.apply_model_suffix(self._runtime_model)

        env_model = (os.getenv("GROK_MODEL") or "").strip()
        model = (
            env_model
            or self._load_config_file().get("model")
            or self._DEFAULT_MODEL
        )
        return self.apply_model_suffix(model)

    def set_model(self, model: str) -> None:
        cleaned = (model or "").strip()
        if not cleaned:
            raise ValueError("模型 ID 不能为空")
        config_data = self._load_config_file()
        config_data["model"] = cleaned
        self._save_config_file(config_data)
        self._runtime_model = cleaned

    def reset_runtime_model(self) -> None:
        self._runtime_model = None

    @staticmethod
    def _mask_api_key(key: str) -> str:
        """脱敏显示 API Key，只显示前后各 4 个字符"""
        if not key or len(key) <= 8:
            return "***"
        return f"{key[:4]}{'*' * (len(key) - 8)}{key[-4:]}"

    def get_config_info(self) -> dict:
        """获取配置信息（API Key 已脱敏）"""
        try:
            api_url = self.grok_api_url
            api_key_raw = self.grok_api_key
            api_key_masked = self._mask_api_key(api_key_raw)
            config_status = "✅ 配置完整"
        except ValueError as e:
            api_url = "未配置"
            api_key_masked = "未配置"
            config_status = f"❌ 配置错误: {str(e)}"

        return {
            "GROK_API_URL": api_url,
            "GROK_API_KEY": api_key_masked,
            "GROK_MODEL": self.grok_model,
            "GROK_DEBUG": self.debug_enabled,
            "GROK_LOG_LEVEL": self.log_level,
            "GROK_LOG_DIR": str(self.log_dir),
            "TAVILY_API_URL": self.tavily_api_url,
            "TAVILY_ENABLED": self.tavily_enabled,
            "TAVILY_API_KEY": self._mask_api_key(self.tavily_api_key) if self.tavily_api_key else "未配置",
            "FIRECRAWL_API_URL": self.firecrawl_api_url,
            "FIRECRAWL_API_KEY": self._mask_api_key(self.firecrawl_api_key) if self.firecrawl_api_key else "未配置",
            "config_status": config_status,
        }


config = Config()
