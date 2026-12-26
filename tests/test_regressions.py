import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastmcp import Client
from fastmcp.exceptions import ToolError

from grok_search import server
from grok_search.providers import tavily
from grok_search.sources import SourcesCache

A = "https://a.example/news"
B = "https://b.example/post"


@pytest.fixture(autouse=True)
def upstream(monkeypatch):
    monkeypatch.setenv("TAVILY_API_URL", "https://api.example/base/")
    monkeypatch.setenv("TAVILY_API_KEY", "synthetic-credential")
    monkeypatch.setenv("TAVILY_ENABLED", "true")
    monkeypatch.setenv("TAVILY_PROXY_MANAGER", "false")
    monkeypatch.setenv("TAVILY_DEBUG", "false")
    monkeypatch.setenv("TAVILY_CACHE_TTL", "0")
    monkeypatch.delenv("TAVILY_SEARCH_TIMEOUT", raising=False)
    monkeypatch.delenv("TAVILY_MAX_CONCURRENCY", raising=False)
    monkeypatch.delenv("TAVILY_FETCH_MAX_CHARS", raising=False)
    monkeypatch.delenv("TAVILY_FETCH_BATCH_MAX_CHARS", raising=False)
    monkeypatch.delenv("TAVILY_SEARCH_BATCH_MAX_CHARS", raising=False)
    monkeypatch.setenv("GROK_API_URL", "https://unused.invalid")
    monkeypatch.setenv("GROK_API_KEY", "unused")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "unused")
    calls, responses = [], []

    async def send(self, request):
        assert request.url.host == "api.example"
        assert request.headers["authorization"] == "Bearer synthetic-credential"
        raw = await request.aread()
        calls.append((request.method, request.url.raw_path.decode(),
                      json.loads(raw) if raw else None))
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx.Response):
            return response
        return httpx.Response(200, json=response)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(server, "_SOURCES_CACHE", SourcesCache(256))
    tavily._RESPONSE_CACHE.clear()
    yield calls, responses
    assert not responses


@pytest_asyncio.fixture
async def client():
    async with Client(server.mcp) as c:
        yield c


async def call(client, name, **kwargs):
    result = await client.call_tool(name, kwargs)
    return result.structured_content or json.loads(result.content[0].text)


async def error(client, name, **kwargs):
    result = await client.call_tool(name, kwargs, raise_on_error=False)
    assert result.is_error
    return result.content[0].text


@pytest.mark.asyncio
async def test_mcp_surface_and_redacted_config(client, upstream):
    tools = {t.name: t.inputSchema for t in await client.list_tools()}
    assert set(tools) == {"web_search", "web_fetch", "web_map", "web_crawl", "get_usage",
                          "get_sources", "toggle_builtin_tools", "get_config_info"}
    search = tools["web_search"]
    assert not search.get("required")
    assert {"query", "queries"} <= search["properties"].keys()
    assert "model" not in tools["web_search"]["properties"]
    assert "urls" in tools["web_fetch"]["properties"]
    assert not ({"extract_depth", "format", "include_images", "include_favicon"}
                & tools["web_map"]["properties"].keys())
    info = await call(client, "get_config_info")
    assert info["provider"] == "tavily" and info["key_configured"]
    assert info["search_timeout_seconds"] == 15.0 and info["max_concurrency"] == 5
    assert info["cache_ttl_seconds"] == 0.0 and info["fetch_max_chars"] == 30000
    assert info["fetch_batch_max_chars"] == 80000
    assert "credential" not in str(info) and "api.example" not in str(info)
    assert upstream[0] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("args,expected", [({}, 5), ({"extra_sources": 0}, 5),
                                          ({"extra_sources": 3}, 3), ({"extra_sources": 4, "max_results": 2}, 2)])
async def test_search_once_and_retrieve_all_numbered_sources(client, upstream, args, expected):
    calls, replies = upstream
    replies.append({"results": [
        {"url": A, "title": "First", "content": "x" * 800, "score": 0.9},
        {"url": B, "title": "Second", "content": "summary"},
        {"url": A, "title": "Duplicate", "published_date": "2025-03-01"},
        {"url": "javascript:alert()", "title": "Invalid"}, {}, None,
    ], "answer": "not requested"})
    result = await call(client, "web_search", query="sample", **args)
    assert result["content_source"] == "tavily"
    assert result["sources_count"] == 2 and "answer" not in result
    assert result["content"].startswith("[1] First (2025-03-01)\n" + A)
    assert "x" * 700 + "…" in result["content"] and "[2] Second" in result["content"]
    saved = await call(client, "get_sources", session_id=result["session_id"])
    assert [r["url"] for r in saved["sources"]] == [A, B]
    assert len(saved["sources"][0]["description"]) == 800
    assert saved["sources"][0]["score"] == 0.9
    assert len(calls) == 1
    method, path, body = calls[0]
    assert (method, path) == ("POST", "/base/search")
    assert (body["max_results"], body["search_depth"]) == (expected, "basic")
    assert not body["include_answer"] and not body["include_raw_content"]
    assert None not in body.values()


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    {}, {"query": "one", "queries": ["two"]}, {"queries": []}, {"queries": ["one", " "]},
    {"queries": ["a"] * 6}, {"queries": ["a", "b"], "topic": "news", "country": "china"},
])
async def test_bad_batch_is_rejected_before_upstream(client, upstream, args):
    await error(client, "web_search", **args)
    assert not upstream[0]


