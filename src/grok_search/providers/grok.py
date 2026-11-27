import json
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Optional

import httpx
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_random_exponential
from tenacity.wait import wait_base

from ..config import config
from ..logger import log_debug
from ..utils import fetch_prompt, search_prompt
from .base import BaseSearchProvider

RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}


def get_local_time_info() -> str:
    """获取本地时间信息，用于注入到搜索查询中"""
    try:
        local_tz = datetime.now().astimezone().tzinfo
        local_now = datetime.now(local_tz)
    except Exception:
        local_now = datetime.now(timezone.utc)

    weekdays_cn = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    weekday = weekdays_cn[local_now.weekday()]

    return (
        f"[Current Time Context]\n"
        f"- Date: {local_now.strftime('%Y-%m-%d')} ({weekday})\n"
        f"- Time: {local_now.strftime('%H:%M:%S')}\n"
        f"- Timezone: {local_now.tzname() or 'Local'}\n"
    )


def _is_retryable_exception(exc) -> bool:
    """检查异常是否可重试"""
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.ConnectError, httpx.RemoteProtocolError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_STATUS_CODES
    return False


class _WaitWithRetryAfter(wait_base):
    """等待策略：优先使用 Retry-After 头，否则使用指数退避"""

    def __init__(self, multiplier: float, max_wait: int):
        self._base_wait = wait_random_exponential(multiplier=multiplier, max=max_wait)
        self._protocol_error_base = 3.0

    def __call__(self, retry_state):
        if retry_state.outcome and retry_state.outcome.failed:
            exc = retry_state.outcome.exception()
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                retry_after = self._parse_retry_after(exc.response)
                if retry_after is not None:
                    return retry_after
            if isinstance(exc, httpx.RemoteProtocolError):
                return self._base_wait(retry_state) + self._protocol_error_base
        return self._base_wait(retry_state)

    def _parse_retry_after(self, response: httpx.Response) -> Optional[float]:
        """解析 Retry-After 头（支持秒数或 HTTP 日期格式）"""
        header = response.headers.get("Retry-After")
        if not header:
            return None
        header = header.strip()

        if header.isdigit():
            return float(header)

        try:
            retry_dt = parsedate_to_datetime(header)
            if retry_dt.tzinfo is None:
                retry_dt = retry_dt.replace(tzinfo=timezone.utc)
            delay = (retry_dt - datetime.now(timezone.utc)).total_seconds()
            return max(0.0, delay)
        except (TypeError, ValueError):
            return None


def _extract_structured_citations(payload: dict) -> list[dict]:
    """从 OpenAI/Grok 兼容响应帧中提取 annotations 与 citations 信源。"""
    extracted: list[dict] = []

    def _add_entry(url_val, title_val=None, desc_val=None) -> None:
        if not isinstance(url_val, str):
            return
        url = url_val.strip()
        if not url.startswith(("http://", "https://")):
            return
        entry: dict = {"url": url, "provider": "grok"}
        if isinstance(title_val, str) and title_val.strip():
            entry["title"] = title_val.strip()
        if isinstance(desc_val, str) and desc_val.strip():
            entry["description"] = desc_val.strip()
        extracted.append(entry)

    def _consume_annotations(raw_annotations) -> None:
        if not isinstance(raw_annotations, list):
            return
        for ann in raw_annotations:
            if not isinstance(ann, dict):
                continue
            nested = ann.get("url_citation")
            if isinstance(nested, dict):
                _add_entry(
                    nested.get("url"),
                    nested.get("title"),
                    nested.get("content") or nested.get("snippet"),
                )
            else:
                _add_entry(
                    ann.get("url") or ann.get("href"),
                    ann.get("title") or ann.get("name"),
                    ann.get("description") or ann.get("snippet") or ann.get("content"),
                )

    def _consume_citations(raw_citations) -> None:
        if not isinstance(raw_citations, list):
            return
        for item in raw_citations:
            if isinstance(item, str):
                _add_entry(item)
            elif isinstance(item, dict):
                _add_entry(
                    item.get("url") or item.get("href") or item.get("link"),
                    item.get("title") or item.get("name"),
                    item.get("description") or item.get("snippet") or item.get("content"),
                )

    choices = payload.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            for container_key in ("delta", "message"):
                container = choice.get(container_key)
                if isinstance(container, dict):
                    _consume_annotations(container.get("annotations"))
                    _consume_citations(container.get("citations"))

    _consume_annotations(payload.get("annotations"))
    _consume_citations(payload.get("citations"))
    return extracted


