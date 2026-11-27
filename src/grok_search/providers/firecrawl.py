import asyncio

import httpx

from ..config import config
from ..logger import log_info

_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}


async def firecrawl_search(query: str, limit: int = 14) -> list[dict] | None:
    api_key = config.firecrawl_api_key
    if not api_key:
        return None
    endpoint = f"{config.firecrawl_api_url.rstrip('/')}/search"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {"query": query, "limit": limit}
    try:
        async with httpx.AsyncClient(timeout=90.0, follow_redirects=True) as client:
            response = await client.post(endpoint, headers=headers, json=body)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                return None
            raw_data = payload.get("data")
            if isinstance(raw_data, dict):
                results = raw_data.get("web", [])
            elif isinstance(raw_data, list):
                results = raw_data
            else:
                results = []
            if not isinstance(results, list) or not results:
                return None
            return [
                {
                    "title": r.get("title", ""),
                    "url": r.get("url", ""),
                    "description": r.get("description", ""),
                }
                for r in results
                if isinstance(r, dict)
            ] or None
    except Exception:
        return None


async def firecrawl_scrape(url: str, ctx=None) -> str | None:
    api_url = config.firecrawl_api_url
    api_key = config.firecrawl_api_key
    if not api_key:
        return None
    endpoint = f"{api_url.rstrip('/')}/scrape"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    total_attempts = max(1, config.retry_max_attempts + 1)

    async with httpx.AsyncClient(timeout=90.0, follow_redirects=True) as client:
        for attempt in range(total_attempts):
            body = {
                "url": url,
                "formats": ["markdown"],
                "timeout": 60000,
                "waitFor": (attempt + 1) * 1500,
            }
            should_backoff = False
            try:
                response = await client.post(endpoint, headers=headers, json=body)
                response.raise_for_status()
                payload = response.json()
                raw_data = payload.get("data") if isinstance(payload, dict) else None
                markdown = raw_data.get("markdown", "") if isinstance(raw_data, dict) else ""
                if isinstance(markdown, str) and markdown.strip():
                    return markdown
                await log_info(
                    ctx,
                    f"Firecrawl: markdown为空, 重试 {attempt + 1}/{total_attempts}",
                    config.debug_enabled,
                )
            except httpx.HTTPStatusError as e:
                await log_info(ctx, f"Firecrawl HTTP error: {e.response.status_code}", config.debug_enabled)
                if e.response.status_code not in _RETRYABLE_STATUS_CODES:
                    return None
                should_backoff = True
            except httpx.TransportError as e:
                await log_info(ctx, f"Firecrawl error: {e}", config.debug_enabled)
                should_backoff = True
            except Exception as e:
                await log_info(ctx, f"Firecrawl error: {e}", config.debug_enabled)
                return None

            if should_backoff and attempt + 1 < total_attempts:
                delay = min(float(config.retry_max_wait), config.retry_multiplier * (2 ** attempt))
                if delay > 0:
                    await asyncio.sleep(delay)
    return None