@pytest.mark.asyncio
async def test_parallel_search_deduplicates_and_preserves_input_order(client, monkeypatch):
    started, finished = [], []
    all_started = asyncio.Event()

    async def send(self, request):
        body = json.loads(request.content)
        term = body["query"]
        started.append(term)
        assert body["topic"] == "news" and body["max_results"] == 1
        assert body["include_usage"] and request.url.path == "/base/search"
        if len(started) == 3:
            all_started.set()
        else:
            await asyncio.wait_for(all_started.wait(), timeout=2)
        finished.append(term)
        return httpx.Response(200, json={"results": [{"url": A, "title": term}, {"url": B, "title": "extra"}],
                                         "usage": {"credits": 1}})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    batch = await call(client, "web_search", queries=[" one ", "two", "one", "three"],
                       deduplicate=False, topic="news", platform="forum", max_results=1, include_usage=True)
    results = batch["results"]
    assert len(started) == 3 and finished[0] == started[-1]
    assert not batch["failed_results"] and [r["query"] for r in results] == ["one", "two", "three"]
    assert len({r["session_id"] for r in results}) == 3
    for item in results:
        assert item["sources_count"] == 1 and item["usage"] == {"credits": 1}
        assert item["content"] == f"[1] {item['query']} forum\n{A}"
        saved = await call(client, "get_sources", session_id=item["session_id"])
        assert saved["sources"][0]["title"] == item["query"] + " forum"


@pytest.mark.asyncio
async def test_single_term_in_queries_keeps_batch_shape(client, upstream):
    calls, replies = upstream
    replies.append({"results": []})
    batch = await call(client, "web_search", queries=["one"])
    assert batch["failed_results"] == [] and [r["query"] for r in batch["results"]] == ["one"]
    assert len(calls) == 1 and calls[0][2]["max_results"] == 5


@pytest.mark.asyncio
async def test_cancelling_batch_stops_all_inflight_searches(monkeypatch):
    started, stopped = set(), set()
    ready = asyncio.Event()

    async def hang(client, operation, body, *, timeout=tavily.DEADLINE):
        started.add(body["query"])
        if len(started) == 3:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.add(body["query"])

    monkeypatch.setattr(server, "request", hang)
    ctx = SimpleNamespace(lifespan_context={"http": None})
    task = asyncio.create_task(server.web_search(ctx=ctx, queries=["a", "b", "c"]))
    try:
        await asyncio.wait_for(ready.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stopped == {"a", "b", "c"}


@pytest.mark.asyncio
async def test_batch_keeps_filtered_results_empty_hits_and_safe_errors(client, upstream):
    calls, replies = upstream
    replies.extend([
        {"results": [{"url": A, "title": "no time", "raw_content": "excluded"},
                     {"url": B, "title": "hit", "raw_content": "match", "published_date": "2026-01-02T03:00Z"}]},
        httpx.Response(429, text="secret"),
        {"results": []},
        httpx.ReadTimeout("secret"),
        {"results": [{"url": "secret"}]},
    ])
    batch = await call(client, "web_search", queries=["hit", "busy", "none", "slow", "invalid"],
                       start_date="2026-01-02T01:00Z", include_raw_content=True)
    assert len(calls) == 5 and all(c[2]["max_results"] == 20 for c in calls)
    hit, empty = batch["results"]
    assert hit["query"] == "hit" and hit["time_filter"]["missing_timestamp"] == 1
    assert hit["raw_content"] == {B: "match"}
    assert empty["query"] == "none" and empty["sources_count"] == 0
    failed = batch["failed_results"]
    assert [r["query"] for r in failed] == ["busy", "slow", "invalid"]
    assert "429" in failed[0]["error"] and "超时" in failed[1]["error"] and "网页来源" in failed[2]["error"]
    assert "secret" not in str(batch) and "excluded" not in str(batch)


@pytest.mark.asyncio
async def test_all_failed_searches_raise_sanitized_tool_error(client, upstream):
    upstream[1].extend([httpx.Response(401, text="secret"), httpx.ReadTimeout("secret")])
    message = await error(client, "web_search", queries=["private1", "private2"])
    assert "401" in message and "超时" in message
    assert "secret" not in message and "private" not in message


@pytest.mark.asyncio
async def test_options_and_proxy_bypass(client, upstream, monkeypatch):
    monkeypatch.setenv("TAVILY_PROXY_MANAGER", "true")
    calls, replies = upstream
    replies.append({"results": [{"url": A, "title": "One", "raw_content": "raw", "favicon": B}],
                    "images": ["photo"], "answer": "answer", "usage": {"credits": 2}})
    result = await call(client, "web_search", query="sample", platform="forum",
                        start_date="2025-01-01", end_date="2025-01-02", topic="news",
                        include_domains=["a.example"], exclude_domains=["b.example"],
                        search_depth="advanced", chunks_per_source=2, include_raw_content="text",
                        include_answer="advanced", include_image_descriptions=True,
                        include_favicon=True, include_usage=True)
    _, path, body = calls[0]
    assert path == "/base/search?no_cache=true"
    assert body["query"] == "sample forum" and body["start_date"] == "2025-01-01"
    assert body["include_images"] and body["include_answer"] == "advanced"
    assert body["include_domains"] == ["a.example"] and body["chunks_per_source"] == 2
    assert result["raw_content"] == {A: "raw"}
    assert result["images"] == ["photo"] and result["answer"] == "answer"
    assert result["usage"]["credits"] == 2
    sources = await call(client, "get_sources", session_id=result["session_id"])
    assert sources["sources"][0]["favicon"] == B


@pytest.mark.asyncio
@pytest.mark.parametrize("start,end", [
    ("2026-12-12T10:55+08:00", "2026-12-12T18:57+08:00"),
    ("2026-12-11T21:55-05:00", "2026-12-12T05:57-05:00"),
    ("2026-12-12T02:55Z", "2026-12-12T10:57Z"),
])
async def test_publication_window_includes_boundary_minutes_and_filters_content(client, upstream, start, end):
    calls, replies = upstream
    valid_time = "Sat, 12 Dec 2026 02:55:43 GMT"
    replies.append({"results": [
        {"url": A, "title": "earlier", "published_date": "2026-12-12T02:54:59Z", "raw_content": "old"},
        {"url": A, "title": "news", "published_date": valid_time, "raw_content": "new"},
        {"url": B, "title": "last", "published_date": "2026-12-12T05:57:59.999-05:00"},
        {"url": "https://late.example", "title": "later", "published_date": "2026-12-12T10:58:00Z"},
        {"url": "https://unknown.example", "title": "no time", "raw_content": "unknown"},
    ], "answer": "unfiltered", "images": ["unfiltered"]})
    result = await call(client, "web_search", query="sample", start_date=start, end_date=end,
                        max_results=2, include_raw_content=True)
    assert len(calls) == 1
    body = calls[0][2]
    assert body["topic"] == "news" and body["max_results"] == 20
    assert (body["start_date"], body["end_date"]) == ("2026-12-11", "2026-12-13")
    assert result["sources_count"] == 2 and result["raw_content"] == {A: "new"}
    assert result["time_filter"] == {"candidates": 5, "missing_timestamp": 1, "outside_window": 2}
    assert "answer" not in result and "images" not in result
    saved = await call(client, "get_sources", session_id=result["session_id"])
    assert [s["url"] for s in saved["sources"]] == [A, B]
    assert saved["sources"][0]["published_date_raw"] == valid_time
    assert saved["sources"][0]["published_date"] == "2026-12-12T10:55:43+08:00"
    assert saved["sources"][1]["published_date"] == "2026-12-12T18:57:59.999000+08:00"
    assert all(s["published_date"] in result["content"] for s in saved["sources"])


@pytest.mark.asyncio
async def test_unverified_times_do_not_become_matches(client, upstream):
    upstream[1].append({"results": [
        {"url": A, "title": "test", "published_date": dt}
        for dt in [None, "2026-12-12", "2026-12-12T03:01:00", "bad date", "12 Dec 2026 03:01:00 -0000",
                   "12 Dec 2026 03:01:00 CST", "12 Dec 2026 18:01:00 +0867"]
    ]})
    result = await call(client, "web_search", query="sample", start_date="2026-12-12T02:00:00Z")
    assert result["sources_count"] == 0 and result["time_filter"]["missing_timestamp"] == 7
    assert "verified publication time" in result["content"]
    assert (await call(client, "get_sources", session_id=result["session_id"]))["sources"] == []


@pytest.mark.asyncio
async def test_exact_seconds_mixed_bounds_and_limit_after_filtering(client, upstream):
    calls, replies = upstream
    replies.append({"results": [
        {"url": A, "title": "excluded", "published_date": "2026-12-11T15:59:59Z"},
        {"url": A, "title": "late", "published_date": "2026-12-11T16:01:01Z"},
        {"url": B, "title": "included", "published_date": "2026-12-11T16:01:00Z"},
        {"url": A, "title": "over limit", "published_date": "2026-12-11T16:00:00Z", "raw_content": "extra"},
    ]})
    result = await call(client, "web_search", query="sample", start_date="2026-12-12", topic="general",
                        end_date="2026-12-12T00:01:00+08:00", max_results=1, include_raw_content=True)
    assert calls[0][2]["topic"] == "general"
    assert result["time_filter"]["outside_window"] == 2
    assert result["sources_count"] == 1 and B in result["content"] and A not in result["content"]
    assert not result["raw_content"]


@pytest.mark.asyncio
async def test_standard_search_preserves_dates_and_converts_known_offsets(client, upstream):
    calls, replies = upstream
    replies.append({"results": [
        {"url": A, "title": "one", "published_date": "Fri, 10 Jul 2026 21:00:00 -0400"},
        {"url": B, "title": "two", "published_date": "2026-07-10"},
    ]})
    result = await call(client, "web_search", query="sample", start_date="2026-07-10")
    assert calls[0][2]["topic"] == "general" and calls[0][2]["start_date"] == "2026-07-10"
    assert "time_filter" not in result
    assert "2026-07-11T09:00:00+08:00" in result["content"]
    assert "two (2026-07-10)" in result["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [
    {"start_date": "2026-12-12T10:55"}, {"start_date": "2026-02-29"},
    {"start_date": "2026-12-12T10:55+08:90"}, {"end_date": "2026-12-12T02:54Z"},
    {"time_range": "day"}, {"include_images": True}, {"include_answer": "advanced"},
    {"include_image_descriptions": True},
])
async def test_bad_publication_window_never_calls_tavily(client, upstream, options):
    await error(client, "web_search", **{"query": "test", "start_date": "2026-12-12T10:55+08:00", **options})
    assert not upstream[0]


