import asyncio
import json
import sys
import time
from contextlib import asynccontextmanager

import httpx
from fastmcp.exceptions import ToolError

from ..config import config

DEADLINE = 30.0


def _timing(operation: str, status: str, start: float) -> None:
    if config.debug:
        elapsed = (time.monotonic() - start) * 1000
        print(f"tavily operation={operation} status={status} elapsed_ms={elapsed:.0f}",
              file=sys.stderr, flush=True)


@asynccontextmanager
async def lifespan(server):
    async with httpx.AsyncClient(
        timeout=DEADLINE,
        follow_redirects=True,
        limits=httpx.Limits(keepalive_expiry=30),
    ) as client:
        yield {"http": client}


def failure_reason(value) -> str:
    """Map known failures without echoing upstream bodies, URLs or credentials."""
    detail = json.dumps(value, ensure_ascii=False).lower()
    for needle, reason in (
        ("invalid url format", "URL 校验失败 (Invalid URL format)"),
        ("not found", "页面不存在或无法访问"),
        ("access denied", "访问被拒绝"),
        ("forbidden", "访问被拒绝"),
        ("timed out", "提取超时"),
        ("timeout", "提取超时"),
        ("robots.txt", "站点抓取限制"),
        ("failed validation", "参数校验失败"),
    ):
        if needle in detail:
            return reason
    return "未能获取可用内容"


async def request(client: httpx.AsyncClient, operation: str, body: dict | None = None,
                  *, timeout: float = DEADLINE) -> dict:
    url = f"{config.tavily_api_url}/{operation}"
    headers = config.headers()
    if operation == "search" and config.proxy_manager:
        # TavilyProxyManager's cache key omits dates and several output options.
        url += "?no_cache=true"
    payload = None if body is None else {key: value for key, value in body.items() if value is not None}
    start = time.monotonic()
    deadline_at = start + timeout
    status = "cancelled"
    try:
        for attempt in range(2):
            remaining = deadline_at - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            call = client.get(url, headers=headers) if payload is None else client.post(url, headers=headers, json=payload)
            try:
                response = await asyncio.wait_for(call, timeout=remaining)
                break
            except httpx.RemoteProtocolError:
                # Retry once within the same deadline if a pooled keep-alive connection was closed by upstream.
                if attempt == 0 and (deadline_at - time.monotonic()) > 0:
                    continue
                raise
        status = f"http_{response.status_code}"
    except (asyncio.TimeoutError, httpx.TimeoutException):
        status = "timeout"
        raise ToolError(f"Tavily {operation} 超时（{timeout:g} 秒）") from None
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError):
        status = "network_error"
        raise ToolError(f"Tavily {operation} 网络请求失败") from None
    finally:
        _timing(operation, status, start)

    try:
        data = response.json()
    except ValueError:
        data = None
    if not response.is_success:
        status = response.status_code
        reason = {401: "认证失败", 403: "访问被拒绝", 429: "请求限流", 432: "额度不足"}.get(status)
        raise ToolError(f"Tavily {operation} HTTP {status}：{reason or failure_reason(data)}")
    if not isinstance(data, dict):
        raise ToolError(f"Tavily {operation} 响应不是有效 JSON 对象")
    if data.get("error"):
        raise ToolError(f"Tavily {operation}：{failure_reason(data['error'])}")
    if operation != "usage" and not isinstance(data.get("results"), list):
        raise ToolError(f"Tavily {operation} 响应缺少有效的 results 数组")
    return data


def _extract_mcp_usage(result) -> dict | None:
    if getattr(result, "isError", False):
        return None
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    for block in getattr(result, "content", None) or ():
        text = getattr(block, "text", None)
        if not isinstance(text, str) or not text.strip():
            continue
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


async def proxy_usage() -> dict:
    # Proxy versions differ in how they aggregate usage. Keep the upstream groups.
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    url = f"{config.tavily_api_url}/mcp"
    headers = config.headers()

    async def read_usage():
        async with httpx.AsyncClient(headers=headers, timeout=DEADLINE, follow_redirects=True) as client:
            async with streamable_http_client(url, http_client=client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool("tavily-usage", {})
                    return _extract_mcp_usage(result)

    start = time.monotonic()
    status = "error"
    try:
        data = await asyncio.wait_for(read_usage(), timeout=DEADLINE)
        if isinstance(data, dict):
            status = "ok"
    except asyncio.TimeoutError:
        status = "timeout"
        raise ToolError(f"获取代理用量超时（{DEADLINE:g} 秒）") from None
    except Exception:
        raise ToolError("无法获取代理用量，请检查代理的 /mcp 和认证配置") from None
    finally:
        _timing("proxy_usage", status, start)
    if not isinstance(data, dict):
        raise ToolError("代理未返回用量")
    return data
