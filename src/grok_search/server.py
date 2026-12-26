import asyncio
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from grok_search.config import config
from grok_search.publication import PublicationWindow, published_at
from grok_search.providers.tavily import DEADLINE, failure_reason, lifespan, proxy_usage, request
from grok_search.sources import SourcesCache, merge_sources, new_session_id

mcp = FastMCP("tavily-search", lifespan=lifespan)
_SOURCES_CACHE = SourcesCache(max_size=256)

Depth = Literal["basic", "advanced"]
PageFormat = Literal["markdown", "text"]
SearchDepth = Literal["basic", "fast", "ultra-fast", "advanced"]
Limit = Annotated[int, Field(ge=1, le=500)]
Timeout = Annotated[int, Field(ge=10, le=150)]
MaxDepth = Annotated[int, Field(ge=1, le=5)]
FetchMaxChars = Annotated[int | None, Field(ge=500, le=200000, description="Max characters per page body.")]


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _valid_url(value: str) -> bool:
    try:
        if any(char.isspace() for char in value):
            return False
        url = urlsplit(value)
        _ = url.port
        return url.scheme in ("http", "https") and bool(url.hostname) and url.username is None
    except ValueError:
        return False


def _source_rows(
    results: list,
    window: PublicationWindow,
    limit: int,
    *,
    seen_urls: set[str] | None = None,
) -> tuple[list[dict], dict, dict, int]:
    rows = []
    raw_content = {}
    counts = {"candidates": len(results), "missing_timestamp": 0, "outside_window": 0}
    for item in results:
        if not isinstance(item, dict):
            continue
        url = _text(item.get("url"))
        title, excerpt = _text(item.get("title")), _text(item.get("content"))
        if not _valid_url(url) or not (title or excerpt or _text(item.get("raw_content"))):
            continue
        row = {"url": url, "provider": "tavily", "title": title, "description": excerpt}
        original = _text(item.get("published_date"))
        stamp = published_at(original)
        if window.precise:
            if stamp is None:
                counts["missing_timestamp"] += 1
                continue
            if not window.contains(stamp):
                counts["outside_window"] += 1
                continue
        if stamp:
            row["published_date"] = stamp.isoformat()
            row["published_date_raw"] = original
        elif original:
            row["published_date"] = original
        if favicon := _text(item.get("favicon")):
            row["favicon"] = favicon
        if _text(item.get("raw_content")):
            raw_content.setdefault(url, item["raw_content"])
        if isinstance(item.get("score"), (float, int)):
            row["score"] = item["score"]
        rows.append(row)
    if results and not rows and not (counts["missing_timestamp"] or counts["outside_window"]):
        raise ToolError("Tavily search 返回了结果，但没有可用的网页来源")
    merged = merge_sources(rows)
    duplicate_skipped = 0
    if seen_urls is not None:
        fresh = []
        for row in merged:
            if row["url"] in seen_urls:
                duplicate_skipped += 1
            else:
                fresh.append(row)
        sources = fresh[:limit]
        seen_urls.update(s["url"] for s in sources)
    else:
        sources = merged[:limit]
    return (
        sources,
        {s["url"]: raw_content[s["url"]] for s in sources if s["url"] in raw_content},
        counts,
        duplicate_skipped,
    )


