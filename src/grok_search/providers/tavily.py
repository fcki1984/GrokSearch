import asyncio
import json

import httpx

from ..config import config


async def tavily_extract(url: str, *, deadline: float = 30.0, wait_for_fn=None) -> str | None:
    api_url = config.tavily_api_url
    api_key = config.tavily_api_key
    if not config.tavily_enabled or not api_key:
        return None
    endpoint = f"{api_url.rstrip('/')}/extract"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {"urls": [url], "format": "markdown"}
    wait_for = wait_for_fn or asyncio.wait_for

    async def _request() -> str | None:
        async with httpx.AsyncClient(timeout=deadline, follow_redirects=True) as client:
            response = await client.post(endpoint, headers=headers, json=body)
            response.raise_for_status()
            data = response.json()
            results = data.get("results") if isinstance(data, dict) else None
            if isinstance(results, list) and results:
                first = results[0]
                content = first.get("raw_content", "") if isinstance(first, dict) else ""
                return content if isinstance(content, str) and content.strip() else None
            return None

    try:
        return await wait_for(_request(), timeout=deadline)
    except Exception:
        return None


async def tavily_search(
    query: str,
    max_results: int = 6,
    *,
    deadline: float = 30.0,
    wait_for_fn=None,
) -> list[dict] | None:
    api_key = config.tavily_api_key
    if not config.tavily_enabled or not api_key:
        return None
    endpoint = f"{config.tavily_api_url.rstrip('/')}/search"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {
        "query": query,
        "max_results": max_results,
        "search_depth": "advanced",
        "include_raw_content": False,
        "include_answer": False,
    }
    wait_for = wait_for_fn or asyncio.wait_for

    async def _request() -> list[dict] | None:
        async with httpx.AsyncClient(timeout=deadline, follow_redirects=True) as client:
            response = await client.post(endpoint, headers=headers, json=body)
            response.raise_for_status()
            data = response.json()
            results = data.get("results", []) if isinstance(data, dict) else []
            if not isinstance(results, list) or not results:
                return None
            return [
                {
                    "title": r.get("title", ""),
                    "url": r.get("url", ""),
                    "content": r.get("content", ""),
                    "score": r.get("score", 0),
                }
                for r in results
                if isinstance(r, dict)
            ] or None

    try:
        return await wait_for(_request(), timeout=deadline)
    except Exception:
        return None


async def tavily_map(
    url: str,
    instructions: str | None = None,
    max_depth: int = 1,
    max_breadth: int = 20,
    limit: int = 50,
    timeout: int = 150,
    *,
    deadline: float = 30.0,
    wait_for_fn=None,
) -> str:
    api_url = config.tavily_api_url
    api_key = config.tavily_api_key
    if not config.tavily_enabled:
        return "配置错误: Tavily 已禁用"
    if not api_key:
        return "配置错误: TAVILY_API_KEY 未配置，请设置环境变量 TAVILY_API_KEY"

    effective_timeout = min(float(timeout), deadline)
    endpoint = f"{api_url.rstrip('/')}/map"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body: dict = {
        "url": url,
        "max_depth": max_depth,
        "max_breadth": max_breadth,
        "limit": limit,
        "timeout": effective_timeout,
    }
    if instructions:
        body["instructions"] = instructions
    wait_for = wait_for_fn or asyncio.wait_for

    async def _request() -> str:
        async with httpx.AsyncClient(timeout=effective_timeout, follow_redirects=True) as client:
            response = await client.post(endpoint, headers=headers, json=body)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                data = {}
            return json.dumps(
                {
                    "base_url": data.get("base_url", ""),
                    "results": data.get("results", []),
                    "response_time": data.get("response_time", 0),
                },
                ensure_ascii=False,
                indent=2,
            )

    try:
        return await wait_for(_request(), timeout=effective_timeout)
    except (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError):
        return f"映射超时: 请求超过{effective_timeout}秒"
    except httpx.HTTPStatusError as e:
        return f"HTTP错误: {e.response.status_code} - {e.response.text[:200]}"
    except Exception as e:
        return f"映射错误: {str(e)}"