@pytest.mark.asyncio
async def test_explicit_zero_is_rejected_before_upstream(client, upstream):
    await error(client, "web_search", query="sample", max_results=0, include_answer=True)
    assert not upstream[0]


@pytest.mark.asyncio
async def test_no_matches_and_missing_sessions(client, upstream):
    calls, replies = upstream
    replies.append({"results": []})
    result = await call(client, "web_search", query="empty", time_range="d", auto_parameters=True)
    assert "search_depth" not in calls[0][2]
    assert calls[0][2]["time_range"] == "d"
    assert result["sources_count"] == 0
    assert (await call(client, "get_sources", session_id=result["session_id"]))["sources"] == []
    assert (await call(client, "get_sources", session_id="unknown"))["error"] == "session_id_not_found_or_expired"


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [
    {"query": " "}, {"max_results": 21}, {"time_range": "day", "start_date": "2025-01-01"},
    {"start_date": "2025-02-01", "end_date": "2025-01-01"}, {"country": "china", "topic": "news"},
    {"chunks_per_source": 2}, {"chunks_per_source": 2, "search_depth": "fast"},
    {"chunks_per_source": 2, "auto_parameters": True},
])
async def test_invalid_search_is_local(client, upstream, options):
    await error(client, "web_search", **{"query": "x", **options})
    assert not upstream[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply,reason", [
    (httpx.Response(400, json={"detail": {"error": "Invalid URL format: secret"}}), "URL 校验失败"),
    (httpx.Response(401, text="secret"), "认证失败"),
    (httpx.Response(429, text="secret"), "限流"),
    (httpx.Response(200, text="<html>secret</html>"), "JSON"),
    ({"error": "secret"}, "未能获取"),
    ({"detail": "secret"}, "results"),
    ({"results": [{"url": "secret"}]}, "网页来源"),
    (httpx.ConnectError("secret"), "网络请求失败"),
    (httpx.ReadTimeout("secret"), "超时"),
])
async def test_bad_upstream_is_sanitized_tool_error(client, upstream, reply, reason):
    calls, replies = upstream
    replies.append(reply)
    message = await error(client, "web_search", query="test")
    assert reason in message and "secret" not in message and "credential" not in message
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_single_text_and_batch_partial_failure(client, upstream):
    calls, replies = upstream
    page = {"url": A, "raw_content": "# heading", "title": "doc"}
    replies.extend([
        {"results": [page]},
        {"results": [page], "failed_results": [{"url": B, "error": "Access denied secret"}],
         "usage": {"credits": 1}},
    ])
    single = await client.call_tool("web_fetch", {"url": A})
    assert single.content[0].text == "# heading"
    batch = await call(client, "web_fetch", urls=[A, B], extract_depth="advanced",
                       format="text", include_usage=True, include_image_descriptions=True)
    assert batch == {"results": [page], "failed_results": [{"url": B, "error": "访问被拒绝"}],
                     "usage": {"credits": 1}}
    assert [r[1] for r in calls] == ["/base/extract"] * 2
    assert calls[0][2]["urls"] == [A] and calls[1][2]["urls"] == [A, B]
    assert calls[1][2]["format"] == "text" and calls[1][2]["include_images"]


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{}, {"urls": []}, {"urls": [A] * 21}, {"url": A, "urls": [A]},
                                  {"url": "file:///etc/hosts"}, {"urls": [A, "https://a bad site"]}])