@mcp.tool
async def web_search(
    ctx: Context,
    query: str | None = None,
    queries: Annotated[list[str] | None, Field(min_length=1, max_length=5)] = None,
    deduplicate: Annotated[bool, "In batch queries, skip URLs already returned by earlier queries."] = True,
    platform: Annotated[str, "Keyword appended to the query."] = "",
    extra_sources: Annotated[int, Field(ge=0, le=20, description="Legacy count if max_results is omitted.")] = 0,
    max_results: Annotated[int | None, Field(ge=1, le=20, description="Per query, default 5.")] = None,
    topic: Literal["general", "news", "finance"] | None = None,
    search_depth: SearchDepth | None = None,
    time_range: Literal["day", "week", "month", "year", "d", "w", "m", "y"] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    include_domains: Annotated[list[str] | None, Field(max_length=300)] = None,
    exclude_domains: Annotated[list[str] | None, Field(max_length=150)] = None,
    country: str | None = None,
    auto_parameters: bool = False,
    chunks_per_source: Annotated[int | None, Field(ge=1, le=3)] = None,
    include_answer: bool | Depth = False,
    include_raw_content: bool | PageFormat = False,
    include_images: bool = False,
    include_image_descriptions: bool = False,
    include_favicon: bool = False,
    include_usage: bool = False,
) -> dict:
    """Search with query or parallel queries. Each returns excerpts, URLs and a session_id.
    Batch queries deduplicate repeated URLs across terms by default (set deduplicate=False to keep all).
    Oversized batches may trim raw pages and optional data. Check batch_truncated and use get_sources or web_fetch.
    Use time_range or start_date/end_date (YYYY-MM-DD or ISO timestamp with offset).
    Timestamps filter publication time, default to news and exclude answer/images. Country requires general."""
    if (query is None) == (queries is None):
        raise ToolError("请提供 query 或 queries，两者只能选一个")
    terms = list(dict.fromkeys(q.strip() for q in (queries if queries is not None else [query])))
    if not all(terms):
        raise ToolError("搜索词不能为空")
    if time_range and (start_date is not None or end_date is not None):
        raise ToolError("请选择 time_range 或具体日期范围")
    window = PublicationWindow.parse(start_date, end_date)
    if window.precise and (include_answer or include_images or include_image_descriptions):
        raise ToolError("按发布时间筛选时无法核实整批答案和图片的时间，请关闭答案和图片选项")
    topic = topic or ("news" if window.precise else "general")
    if country and topic != "general":
        raise ToolError("country 仅适用于 topic=general")
    effective_depth = search_depth or (None if auto_parameters else "basic")
    if chunks_per_source is not None and effective_depth != "advanced":
        raise ToolError("chunks_per_source 仅适用于 search_depth=advanced")
    search_timeout = config.search_timeout
    max_concurrency = config.max_concurrency
    batch_limit = config.search_batch_max_chars if queries is not None else 0
    _ = config.cache_ttl
    limit = max_results if max_results is not None else (extra_sources or 5)
    options = {
        "max_results": 20 if window.precise else limit,
        "topic": topic,
        "search_depth": effective_depth,
        "time_range": time_range,
        "start_date": window.start_date,
        "end_date": window.end_date,
        "include_domains": include_domains,
        "exclude_domains": exclude_domains,
        "country": country,
        "auto_parameters": auto_parameters,
        "chunks_per_source": chunks_per_source,
        "include_answer": include_answer,
        "include_raw_content": include_raw_content,
        "include_images": include_images or include_image_descriptions,
        "include_image_descriptions": include_image_descriptions,
        "include_favicon": include_favicon,
        "include_usage": include_usage,
    }

    async def fetch(term: str) -> dict:
        body = {"query": f"{term} {platform.strip()}".strip(), **options}
        return await request(ctx.lifespan_context["http"], "search", body, timeout=search_timeout)

    if queries is None:
        data = await fetch(terms[0])
        return await _search_result(data, window, limit, options)

    semaphore = asyncio.Semaphore(max_concurrency)

    async def bounded_fetch(term: str) -> dict:
        async with semaphore:
            return await fetch(term)

    outcomes = await asyncio.gather(*(bounded_fetch(term) for term in terms), return_exceptions=True)
    results, failed = [], []
    seen_urls: set[str] | None = set() if deduplicate else None
    for term, outcome in zip(terms, outcomes):
        if isinstance(outcome, BaseException) and not isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, Exception):
            reason = str(outcome) if isinstance(outcome, ToolError) else "搜索失败"
            failed.append({"query": term, "error": reason})
            continue
        try:
            rendered = await _search_result(outcome, window, limit, options, seen_urls=seen_urls)
        except ToolError as exc:
            failed.append({"query": term, "error": str(exc)})
        else:
            results.append({"query": term, **rendered})
    if not results:
        reasons = "；".join(f"[{i}] {item['error']}" for i, item in enumerate(failed, 1))
        raise ToolError(f"批量搜索全部失败：{reasons}")
    batch = {"results": results, "failed_results": failed}
    _apply_search_budget(batch, batch_limit)
    return batch


