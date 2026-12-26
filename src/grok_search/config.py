import math
import os
from urllib.parse import urlsplit

from fastmcp.exceptions import ToolError

DEFAULT_SEARCH_TIMEOUT = 15.0
MAX_DEADLINE = 30.0
DEFAULT_MAX_CONCURRENCY = 5
DEFAULT_CACHE_TTL = 60.0
MAX_CACHE_TTL = 3600.0
DEFAULT_FETCH_MAX_CHARS = 30000
MAX_FETCH_CHARS = 200000
DEFAULT_BATCH_MAX_CHARS = 80000
MIN_BATCH_CHARS = 2000
MAX_BATCH_CHARS = 500000


def _enabled(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("true", "1", "yes")


class Config:
    @property
    def tavily_enabled(self) -> bool:
        return _enabled("TAVILY_ENABLED", "true")

    @property
    def tavily_api_url(self) -> str:
        value = os.getenv("TAVILY_API_URL", "https://api.tavily.com").strip().rstrip("/")
        try:
            url = urlsplit(value)
            _ = url.port
            if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                    or url.query or url.fragment or any(c.isspace() for c in value)):
                raise ValueError
        except ValueError:
            raise ToolError("TAVILY_API_URL 必须是 HTTP(S) API 根地址") from None
        return value

    @property
    def proxy_manager(self) -> bool:
        return _enabled("TAVILY_PROXY_MANAGER")

    @property
    def debug(self) -> bool:
        return _enabled("TAVILY_DEBUG")

    @property
    def search_timeout(self) -> float:
        raw = os.getenv("TAVILY_SEARCH_TIMEOUT", "").strip()
        if not raw:
            return DEFAULT_SEARCH_TIMEOUT
        try:
            value = float(raw)
        except ValueError:
            raise ToolError("TAVILY_SEARCH_TIMEOUT 必须是 1 到 30 之间的秒数") from None
        if not math.isfinite(value) or not (1.0 <= value <= MAX_DEADLINE):
            raise ToolError("TAVILY_SEARCH_TIMEOUT 必须是 1 到 30 之间的秒数")
        return value

    @property
    def max_concurrency(self) -> int:
        raw = os.getenv("TAVILY_MAX_CONCURRENCY", "").strip()
        if not raw:
            return DEFAULT_MAX_CONCURRENCY
        try:
            value = int(raw)
        except ValueError:
            raise ToolError("TAVILY_MAX_CONCURRENCY 必须是 1 到 5 之间的整数") from None
        if not (1 <= value <= DEFAULT_MAX_CONCURRENCY):
            raise ToolError("TAVILY_MAX_CONCURRENCY 必须是 1 到 5 之间的整数")
        return value

    @property
    def cache_ttl(self) -> float:
        raw = os.getenv("TAVILY_CACHE_TTL", "").strip()
        if not raw:
            return DEFAULT_CACHE_TTL
        try:
            value = float(raw)
        except ValueError:
            raise ToolError("TAVILY_CACHE_TTL 必须是 0 到 3600 之间的秒数") from None
        if not math.isfinite(value) or not (0.0 <= value <= MAX_CACHE_TTL):
            raise ToolError("TAVILY_CACHE_TTL 必须是 0 到 3600 之间的秒数")
        return value

    @property
    def fetch_max_chars(self) -> int:
        raw = os.getenv("TAVILY_FETCH_MAX_CHARS", "").strip()
        if not raw:
            return DEFAULT_FETCH_MAX_CHARS
        try:
            value = int(raw)
        except ValueError:
            raise ToolError("TAVILY_FETCH_MAX_CHARS 必须是 0 或 500 到 200000 之间的整数") from None
        if value != 0 and not (500 <= value <= MAX_FETCH_CHARS):
            raise ToolError("TAVILY_FETCH_MAX_CHARS 必须是 0 或 500 到 200000 之间的整数")
        return value

    @staticmethod
    def _batch_limit(key: str) -> int:
        raw = os.getenv(key, "").strip()
        if not raw:
            return DEFAULT_BATCH_MAX_CHARS
        try:
            value = int(raw)
        except ValueError:
            value = -1
        if value != 0 and not (MIN_BATCH_CHARS <= value <= MAX_BATCH_CHARS):
            raise ToolError(f"{key} 必须是 0 或 2000 到 500000 之间的整数")
        return value

    @property
    def fetch_batch_max_chars(self) -> int:
        return self._batch_limit("TAVILY_FETCH_BATCH_MAX_CHARS")

    @property
    def search_batch_max_chars(self) -> int:
        return self._batch_limit("TAVILY_SEARCH_BATCH_MAX_CHARS")

    @property
    def tavily_api_key(self) -> str:
        return os.getenv("TAVILY_API_KEY", "").strip()

    def headers(self) -> dict[str, str]:
        if not self.tavily_enabled:
            raise ToolError("Tavily 已禁用，请检查 TAVILY_ENABLED")
        if not self.tavily_api_key:
            raise ToolError("未配置 TAVILY_API_KEY")
        return {"Authorization": f"Bearer {self.tavily_api_key}"}


config = Config()