class GrokSearchProvider(BaseSearchProvider):
    def __init__(self, api_url: str, api_key: str, model: str | None = None):
        super().__init__(api_url, api_key)
        self.model = model or config._DEFAULT_MODEL
        self.last_citations: list[dict] = []

    def get_provider_name(self) -> str:
        return "Grok"

    async def search(self, query: str, platform: str = "", ctx=None) -> str:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        platform_prompt = ""
        if platform:
            platform_prompt = (
                "\n\nYou should search the web for the information you need, "
                f"and focus on these platform: {platform}\n"
            )

        time_context = get_local_time_info() + "\n"
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": search_prompt},
                {"role": "user", "content": time_context + query + platform_prompt},
            ],
            "stream": True,
        }

        log_debug(f"Grok search prompt prepared (platform={platform!r})")
        return await self._execute_stream_with_retry(headers, payload, ctx, total_attempts=1)

    async def fetch(self, url: str, ctx=None) -> str:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": fetch_prompt},
                {"role": "user", "content": url + "\n获取该网页内容并返回其结构化Markdown格式"},
            ],
            "stream": True,
        }
        return await self._execute_stream_with_retry(headers, payload, ctx)

    async def _parse_streaming_response(self, response, ctx=None) -> str:
        content_parts: list[str] = []
        full_body_buffer: list[str] = []
        collected_citations: list[dict] = []
        self.last_citations = []

        async for line in response.aiter_lines():
            line = line.strip()
            if not line:
                continue

            full_body_buffer.append(line)

            # 兼容 "data: {...}" 和 "data:{...}" 两种 SSE 格式
            if line.startswith("data:"):
                if line in ("data: [DONE]", "data:[DONE]"):
                    continue
                try:
                    json_str = line[5:].lstrip()
                    data = json.loads(json_str)
                    if not isinstance(data, dict):
                        continue
                    collected_citations.extend(_extract_structured_citations(data))
                    choices = data.get("choices")
                    if isinstance(choices, list) and choices:
                        first = choices[0]
                        delta = first.get("delta") if isinstance(first, dict) else None
                        if isinstance(delta, dict):
                            chunk = delta.get("content")
                            if isinstance(chunk, str):
                                content_parts.append(chunk)
                except (json.JSONDecodeError, IndexError, TypeError):
                    continue

        content = "".join(content_parts)

        if not content and full_body_buffer:
            try:
                full_text = "".join(full_body_buffer)
                data = json.loads(full_text)
                if isinstance(data, dict):
                    collected_citations.extend(_extract_structured_citations(data))
                    choices = data.get("choices")
                    if isinstance(choices, list) and choices:
                        first = choices[0]
                        message = first.get("message") if isinstance(first, dict) else None
                        if isinstance(message, dict):
                            msg_content = message.get("content")
                            if isinstance(msg_content, str):
                                content = msg_content
            except (json.JSONDecodeError, TypeError):
                pass

        if collected_citations:
            from ..sources import merge_sources

            self.last_citations = merge_sources(collected_citations)

        log_debug(f"Grok response length={len(content)}, citations={len(self.last_citations)}")
        return content

    async def _execute_stream_with_retry(
        self,
        headers: dict,
        payload: dict,
        ctx=None,
        total_attempts: int | None = None,
    ) -> str:
        """执行带重试机制的流式 HTTP 请求"""
        timeout = httpx.Timeout(connect=6.0, read=120.0, write=10.0, pool=None)
        if total_attempts is not None and total_attempts < 1:
            raise ValueError("total_attempts must be at least 1")
        attempts = total_attempts if total_attempts is not None else max(1, config.retry_max_attempts + 1)
        endpoint = f"{self.api_url.rstrip('/')}/chat/completions"

        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(attempts),
                wait=_WaitWithRetryAfter(config.retry_multiplier, config.retry_max_wait),
                retry=retry_if_exception(_is_retryable_exception),
                reraise=True,
            ):
                with attempt:
                    async with client.stream(
                        "POST",
                        endpoint,
                        headers=headers,
                        json=payload,
                    ) as response:
                        response.raise_for_status()
                        return await self._parse_streaming_response(response, ctx)