async def _search_result(
    data: dict,
    window: PublicationWindow,
    limit: int,
    options: dict,
    *,
    seen_urls: set[str] | None = None,
) -> dict:
    sources, raw_content, counts, duplicate_skipped = _source_rows(
        data["results"], window, limit, seen_urls=seen_urls
    )
    session_id = new_session_id()
    await _SOURCES_CACHE.set(session_id, sources)
    sections = []
    for index, row in enumerate(sources, 1):
        published = f" ({row['published_date']})" if row.get("published_date") else ""
        snippet = row["description"]
        if len(snippet) > 700:
            snippet = snippet[:700] + "…"
        sections.append(f"[{index}] {row['title']}{published}\n{row['url']}\n{snippet}".rstrip())
    empty_message = (
        "All matching URLs were already included in earlier queries in this batch."
        if duplicate_skipped
        else "No matching sources found."
    )
    result = {
        "session_id": session_id,
        "content": "\n\n".join(sections) or empty_message,
        "sources_count": len(sources),
        "content_source": "tavily",
    }
    if duplicate_skipped:
        result["duplicate_urls_skipped"] = duplicate_skipped
    if window.precise:
        result["time_filter"] = counts
        if not sources and not duplicate_skipped:
            result["content"] = "No candidate had a verified publication time in this window."
    if options["include_raw_content"]:
        result["raw_content"] = raw_content
    for field in ("answer", "images", "usage"):
        if options["include_" + field] and data.get(field) is not None:
            result[field] = data[field]
    return result


@mcp.tool(
    name="get_sources",
    description="Get cached sources and full excerpts by session_id from web_search.",
    meta={"version": "1.0.0", "author": "guda.studio"},
)
async def get_sources(session_id: str) -> dict:
    sources = await _SOURCES_CACHE.get(session_id)
    if sources is None:
        return {
            "session_id": session_id,
            "sources": [],
            "sources_count": 0,
            "error": "session_id_not_found_or_expired",
        }
    return {"session_id": session_id, "sources": sources, "sources_count": len(sources)}


def _pages(data: dict) -> tuple[list[dict], list[dict]]:
    pages, failed = [], []
    seen_pages: set[str] = set()
    empty_urls: list[str] = []
    for item in data["results"]:
        if not isinstance(item, dict):
            continue
        url = _text(item.get("url"))
        if not _valid_url(url) or url in seen_pages:
            continue
        if not _text(item.get("raw_content")):
            if url not in empty_urls:
                empty_urls.append(url)
            continue
        seen_pages.add(url)
        page = {"url": url}
        for key in ("title", "raw_content", "images", "favicon"):
            if key in item:
                page[key] = item[key]
        pages.append(page)
    for url in empty_urls:
        if url not in seen_pages:
            failed.append({"url": url, "error": "未返回正文"})
    failures = data.get("failed_results")
    if isinstance(failures, list):
        for item in failures:
            if isinstance(item, dict):
                url = _text(item.get("url"))
                failed.append({"url": url if _valid_url(url) else "",
                               "error": failure_reason(item.get("error"))})
    return pages, failed


def _json_len(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _json_str_len(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False)) - 2


def _slice_to_json_budget(text: str, max_json_chars: int) -> str:
    if max_json_chars <= 0:
        return ""
    if _json_str_len(text) <= max_json_chars:
        return text
    if max_json_chars == 1:
        return "…"
    lo, hi = 0, min(len(text), max_json_chars - 1)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _json_str_len(text[:mid]) + 1 <= max_json_chars:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "…"


def _water_fill(needs: list[int], budget: int) -> list[int]:
    alloc = [0] * len(needs)
    remaining = list(range(len(needs)))
    left = max(0, budget)
    while remaining and left > 0:
        share = left // len(remaining)
        if share == 0:
            for idx in remaining[:left]:
                alloc[idx] += 1
            break
        next_remaining = []
        progressed = False
        for idx in remaining:
            need = needs[idx] - alloc[idx]
            if need <= share:
                alloc[idx] += need
                left -= need
                progressed = True
            else:
                alloc[idx] += share
                left -= share
                next_remaining.append(idx)
        remaining = next_remaining
        if not progressed:
            for idx in remaining[:left]:
                alloc[idx] += 1
            break
    return alloc