async def test_bad_fetch_input_rejected(client, upstream, args):
    await error(client, "web_fetch", **args)
    assert not upstream[0]


@pytest.mark.asyncio
async def test_failed_or_empty_extraction_is_tool_error(client, upstream):
    upstream[1].extend([
        {"results": [{"url": B, "raw_content": " "}]},
        {"results": [], "failed_results": [{"url": A, "error": "Invalid URL format: secret"}]},
    ])
    assert "未返回正文" in await error(client, "web_fetch", url=B)
    assert "URL 校验失败" in await error(client, "web_fetch", urls=[A])


@pytest.mark.asyncio
async def test_map_and_crawl_options_and_deadlines(client, upstream):
    calls, replies = upstream
    replies.extend([{"results": [B], "base_url": A},
                    {"results": [{"url": A, "raw_content": "body"}], "usage": {"credits": 1}}])
    mapped = await call(client, "web_map", url=A, timeout=150, select_paths=["/news"], limit=1)
    assert mapped["results"] == [B]
    crawled = await call(client, "web_crawl", url=A, timeout=12, include_usage=True,
                         instructions="docs", exclude_domains=["example.com"], extract_depth="advanced")
    assert crawled["results"][0]["raw_content"] == "body"
    assert crawled["usage"]["credits"] == 1
    assert calls[0][1] == "/base/map" and calls[0][2]["timeout"] == 30
    assert calls[0][2]["select_paths"] == ["/news"] and "instructions" not in calls[0][2]
    assert calls[1][1] == "/base/crawl" and calls[1][2]["timeout"] == 12
    assert calls[1][2]["limit"] == 5 and not calls[1][2]["allow_external"]


@pytest.mark.asyncio
async def test_direct_and_proxy_usage(client, upstream, monkeypatch):
    calls, replies = upstream
    replies.append({"key": {"usage": 8, "limit": 10, "id": "secret"},
                    "account": {"plan_limit": 40, "email": "secret"}})
    direct = await call(client, "get_usage")
    assert direct == {"source": "rest", "key": {"usage": 8, "limit": 10}, "account": {"plan_limit": 40}}
    assert calls == [("GET", "/base/usage", None)]

    async def proxy():
        return {"key": {"usage": 1, "limit": None}, "account": {"search_usage": 2}}

    monkeypatch.setenv("TAVILY_PROXY_MANAGER", "true")
    monkeypatch.setattr(server, "proxy_usage", proxy)
    assert await call(client, "get_usage") == {
        "source": "proxy_mcp", "key": {"usage": 1}, "account": {"search_usage": 2},
    }
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("key,value", [("TAVILY_ENABLED", "false"), ("TAVILY_API_KEY", ""),
                                       ("TAVILY_API_URL", "https://user:pass@api.example/")])
async def test_no_network_for_bad_config(client, upstream, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    for name, args in [("web_search", {"query": "test"}), ("web_fetch", {"url": A}),
                       ("web_map", {"url": A}), ("web_crawl", {"url": A}), ("get_usage", {})]:
        assert key in await error(client, name, **args)
    assert not upstream[0]


@pytest.mark.asyncio
async def test_whole_request_deadline_and_cancellation():
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def hang(request):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(hang)) as http:
        with pytest.raises(ToolError, match="超时"):
            await tavily.request(http, "search", {}, timeout=0.01)
        assert stopped.is_set()
        started.clear()
        stopped.clear()
        task = asyncio.create_task(tavily.request(http, "extract", {}))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set()


@pytest.mark.asyncio
async def test_timing_logs_are_opt_in_and_redacted(client, upstream, monkeypatch, capsys):
    upstream[1].extend([{"results": []}, {"results": [{"url": A, "title": "private text"}]}])
    await call(client, "web_search", query="private query")
    assert "tavily operation=" not in capsys.readouterr().err
    monkeypatch.setenv("TAVILY_DEBUG", "true")
    await call(client, "web_search", query="private query")
    captured = capsys.readouterr()
    assert "operation=search status=http_200 elapsed_ms=" in captured.err
    assert all(value not in captured.err for value in ("credential", "private", A, "api.example"))
    assert not captured.out


