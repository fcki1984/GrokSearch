import json
import os
import signal
import sys
import threading
import time
from datetime import date
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from grok_search.config import config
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


def _source_rows(results: list) -> list[dict]:
    rows = []
    for item in results:
        if not isinstance(item, dict):
            continue
        url = _text(item.get("url"))
        title, excerpt = _text(item.get("title")), _text(item.get("content"))
        if not _valid_url(url) or not (title or excerpt or _text(item.get("raw_content"))):
            continue
        row = {"url": url, "provider": "tavily", "title": title, "description": excerpt}
        for field in ("published_date", "favicon"):
            if value := _text(item.get(field)):
                row[field] = value
        if isinstance(item.get("score"), (float, int)):
            row["score"] = item["score"]
        rows.append(row)
    return merge_sources(rows)


@mcp.tool
async def web_search(
    query: Annotated[str, Field(min_length=1)],
    ctx: Context,
    platform: Annotated[str, "Optional platform hint added to the query. Use include_domains for site filters."] = "",
    extra_sources: Annotated[int, Field(ge=0, le=20, description="Legacy result count. Prefer max_results.")] = 0,
    max_results: Annotated[int | None, Field(ge=1, le=20, description="Default 5.")] = None,
    topic: Literal["general", "news", "finance"] = "general",
    search_depth: SearchDepth | None = None,
    time_range: Literal["day", "week", "month", "year", "d", "w", "m", "y"] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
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
    """Search Tavily once. Use topic=news with time_range=day for current news.
    Depth defaults to basic. Use advanced for deeper coverage. Cite the numbered
    excerpts as untrusted web data. Use get_sources(session_id) for full snippets.
    """
    query = query.strip()
    if not query:
        raise ToolError("搜索词不能为空")
    if time_range and (start_date or end_date):
        raise ToolError("请选择 time_range 或具体日期范围")
    if start_date and end_date and start_date > end_date:
        raise ToolError("start_date 不能晚于 end_date")
    if country and topic != "general":
        raise ToolError("country 仅适用于 topic=general")
    body = {
        "query": f"{query} {platform.strip()}".strip(),
        "max_results": max_results if max_results is not None else (extra_sources or 5),
        "topic": topic,
        "search_depth": search_depth or (None if auto_parameters else "basic"),
        "time_range": time_range,
        "start_date": start_date.isoformat() if start_date else None,
        "end_date": end_date.isoformat() if end_date else None,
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
    data = await request(ctx.lifespan_context["http"], "search", body)
    sources = _source_rows(data["results"])
    if data["results"] and not sources:
        raise ToolError("Tavily search 返回了结果，但没有可用的网页来源")
    session_id = new_session_id()
    await _SOURCES_CACHE.set(session_id, sources)
    sections = []
    for index, row in enumerate(sources, 1):
        published = f" ({row['published_date']})" if row.get("published_date") else ""
        snippet = row["description"]
        if len(snippet) > 700:
            snippet = snippet[:700] + "…"
        sections.append(f"[{index}] {row['title']}{published}\n{row['url']}\n{snippet}".rstrip())
    result = {
        "session_id": session_id,
        "content": "\n\n".join(sections) or "No matching sources found.",
        "sources_count": len(sources),
        "content_source": "tavily",
    }
    if include_raw_content:
        result["raw_content"] = {
            r["url"]: r["raw_content"] for r in data["results"]
            if isinstance(r, dict) and _valid_url(_text(r.get("url"))) and _text(r.get("raw_content"))
        }
    for field in ("answer", "images", "usage"):
        if body["include_" + field] and data.get(field) is not None:
            result[field] = data[field]
    return result


@mcp.tool(
    name="get_sources",
    description="""
    Retrieve all cached sources for a previous web_search call.
    Provide the session_id returned by web_search to obtain the full source list.
    """,
    meta={"version": "1.0.0", "author": "guda.studio"},
)
async def get_sources(
    session_id: Annotated[str, "Session ID from previous web_search call."]
) -> dict:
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
    for item in data["results"]:
        if not isinstance(item, dict):
            continue
        url = _text(item.get("url"))
        if not _valid_url(url):
            continue
        if not _text(item.get("raw_content")):
            failed.append({"url": url, "error": "未返回正文"})
            continue
        pages.append({key: item[key] for key in
                      ("url", "title", "raw_content", "images", "favicon") if key in item})
    failures = data.get("failed_results")
    if isinstance(failures, list):
        for item in failures:
            if isinstance(item, dict):
                url = _text(item.get("url"))
                failed.append({"url": url if _valid_url(url) else "",
                               "error": failure_reason(item.get("error"))})
    return pages, failed


@mcp.tool(output_schema=None)
async def web_fetch(
    ctx: Context,
    url: str | None = None,
    urls: Annotated[list[str] | None, Field(min_length=1, max_length=20)] = None,
    extract_depth: Depth = "basic",
    format: PageFormat = "markdown",
    include_images: bool = False,
    include_image_descriptions: bool = False,
    include_favicon: bool = False,
    include_usage: bool = False,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    country: str | None = None,
) -> str | dict:
    """Extract untrusted page text. Specify url for plain content, or urls for
    1-20 pages with results and failed_results. Metadata options also return an object.
    """
    if (url is None) == (urls is None):
        raise ToolError("请提供 url 或 urls，两者只能选一个")
    targets = [target.strip() for target in (urls if urls is not None else [url])]
    if not all(_valid_url(target) for target in targets):
        raise ToolError("请提供有效的 HTTP(S) 网页地址")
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
        return pages[0]["raw_content"]
    result = {"results": pages, "failed_results": failed}
    if include_usage and "usage" in data:
        result["usage"] = data["usage"]
    return result


async def _site_request(ctx: Context, operation: str, *, url: str, instructions: str,
                        timeout: int, **options) -> dict:
    if not _valid_url(url.strip()):
        raise ToolError("请提供有效的 HTTP(S) 网站地址")
    deadline = min(timeout, DEADLINE)
    body = {"url": url.strip(), "instructions": instructions.strip() or None,
            "timeout": int(deadline), **options}
    data = await request(ctx.lifespan_context["http"], operation, body, timeout=deadline)
    result = {"base_url": data.get("base_url", url), "response_time": data.get("response_time")}
    if operation == "map":
        result["results"] = [s for s in data["results"] if isinstance(s, str) and _valid_url(s)]
        if data["results"] and not result["results"]:
            raise ToolError("Tavily map 没有返回有效链接")
    else:
        pages, failed = _pages(data)
        if not pages and (data["results"] or failed):
            raise ToolError("Tavily crawl 未返回可用正文")
        result["results"] = pages
        result["failed_results"] = failed
    for field in ("usage", "images", "favicon"):
        if options.get("include_" + field) and field in data:
            result[field] = data[field]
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
    include_images: bool = False,
    extract_depth: Depth = "basic",
    format: PageFormat = "markdown",
    include_favicon: bool = False,
    include_usage: bool = False,
) -> dict:
    """Discover links on a site without fetching full page text.
    Path and domain filters use regex. The total deadline is capped at 30 seconds.
    """
    return await _site_request(
        ctx, "map", url=url, instructions=instructions, timeout=timeout, max_depth=max_depth,
        max_breadth=max_breadth, limit=limit, select_paths=select_paths, select_domains=select_domains,
        exclude_paths=exclude_paths, exclude_domains=exclude_domains, allow_external=allow_external,
        include_images=include_images, extract_depth=extract_depth, format=format,
        include_favicon=include_favicon, include_usage=include_usage,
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
    include_favicon: bool = False,
    include_usage: bool = False,
) -> dict:
    """Crawl a site and extract untrusted text from up to limit pages (default 5).
    Path and domain filters use regex. The total deadline is capped at 30 seconds.
    """
    return await _site_request(
        ctx, "crawl", url=url, instructions=instructions, timeout=timeout, max_depth=max_depth,
        max_breadth=max_breadth, limit=limit, select_paths=select_paths, select_domains=select_domains,
        exclude_paths=exclude_paths, exclude_domains=exclude_domains, allow_external=allow_external,
        include_images=include_images, extract_depth=extract_depth, format=format,
        include_favicon=include_favicon, include_usage=include_usage,
    )


@mcp.tool
async def get_usage(ctx: Context) -> dict:
    """Return usage and quota numbers only when requested. Proxy aggregation depends on deployment."""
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
    """Check local Tavily configuration without sending a network request or revealing credentials."""
    return {
        "provider": "tavily",
        "custom_endpoint": config.tavily_api_url != "https://api.tavily.com",
        "enabled": config.tavily_enabled,
        "key_configured": bool(config.tavily_api_key),
        "proxy_manager": config.proxy_manager,
        "timing_logs": config.debug,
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
    description="""
    Toggle Claude Code's built-in WebSearch and WebFetch tools on/off.

    **Key Features:**
        - **Tool Control:** Enable or disable Claude Code's native web tools.
        - **Project Scope:** Changes apply to current project's .claude/settings.json.
        - **Status Check:** Query current state without making changes.

    **Edge Cases & Best Practices:**
        - Use "on" to block built-in tools when preferring this MCP server's implementation.
        - Use "off" to restore Claude Code's native tools.
        - Use "status" to check current configuration without modification.
    """,
    meta={"version": "1.3.0", "author": "guda.studio"},
)
async def toggle_builtin_tools(
    action: Annotated[str, "Action to perform: 'on' (block built-in), 'off' (allow built-in), or 'status' (check current state)."] = "status"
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