def _truncate_pages(pages: list[dict], max_chars: int) -> list[int]:
    orig_lengths = [len(page.get("raw_content", "")) for page in pages]
    if max_chars <= 0:
        return orig_lengths
    for page, orig_len in zip(pages, orig_lengths):
        text = page.get("raw_content", "")
        if orig_len > max_chars:
            truncated = text[:max_chars] + "…"
            page["raw_content"] = truncated
            page["truncated"] = True
            page["original_length"] = orig_len
            page["returned_length"] = len(truncated)
    return orig_lengths


def _batch_overflow(result: dict, limit: int) -> None:
    """Even mandatory identifiers may not fit. Keep failure details whenever possible."""
    failures = result.get("failed_results", [])
    summary = {
        "batch_budget_chars": limit, "batch_truncated": True,
        "error": "整批定位信息已超过返回上限，请缩小范围或分批重试。",
        "results": [], "omitted_results": len(result.get("results", [])),
        "failed_results": failures,
    }
    if _json_len(summary) > limit:
        summary["omitted_failures"] = len(failures)
        summary["failed_results"] = []
    result.clear()
    result.update(summary)


def _apply_search_budget(batch: dict, limit: int) -> None:
    if not limit or _json_len(batch) <= limit:
        return
    batch.update(batch_truncated=True, batch_budget_chars=limit,
                 truncation_note="已裁剪批量结果。用 get_sources 查看各检索词的来源，按需用 web_fetch 读取原文。")
    bodies = []
    for row in batch["results"]:
        for url, text in row.get("raw_content", {}).items():
            bodies.append((row["raw_content"], url, text))
            row["raw_content"][url] = ""
    if _json_len(batch) > limit:
        for row in batch["results"]:
            omitted = [k for k in ("images", "answer", "usage", "raw_content") if k in row]
            for key in omitted:
                del row[key]
            if omitted:
                row["omitted_fields"] = omitted
        bodies = []
    if _json_len(batch) > limit:
        for row in batch["results"]:
            bodies.append((row, "content", row["content"]))
            row["content"] = ""
    # Preserve query/session mapping and partial failures before sharing the remaining text budget.
    left = limit - _json_len(batch)
    if left < len(bodies):
        _batch_overflow(batch, limit)
        return
    allocations = _water_fill([_json_str_len(text) for _, _, text in bodies], left)
    for (owner, key, text), cap in zip(bodies, allocations):
        owner[key] = _slice_to_json_budget(text, cap)
    if _json_len(batch) > limit:
        _batch_overflow(batch, limit)


def _apply_batch_budget(result: dict, orig_lengths: list[int], batch_limit: int) -> None:
    pages = result.get("results")
    if batch_limit <= 0 or _json_len(result) <= batch_limit:
        return

    texts = [page.get("raw_content", "") for page in pages]
    was_truncated = [bool(page.get("truncated")) for page in pages]
    result["batch_truncated"] = True
    result["batch_budget_chars"] = batch_limit
    result["truncation_note"] = (
        "整批返回已按总字符预算裁剪以保留全部 URL 与失败清单；如需精读某页，请单独调用 web_fetch(url=..., max_chars=...)。"
    )

    # Measure structural overhead (all URLs, titles, failed_results, images/usage, and worst-case truncation fields).
    for page, orig_len in zip(pages, orig_lengths):
        page["raw_content"] = ""
        page["truncated"] = True
        page["original_length"] = orig_len
        page["returned_length"] = orig_len
    # Do not let optional metadata displace every page body. Drop large fields
    # only when needed and tell the caller exactly what was omitted.
    reserve = sum(min(_json_str_len(text), 128) for text in texts)
    skeleton_len = _json_len(result)
    for key in ("images", "favicon", "usage", "title", "response_time", "base_url"):
        if skeleton_len + reserve <= batch_limit:
            break
        for obj in [result, *pages]:
            if key in obj:
                value = obj.pop(key)
                obj.setdefault("omitted_fields", {})[key] = len(value) if isinstance(value, list) else 1
        skeleton_len = _json_len(result)
    if skeleton_len + len(pages) > batch_limit:
        _batch_overflow(result, batch_limit)
        return
    body_budget = batch_limit - skeleton_len

    needs = [_json_str_len(text) for text in texts]
    allocs = _water_fill(needs, body_budget)

    for page, text, orig_len, was_trunc, alloc in zip(pages, texts, orig_lengths, was_truncated, allocs):
        fitted = _slice_to_json_budget(text, alloc)
        page["raw_content"] = fitted
        if was_trunc or fitted != text:
            page["truncated"] = True
            page["original_length"] = orig_len
            page["returned_length"] = len(fitted)
        else:
            page.pop("truncated", None)
            page.pop("original_length", None)
            page.pop("returned_length", None)
    if _json_len(result) > batch_limit:
        _batch_overflow(result, batch_limit)


