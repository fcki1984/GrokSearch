import os
from urllib.parse import urlsplit

from fastmcp.exceptions import ToolError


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
    def tavily_api_key(self) -> str:
        return os.getenv("TAVILY_API_KEY", "").strip()

    def headers(self) -> dict[str, str]:
        if not self.tavily_enabled:
            raise ToolError("Tavily 已禁用，请检查 TAVILY_ENABLED")
        if not self.tavily_api_key:
            raise ToolError("未配置 TAVILY_API_KEY")
        return {"Authorization": f"Bearer {self.tavily_api_key}"}


config = Config()