@pytest.mark.asyncio
async def test_source_cache_evicts_least_recently_read():
    cache = SourcesCache(2)
    await cache.set("a", [])
    await cache.set("b", [{"url": B}])
    assert await cache.get("a") == []
    await cache.set("c", [])
    assert await cache.get("b") is None


@pytest.mark.asyncio
async def test_toggle_builtin_tools_no_git_stays_in_cwd_and_validates_inputs(tmp_path, monkeypatch):
    workdir = tmp_path / "no_git_project"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    invalid_resp = json.loads(await server.toggle_builtin_tools("invalid_action"))
    assert "error" in invalid_resp

    on_resp = json.loads(await server.toggle_builtin_tools("on"))
    assert on_resp["blocked"] is True
    assert on_resp["file"] == str(workdir / ".claude" / "settings.json")
    assert (workdir / ".claude" / "settings.json").exists()

    (workdir / ".claude" / "settings.json").write_text("{corrupt", encoding="utf-8")
    err_resp = json.loads(await server.toggle_builtin_tools("status"))
    assert "error" in err_resp


@pytest.mark.asyncio
async def test_remote_protocol_error_retries_once_and_redirects_are_followed(client, upstream):
    calls, replies = upstream
    replies.extend([
        httpx.RemoteProtocolError("stale connection"),
        httpx.Response(307, headers={"location": "https://api.example/base/search"}),
        {"results": [{"url": A, "title": "Recovered"}]},
    ])
    result = await call(client, "web_search", query="retry")
    assert result["sources_count"] == 1
    assert len(calls) == 3

    replies.extend([
        httpx.RemoteProtocolError("closed again"),
        httpx.RemoteProtocolError("still closed"),
    ])
    msg = await error(client, "web_search", query="fail")
    assert "网络请求失败" in msg
    assert len(calls) == 5


@pytest.mark.asyncio
async def test_proxy_usage_extracts_structured_and_text_json():
    structured = SimpleNamespace(isError=False, structuredContent={"key": {"usage": 3}}, content=[])
    assert tavily._extract_mcp_usage(structured) == {"key": {"usage": 3}}

    text_only = SimpleNamespace(
        isError=False,
        structuredContent=None,
        content=[SimpleNamespace(text='{"account": {"plan_usage": 9}}')],
    )
    assert tavily._extract_mcp_usage(text_only) == {"account": {"plan_usage": 9}}

    bad_text = SimpleNamespace(isError=False, structuredContent=None, content=[SimpleNamespace(text="not json")])
    assert tavily._extract_mcp_usage(bad_text) is None

    errored = SimpleNamespace(isError=True, structuredContent={"key": {"usage": 1}}, content=[])
    assert tavily._extract_mcp_usage(errored) is None


@pytest.mark.asyncio
async def test_max_concurrency_and_search_timeout_config(client, monkeypatch):
    monkeypatch.setenv("TAVILY_MAX_CONCURRENCY", "2")
    monkeypatch.setenv("TAVILY_SEARCH_TIMEOUT", "12.5")
    info = await call(client, "get_config_info")
    assert info["max_concurrency"] == 2 and info["search_timeout_seconds"] == 12.5

    active = 0
    peak = 0
    seen_timeouts = []

    async def fake_request(http_client, operation, body=None, *, timeout=tavily.DEADLINE):
        nonlocal active, peak
        seen_timeouts.append(timeout)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        return {"results": [{"url": A, "title": body["query"]}]}

    monkeypatch.setattr(server, "request", fake_request)
    batch = await call(client, "web_search", queries=["q1", "q2", "q3", "q4", "q5"])
    assert len(batch["results"]) == 5
    assert peak == 2
    assert seen_timeouts == [12.5] * 5