@mcp.tool(output_schema=None)
async def web_fetch(
    ctx: Context,
    url: str | None = None,
    urls: Annotated[list[str] | None, Field(min_length=1, max_length=20)] = None,
    extract_depth: Depth = "basic",
    format: PageFormat = "markdown",
    max_chars: FetchMaxChars = None,
    include_images: bool = False,
    include_image_descriptions: bool = False,
    include_favicon: bool = False,
    include_usage: bool = False,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    country: str | None = None,
) -> str | dict:
    """Extract page text from either url or urls. Batches and metadata requests return results and failed_results.
    max_chars caps each page (default TAVILY_FETCH_MAX_CHARS=30000); batches also share a total JSON output budget (TAVILY_FETCH_BATCH_MAX_CHARS=80000)."""
    if (url is None) == (urls is None):
        raise ToolError("请提供 url 或 urls，两者只能选一个")
    targets = list(dict.fromkeys(target.strip() for target in (urls if urls is not None else [url])))
    if not all(_valid_url(target) for target in targets):
        raise ToolError("请提供有效的 HTTP(S) 网页地址")
    char_limit = max_chars if max_chars is not None else config.fetch_max_chars
    batch_limit = config.fetch_batch_max_chars if urls is not None else 0
    _ = config.cache_ttl
    body = {
        "urls": targets,
        "extract_depth": extract_depth,
        "format": format,
        "include_images": include_images or include_image_descriptions,
        "include_image_descriptions": include_image_descriptions,
        "include_favicon": include_favicon,
        "include_usage": include_usage,
        "include_domains": include_domains,
        "exclude_domains": exclude_domains,
        "country": country,
    }
    data = await request(ctx.lifespan_context["http"], "extract", body)
    pages, failed = _pages(data)
    if not pages:
        reason = failed[0]["error"] if failed else "未返回正文"
        raise ToolError(f"Tavily extract 提取失败（{len(targets)} 个网址）：{reason}")
    if url is not None and not (body["include_images"] or include_favicon or include_usage):
        body_text = pages[0]["raw_content"]
        if char_limit > 0 and len(body_text) > char_limit:
            return (
                f"{body_text[:char_limit]}\n\n"
                f"[内容已截断：显示前 {char_limit} / 共 {len(body_text)} 字符；如需更多内容请增大 max_chars]"
            )
        return body_text
    orig_lengths = _truncate_pages(pages, char_limit)
    result = {"results": pages, "failed_results": failed}
    if include_usage and "usage" in data:
        result["usage"] = data["usage"]
    _apply_batch_budget(result, orig_lengths, batch_limit)
    return result


async def _site_request(ctx: Context, operation: str, *, url: str, instructions: str,
                        timeout: int, max_chars: int = 0, batch_max_chars: int = 0, **options) -> dict:
    cleaned_url = url.strip()
    if not _valid_url(cleaned_url):
        raise ToolError("请提供有效的 HTTP(S) 网站地址")
    deadline = min(timeout, DEADLINE)
    body = {"url": cleaned_url, "instructions": instructions.strip() or None,
            "timeout": int(deadline), **options}
    data = await request(ctx.lifespan_context["http"], operation, body, timeout=deadline)
    result = {"base_url": data.get("base_url", cleaned_url), "response_time": data.get("response_time")}
    orig_lengths: list[int] = []
    if operation == "map":
        result["results"] = [s for s in data["results"] if isinstance(s, str) and _valid_url(s)]
        if data["results"] and not result["results"]:
            raise ToolError("Tavily map 没有返回有效链接")
    else:
        pages, failed = _pages(data)
        if not pages and (data["results"] or failed):
            raise ToolError("Tavily crawl 未返回可用正文")
        orig_lengths = _truncate_pages(pages, max_chars)
        result["results"] = pages
        result["failed_results"] = failed
    for field in ("usage", "images", "favicon"):
        if options.get("include_" + field) and field in data:
            result[field] = data[field]
    if operation != "map":
        _apply_batch_budget(result, orig_lengths, batch_max_chars)
    return result


@mcp.tool
async def web_map(
    url: str,
    ctx: Context,
    instructions: str = "",
    max_depth: MaxDepth = 1,
    max_breadth: Limit = 20,
    limit: Limit = 50,
    timeout: Timeout = 30,
    select_paths: list[str] | None = None,
    select_domains: list[str] | None = None,
    exclude_paths: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    allow_external: bool = False,
    include_usage: bool = False,
) -> dict:
    """List URLs discovered on a site. Path and domain filters accept regex. Timeout is capped at 30s."""
    return await _site_request(
        ctx, "map", url=url, instructions=instructions, timeout=timeout, max_depth=max_depth,
        max_breadth=max_breadth, limit=limit, select_paths=select_paths, select_domains=select_domains,
        exclude_paths=exclude_paths, exclude_domains=exclude_domains, allow_external=allow_external,
        include_usage=include_usage,
    )


@mcp.tool
async def web_crawl(
    url: str,
    ctx: Context,
    instructions: str = "",
    max_depth: MaxDepth = 1,
    max_breadth: Limit = 20,
    limit: Limit = 5,
    timeout: Timeout = 30,
    select_paths: list[str] | None = None,
    select_domains: list[str] | None = None,
    exclude_paths: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    allow_external: bool = False,
    include_images: bool = False,
    extract_depth: Depth = "basic",
    format: PageFormat = "markdown",
    max_chars: FetchMaxChars = None,
    include_favicon: bool = False,
    include_usage: bool = False,
) -> dict:
    """Crawl a site and extract page text. Path and domain filters accept regex. Timeout is capped at 30s.
    max_chars caps each page; total JSON output also shares TAVILY_FETCH_BATCH_MAX_CHARS (default 80000)."""
    char_limit = max_chars if max_chars is not None else config.fetch_max_chars
    batch_limit = config.fetch_batch_max_chars
    return await _site_request(
        ctx, "crawl", url=url, instructions=instructions, timeout=timeout, max_chars=char_limit,
        batch_max_chars=batch_limit, max_depth=max_depth, max_breadth=max_breadth, limit=limit,
        select_paths=select_paths, select_domains=select_domains, exclude_paths=exclude_paths,
        exclude_domains=exclude_domains, allow_external=allow_external, include_images=include_images,
        extract_depth=extract_depth, format=format, include_favicon=include_favicon,
        include_usage=include_usage,
    )


@mcp.tool
async def get_usage(ctx: Context) -> dict:
    """Get Tavily usage and quota figures for the key or account."""
    if config.proxy_manager:
        data = await proxy_usage()
    else:
        data = await request(ctx.lifespan_context["http"], "usage")
    metrics = {
        "usage", "limit", "plan_usage", "plan_limit", "paygo_usage", "paygo_limit",
        "search_usage", "extract_usage", "map_usage", "crawl_usage", "research_usage",
    }
    result = {}
    for scope in ("key", "account"):
        group = data.get(scope)
        if isinstance(group, dict):
            values = {k: v for k, v in group.items() if k in metrics and type(v) in (float, int)}
            if values:
                result[scope] = values
    if not result:
        raise ToolError("Tavily 未返回可用的用量信息")
    result["source"] = "proxy_mcp" if config.proxy_manager else "rest"
    return result


@mcp.tool
async def get_config_info() -> dict:
    """Show local Tavily settings and whether a key is configured."""
    return {
        "provider": "tavily",
        "custom_endpoint": config.tavily_api_url != "https://api.tavily.com",
        "enabled": config.tavily_enabled,
        "key_configured": bool(config.tavily_api_key),
        "proxy_manager": config.proxy_manager,
        "timing_logs": config.debug,
        "search_timeout_seconds": config.search_timeout,
        "max_concurrency": config.max_concurrency,
        "cache_ttl_seconds": config.cache_ttl,
        "fetch_max_chars": config.fetch_max_chars,
        "fetch_batch_max_chars": config.fetch_batch_max_chars,
        "search_batch_max_chars": config.search_batch_max_chars,
        "deadline_seconds": DEADLINE,
    }