@pytest.mark.asyncio
@pytest.mark.parametrize("key,value", [
    ("TAVILY_SEARCH_TIMEOUT", "0"),
    ("TAVILY_SEARCH_TIMEOUT", "31"),
    ("TAVILY_SEARCH_TIMEOUT", "abc"),
    ("TAVILY_MAX_CONCURRENCY", "0"),
    ("TAVILY_MAX_CONCURRENCY", "6"),
    ("TAVILY_MAX_CONCURRENCY", "abc"),
    ("TAVILY_CACHE_TTL", "-1"),
    ("TAVILY_CACHE_TTL", "3601"),
    ("TAVILY_CACHE_TTL", "abc"),
])
async def test_invalid_tuning_env_rejected_locally(client, upstream, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    assert key in await error(client, "web_search", query="test")
    assert not upstream[0]


@pytest.mark.asyncio
async def test_web_fetch_deduplicates_urls_and_pages(client, upstream):
    calls, replies = upstream
    replies.append({
        "results": [
            {"url": A, "raw_content": " "},
            {"url": f" {A} ", "raw_content": "# First", "title": "A"},
            {"url": A, "raw_content": "# Duplicate"},
            {"url": B, "raw_content": "# Second"},
        ]
    })
    batch = await call(client, "web_fetch", urls=[A, f" {A} ", B])
    assert calls[0][2]["urls"] == [A, B]
    assert [p["url"] for p in batch["results"]] == [A, B]
    assert batch["results"][0]["raw_content"] == "# First"
    assert batch["failed_results"] == []


@pytest.mark.asyncio
async def test_publication_timestamps_support_nanoseconds_lowercase_z_and_compact_offset(client, upstream):
    upstream[1].append({"results": [
        {"url": A, "title": "nano", "published_date": "2026-12-12T03:00:00.123456789z"},
        {"url": B, "title": "compact", "published_date": "2026-12-12T11:30:00+0800"},
        {"url": "https://bad.example", "title": "bad", "published_date": "2026-12-12T03:00.123Z"},
    ]})
    result = await call(client, "web_search", query="sample",
                        start_date="2026-12-12T10:55+0800", end_date="2026-12-12T12:00:00.500000999+08:00")
    assert result["sources_count"] == 2
    assert result["time_filter"] == {"candidates": 3, "missing_timestamp": 1, "outside_window": 0}
    saved = await call(client, "get_sources", session_id=result["session_id"])
    assert saved["sources"][0]["published_date"] == "2026-12-12T11:00:00.123456+08:00"
    assert saved["sources"][1]["published_date"] == "2026-12-12T11:30:00+08:00"


@pytest.mark.asyncio
async def test_batch_search_deduplicates_urls_across_queries(client, upstream):
    _, replies = upstream
    c_url = "https://c.example/article"
    replies.extend([
        {"results": [{"url": A, "title": "First A", "raw_content": "body A"}]},
        {"results": [{"url": A, "title": "Dup A", "raw_content": "body A"},
                     {"url": B, "title": "Unique B", "raw_content": "body B"},
                     {"url": c_url, "title": "Extra C", "raw_content": "body C"}]},
        {"results": [{"url": A, "title": "Only Dup A"}, {"url": B, "title": "Only Dup B"}]},
    ])
    batch = await call(client, "web_search", queries=["q1", "q2", "q3"],
                       max_results=1, include_raw_content=True)
    r1, r2, r3 = batch["results"]
    assert r1["sources_count"] == 1 and "duplicate_urls_skipped" not in r1
    assert r1["raw_content"] == {A: "body A"}
    assert r2["sources_count"] == 1 and r2["duplicate_urls_skipped"] == 1
    assert B in r2["content"] and A not in r2["content"]
    assert r2["raw_content"] == {B: "body B"}
    assert r3["sources_count"] == 0 and r3["duplicate_urls_skipped"] == 2
    assert "earlier queries" in r3["content"]
    assert r3["raw_content"] == {}


@pytest.mark.asyncio
async def test_web_fetch_and_crawl_max_chars_truncation(client, upstream, monkeypatch):
    long_body = "x" * 1200
    upstream[1].extend([
        {"results": [{"url": A, "raw_content": long_body, "title": "Long"}]},
        {"results": [{"url": A, "raw_content": long_body, "title": "Long"}]},
        {"results": [{"url": A, "raw_content": long_body, "title": "Long"}]},
        {"results": [{"url": A, "raw_content": long_body, "title": "Long"}]},
    ])
    single = await client.call_tool("web_fetch", {"url": A, "max_chars": 500})
    single_text = single.content[0].text
    assert single_text.startswith("x" * 500)
    assert "显示前 500 / 共 1200 字符" in single_text

    batch = await call(client, "web_fetch", urls=[A], max_chars=500)
    page = batch["results"][0]
    assert page["truncated"] is True and page["original_length"] == 1200
    assert page["raw_content"] == "x" * 500 + "…"

    crawled = await call(client, "web_crawl", url=A, max_chars=500)
    assert crawled["results"][0]["truncated"] is True and crawled["results"][0]["original_length"] == 1200

    monkeypatch.setenv("TAVILY_FETCH_MAX_CHARS", "0")
    unlimited = await client.call_tool("web_fetch", {"url": A})
    assert unlimited.content[0].text == long_body

    monkeypatch.setenv("TAVILY_FETCH_MAX_CHARS", "100")
    assert "TAVILY_FETCH_MAX_CHARS" in await error(client, "web_fetch", url=A)


@pytest.mark.asyncio
async def test_local_response_cache_key_isolation_ttl_and_debug_log(client, upstream, monkeypatch, capsys):
    monkeypatch.setenv("TAVILY_CACHE_TTL", "60")
    monkeypatch.setenv("TAVILY_DEBUG", "true")
    calls, replies = upstream
    replies.extend([
        {"results": [{"url": A, "title": "Day 1"}]},
        {"results": [{"url": B, "title": "Day 2"}]},
        {"results": [{"url": A, "raw_content": "# Cached body"}]},
        httpx.Response(500, text="server error"),
        {"results": [{"url": A, "title": "Recovered"}]},
    ])
    r1 = await call(client, "web_search", query="topic", start_date="2026-01-01")
    r2 = await call(client, "web_search", query="topic", start_date="2026-01-01")
    assert len(calls) == 1
    assert r1["content"] == r2["content"] and r1["session_id"] != r2["session_id"]
    err_log = capsys.readouterr().err
    assert "operation=search status=cache_hit elapsed_ms=" in err_log
    assert "topic" not in err_log and "credential" not in err_log

    # Different start_date must NOT collide with cached key
    r3 = await call(client, "web_search", query="topic", start_date="2026-01-02")
    assert len(calls) == 2 and B in r3["content"]

    # web_fetch caching
    f1 = await client.call_tool("web_fetch", {"url": A})
    f2 = await client.call_tool("web_fetch", {"url": A})
    assert f1.content[0].text == f2.content[0].text == "# Cached body"
    assert len(calls) == 3

    # Upstream errors must never be cached
    await error(client, "web_search", query="flaky")
    recovered = await call(client, "web_search", query="flaky")
    assert recovered["sources_count"] == 1 and len(calls) == 5


def test_response_cache_ttl_and_lru_eviction(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(tavily.time, "monotonic", lambda: now[0])
    cache = tavily.ResponseCache(max_size=2)
    cache.set("k1", {"results": [{"v": 1}]}, ttl=10.0)
    cache.set("k2", {"results": [{"v": 2}]}, ttl=10.0)
    hit = cache.get("k1")
    assert hit == {"results": [{"v": 1}]}
    hit["results"][0]["v"] = 999  # mutation must not corrupt cached copy
    assert cache.get("k1") == {"results": [{"v": 1}]}
    cache.set("k3", {"results": [{"v": 3}]}, ttl=10.0)
    assert cache.get("k2") is None  # LRU evicted
    now[0] = 111.0
    assert cache.get("k1") is None  # TTL expired


@pytest.mark.asyncio
async def test_web_fetch_batch_budget_water_filling_preserves_short_pages_and_failures(client, upstream):
    long_urls = [f"https://long{i}.example/article" for i in range(1, 6)]
    short_url = "https://short.example/note"
    failed_url = "https://broken.example/403"
    # Include newlines, quotes and CJK to exercise JSON escaping length accounting.
    long_body = ('正文"段落"\n' * 5000)[:31000]
    assert len(long_body) == 31000
    short_body = "短文内容" * 200  # 800 chars

    upstream[1].append({
        "results": [
            *({"url": u, "title": f"Long {i}", "raw_content": long_body} for i, u in enumerate(long_urls, 1)),
            {"url": short_url, "title": "Short Note", "raw_content": short_body},
        ],
        "failed_results": [{"url": failed_url, "error": "Access denied"}],
    })

    raw_result = await client.call_tool("web_fetch", {"urls": [*long_urls, short_url, failed_url]})
    serialized = raw_result.content[0].text
    assert len(serialized) <= 80000
    payload = json.loads(serialized)

    assert payload["batch_truncated"] is True
    assert payload["batch_budget_chars"] == 80000
    assert "web_fetch(url=..., max_chars=...)" in payload["truncation_note"]
    assert [p["url"] for p in payload["results"]] == [*long_urls, short_url]
    assert payload["failed_results"] == [{"url": failed_url, "error": "访问被拒绝"}]

    # Short page stays completely intact and unmarked.
    short_page = payload["results"][-1]
    assert short_page["raw_content"] == short_body
    assert "truncated" not in short_page and "original_length" not in short_page

    # Long pages share the remaining budget fairly and expose full metadata.
    long_pages = payload["results"][:-1]
    returned_lengths = [p["returned_length"] for p in long_pages]
    assert all(p["truncated"] is True and p["original_length"] == 31000 for p in long_pages)
    assert all(p["returned_length"] == len(p["raw_content"]) for p in long_pages)
    assert max(returned_lengths) - min(returned_lengths) <= 2
    assert min(returned_lengths) > 10000


@pytest.mark.asyncio
async def test_web_fetch_batch_budget_with_metadata_and_crawl(client, upstream):
    urls = [f"https://meta{i}.example/p" for i in range(1, 5)]
    body = "m" * 31000
    upstream[1].extend([
        {
            "results": [
                {"url": u, "title": f"Meta {i}", "raw_content": body,
                 "images": [f"{u}/img.png"], "favicon": f"{u}/fav.ico"}
                for i, u in enumerate(urls, 1)
            ],
            "failed_results": [{"url": "https://fail.example", "error": "Not found"}],
            "usage": {"credits": 2},
        },
        {
            "results": [{"url": u, "title": f"Crawl {i}", "raw_content": body} for i, u in enumerate(urls, 1)],
            "usage": {"credits": 3},
        },
    ])

    raw_fetch = await client.call_tool(
        "web_fetch",
        {"urls": urls, "include_images": True, "include_favicon": True, "include_usage": True},
    )
    fetch_text = raw_fetch.content[0].text
    assert len(fetch_text) <= 80000
    fetched = json.loads(fetch_text)
    assert fetched["usage"] == {"credits": 2}
    assert fetched["failed_results"] == [{"url": "https://fail.example", "error": "页面不存在或无法访问"}]
    assert all(p["images"] and p["favicon"] and p["truncated"] for p in fetched["results"])

    raw_crawl = await client.call_tool("web_crawl", {"url": urls[0], "include_usage": True})
    crawl_text = raw_crawl.content[0].text
    assert len(crawl_text) <= 80000
    crawled = json.loads(crawl_text)
    assert crawled["batch_truncated"] is True and crawled["usage"] == {"credits": 3}
    assert len(crawled["results"]) == 4


@pytest.mark.asyncio
async def test_web_fetch_batch_budget_disabled_tight_single_url_and_invalid_env(client, upstream, monkeypatch):
    urls = [f"https://cap{i}.example/doc" for i in range(1, 5)]
    body = "a" * 30000

    # 1. Disabled batch budget (0) preserves full per-page bodies (> 80000 total).
    monkeypatch.setenv("TAVILY_FETCH_BATCH_MAX_CHARS", "0")
    upstream[1].append({"results": [{"url": u, "raw_content": body} for u in urls]})
    raw_unlimited = await client.call_tool("web_fetch", {"urls": urls})
    assert len(raw_unlimited.content[0].text) > 120000
    unlimited = json.loads(raw_unlimited.content[0].text)
    assert "batch_truncated" not in unlimited

    # 2. Tight batch budget (2000) still yields valid JSON with all URLs and failed_results intact.
    monkeypatch.setenv("TAVILY_FETCH_BATCH_MAX_CHARS", "2000")
    upstream[1].append({
        "results": [{"url": u, "title": f"Doc {i}", "raw_content": body} for i, u in enumerate(urls, 1)],
        "failed_results": [{"url": "https://err.example", "error": "Timeout"}],
    })
    raw_tight = await client.call_tool("web_fetch", {"urls": urls})
    tight_text = raw_tight.content[0].text
    assert len(tight_text) <= 2000
    tight = json.loads(tight_text)
    assert [p["url"] for p in tight["results"]] == urls
    assert tight["failed_results"] == [{"url": "https://err.example", "error": "提取超时"}]

    # 3. Single URL call with explicit max_chars is NOT clamped by batch budget.
    big_single = "s" * 100000
    upstream[1].append({"results": [{"url": A, "raw_content": big_single}], "usage": {"credits": 1}})
    single_meta = await call(client, "web_fetch", url=A, max_chars=90000, include_usage=True)
    assert single_meta["results"][0]["returned_length"] == 90001
    assert "batch_truncated" not in single_meta

    # 4. All-failed batch still raises ToolError even when batch budget is enabled.
    upstream[1].append({"results": [], "failed_results": [{"url": A, "error": "Access denied"}]})
    assert "访问被拒绝" in await error(client, "web_fetch", urls=[A, B])

    # 5. Invalid TAVILY_FETCH_BATCH_MAX_CHARS is rejected locally without network.
    for bad in ("1999", "500001", "abc"):
        monkeypatch.setenv("TAVILY_FETCH_BATCH_MAX_CHARS", bad)
        assert "TAVILY_FETCH_BATCH_MAX_CHARS" in await error(client, "web_fetch", urls=[A])
    assert not upstream[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["web_fetch", "web_crawl"])
async def test_metadata_overflow_preserves_each_body_and_failures(client, upstream, tool):
    urls = [f"https://news.example/{i}" for i in range(5)]
    images = [A + str(i) + "x" * 180 for i in range(120)]
    upstream[1].append({
        "results": [{"url": url, "raw_content": '中\n"\\💡' * 6200, "images": images} for url in urls],
        "failed_results": [{"url": B, "error": "Timeout"}],
    })
    args = {"urls": urls + [B]} if tool == "web_fetch" else {"url": A}
    result = await client.call_tool(tool, {**args, "include_images": True})
    text = result.content[0].text
    assert len(text) <= 80000
    payload = json.loads(text)
    assert payload["failed_results"] == [{"url": B, "error": "提取超时"}]
    assert [page["url"] for page in payload["results"]] == urls
    for page in payload["results"]:
        assert page["omitted_fields"]["images"] == len(images) and "images" not in page
        assert page["truncated"] and len(page["raw_content"]) == page["returned_length"] > 5000


@pytest.mark.asyncio
async def test_batch_oversized_locators_and_empty_crawl_have_bounded_recovery(client, upstream, monkeypatch):
    monkeypatch.setenv("TAVILY_FETCH_BATCH_MAX_CHARS", "2000")
    huge = A + "l" * 5000
    for failed in (B, huge + "failed"):
        upstream[1].append({"results": [{"url": huge, "raw_content": "sample"}],
                            "failed_results": [{"url": failed, "error": "Timeout"}]})
        reply = await client.call_tool("web_fetch", {"urls": [huge, failed]})
        assert len(reply.content[0].text) <= 2000
        data = json.loads(reply.content[0].text)
        assert data["omitted_results"] == 1 and "分批" in data["error"]
        if failed == B:
            assert data["failed_results"][0]["url"] == B
        else:
            assert data["omitted_failures"] == 1 and not data["failed_results"]
    upstream[1].append({"results": [], "images": [huge]})
    data = await call(client, "web_crawl", url=A, include_images=True)
    assert data["results"] == [] and data["omitted_fields"] == {"images": 1}


@pytest.mark.asyncio
async def test_search_batch_bounds_actual_mcp_text_and_preserves_sessions(client, upstream, monkeypatch):
    assert (await call(client, "get_config_info"))["search_batch_max_chars"] == 80000
    monkeypatch.setenv("TAVILY_FETCH_BATCH_MAX_CHARS", "0")
    body = '标记"\\\n' * 16000
    upstream[1].extend([{"results": [{"url": u, "content": "excerpt", "raw_content": body}]}
                        for u in (A, B)] + [httpx.ReadTimeout("secret")])
    reply = await client.call_tool("web_search", {"queries": ["first", "second", "slow"],
                                                   "include_raw_content": True})
    text = reply.content[0].text
    assert len(text) <= 80000
    data = json.loads(text)
    assert data["batch_truncated"] and data["batch_budget_chars"] == 80000
    assert data["failed_results"][0]["query"] == "slow" and "secret" not in text
    assert [r["query"] for r in data["results"]] == ["first", "second"]
    for row, url in zip(data["results"], [A, B]):
        clipped = row["raw_content"][url]
        assert len(clipped) > 10000 and clipped.endswith("…") and body.startswith(clipped[:-1])
        sources = await call(client, "get_sources", session_id=row["session_id"])
        assert sources["sources"][0]["url"] == url


@pytest.mark.asyncio
async def test_search_optional_metadata_tiny_budget_split_and_single_query(client, upstream, monkeypatch):
    large = "文" * 6000
    monkeypatch.setenv("TAVILY_SEARCH_BATCH_MAX_CHARS", "2000")
    upstream[1].extend([{"results": [{"url": A, "title": large}], "images": [large]}, {"results": []}])
    reply = await client.call_tool("web_search", {"queries": ["first", "second"], "include_images": True})
    assert len(reply.content[0].text) <= 2000
    first = json.loads(reply.content[0].text)["results"][0]
    assert "images" in first["omitted_fields"] and first["content"].endswith("…")
    assert (await call(client, "get_sources", session_id=first["session_id"]))["sources"][0]["title"] == large
    upstream[1].append({"results": []})
    tiny = await call(client, "web_search", queries=[large])
    assert tiny["omitted_results"] == 1 and "分批" in tiny["error"]
    for setting, args in [("0", {"queries": ["ok"]}), ("2000", {"query": "ok"})]:
        monkeypatch.setenv("TAVILY_SEARCH_BATCH_MAX_CHARS", setting)
        upstream[1].append({"results": [{"url": A, "raw_content": large}]})
        result = await call(client, "web_search", **args, include_raw_content=True)
        assert "batch_truncated" not in result and large in str(result)
    for invalid in ("1999", "500001", "invalid"):
        monkeypatch.setenv("TAVILY_SEARCH_BATCH_MAX_CHARS", invalid)
        assert "TAVILY_SEARCH_BATCH_MAX_CHARS" in await error(client, "web_search", queries=["first"])