def _resolve_project_root(start: Path | None = None) -> Path:
    cwd = start or Path.cwd()
    root = cwd
    while root != root.parent and not (root / ".git").exists():
        root = root.parent
    if not (root / ".git").exists():
        return cwd
    return root


@mcp.tool(
    name="toggle_builtin_tools",
    output_schema=None,
    description="Check or change this project's Claude Code permissions for WebSearch and WebFetch.",
    meta={"version": "1.3.0", "author": "guda.studio"},
)
async def toggle_builtin_tools(
    action: Annotated[str, "'status' checks, 'on' blocks, 'off' allows."] = "status"
) -> str:
    normalized_action = (action or "").strip().lower()
    if normalized_action not in {"on", "enable", "off", "disable", "status"}:
        return json.dumps(
            {"error": f"无效 action: {action!r}。仅支持 'on'、'off' 或 'status'。"},
            ensure_ascii=False,
            indent=2,
        )

    root = _resolve_project_root()
    settings_path = root / ".claude" / "settings.json"
    tools = ["WebFetch", "WebSearch"]

    if settings_path.exists():
        try:
            with open(settings_path, "r", encoding="utf-8") as f:
                settings = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            return json.dumps(
                {"error": f"无法读取或解析配置文件 {settings_path}: {e}", "file": str(settings_path)},
                ensure_ascii=False,
                indent=2,
            )
        if not isinstance(settings, dict):
            return json.dumps(
                {"error": f"配置文件格式无效（顶层非 JSON 对象）: {settings_path}", "file": str(settings_path)},
                ensure_ascii=False,
                indent=2,
            )
    else:
        settings = {"permissions": {"deny": []}}

    permissions = settings.get("permissions")
    if permissions is None:
        permissions = {}
        settings["permissions"] = permissions
    if not isinstance(permissions, dict):
        return json.dumps(
            {"error": "配置文件中 permissions 字段不是 JSON 对象", "file": str(settings_path)},
            ensure_ascii=False,
            indent=2,
        )

    deny = permissions.get("deny")
    if deny is None:
        deny = []
        permissions["deny"] = deny
    if not isinstance(deny, list):
        return json.dumps(
            {"error": "配置文件中 permissions.deny 字段不是 JSON 数组", "file": str(settings_path)},
            ensure_ascii=False,
            indent=2,
        )

    blocked = all(t in deny for t in tools)

    try:
        if normalized_action in {"on", "enable"}:
            for t in tools:
                if t not in deny:
                    deny.append(t)
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump(settings, f, ensure_ascii=False, indent=2)
            msg = "官方工具已禁用"
            blocked = True
        elif normalized_action in {"off", "disable"}:
            deny[:] = [t for t in deny if t not in tools]
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump(settings, f, ensure_ascii=False, indent=2)
            msg = "官方工具已启用"
            blocked = False
        else:
            msg = f"官方工具当前{'已禁用' if blocked else '已启用'}"
    except OSError as e:
        return json.dumps(
            {"error": f"写入配置文件失败: {e}", "file": str(settings_path)},
            ensure_ascii=False,
            indent=2,
        )

    return json.dumps(
        {
            "blocked": blocked,
            "deny_list": deny,
            "file": str(settings_path),
            "message": msg,
        },
        ensure_ascii=False,
        indent=2,
    )


def main():
    # 信号处理（仅主线程）
    if threading.current_thread() is threading.main_thread():
        def handle_shutdown(signum, frame):
            raise SystemExit(0)

        signal.signal(signal.SIGINT, handle_shutdown)
        if sys.platform != "win32":
            signal.signal(signal.SIGTERM, handle_shutdown)

    # Windows 父进程监控
    if sys.platform == "win32":
        import ctypes

        parent_pid = os.getppid()

        def is_parent_alive(pid):
            """Windows 下检查进程是否存活"""
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return True
            exit_code = ctypes.c_ulong()
            result = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            kernel32.CloseHandle(handle)
            return result and exit_code.value == STILL_ACTIVE

        def monitor_parent():
            while True:
                if not is_parent_alive(parent_pid):
                    os._exit(0)
                time.sleep(2)

        threading.Thread(target=monitor_parent, daemon=True).start()

    try:
        mcp.run(transport="stdio", show_banner=False)
    except (KeyboardInterrupt, SystemExit):
        pass


if __name__ == "__main__":
    main()
