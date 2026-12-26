# GrokSearch · Tavily-only MCP

[中文](../README.md) · [Changelog](../CHANGELOG.md) · [Archived Grok + Tavily 0.2.3](https://github.com/fcki1984/GrokSearch/tree/codex/archive-grok-tavily-0.2.3)

Search, extraction, mapping and crawling use Tavily. `web_search` accepts a single query or a parallel batch and returns numbered excerpts with links for the calling model to cite. It makes no automatic extraction or quota requests.

## MCPHub setup

Install Git and [uv](https://docs.astral.sh/uv/) with Python 3.10+. This example uses [TavilyProxyManager](https://github.com/xuncv/TavilyProxyManager). Keep your existing server name, Tavily base URL and key. Store credentials in your deployment configuration.

```json
{
  "mcpServers": {
    "grok-tavily-search": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/fcki1984/GrokSearch@main",
        "grok-search"
      ],
      "env": {
        "TAVILY_API_URL": "https://proxy.example.com",
        "TAVILY_API_KEY": "<your-proxy-key>",
        "TAVILY_PROXY_MANAGER": "true"
      }
    }
  }
}
```

- Use an API base URL without `/search` or `/mcp`. Direct Tavily requires only `TAVILY_API_KEY`. Omit the URL and proxy flag to use `https://api.tavily.com`.
- With `TAVILY_PROXY_MANAGER=true`, searches request `?no_cache=true` and usage goes through the native `tavily-usage` tool at `/mcp`. [Some proxy builds](https://github.com/xuncv/TavilyProxyManager/blob/672f3a0a6e0b45f50a695d7cf568b6fe7338d2ac/server/internal/services/cache_service.go#L128) omit dates and output options from their cache keys. Supporting versions skip cache reads but may still write cache entries and log requests. Repeated searches may cost more.
- Optionally set `TAVILY_SEARCH_TIMEOUT` (1–30 seconds, default 15) for per-query search timeouts, and `TAVILY_MAX_CONCURRENCY` (1–5, default 5) to bound parallel batch search requests on rate-limited proxies.
- Optionally set `TAVILY_CACHE_TTL` (0–3600 seconds, default 60, `0` disables) for an in-process LRU cache keyed by full request parameters on `search` and `extract`, `TAVILY_FETCH_MAX_CHARS` (default 30000, `0` disables) to cap each extracted page, and `TAVILY_FETCH_BATCH_MAX_CHARS` (default 80000, range 2000–500000, `0` disables) to cap total serialized JSON output for batched `web_fetch` and `web_crawl`.
- `TAVILY_SEARCH_BATCH_MAX_CHARS` independently limits serialized `web_search(queries=...)` batches to 80000 characters by default. Set 2000–500000 or 0 to disable. Set both batch limits below the host tool limit to leave room for wrapping.
- Drop `GROK_*` and `FIRECRAWL_*`. Setting `TAVILY_ENABLED=false` disables all upstream operations. Both `grok-search` and `tavily-search` start the same stdio server.
- Reconnect your MCP server and refresh client tools. For a pinned installation, replace the branch with a tested full commit SHA. To roll back, use `@codex/archive-grok-tavily-0.2.3`, restore the Grok configuration and reconnect.

## Tools

| Tool | Example and behavior |
| --- | --- |
| `web_search` | `{"query":"technology updates","topic":"news","time_range":"day"}`. Defaults to `general`, `basic` and five results. |
| `get_sources` | Pass the returned `session_id` for full excerpts in citation order with available dates, scores and favicons. |
| `web_fetch` | `{"url":"https://docs.python.org/3/"}` returns Markdown directly. Use `urls` for a batch of 1–20 pages. |
| `web_map` | `{"url":"https://docs.python.org/3/","limit":10}` discovers links. The default limit is 50. |
| `web_crawl` | `{"url":"https://docs.python.org/3/","limit":2,"format":"text"}` retrieves page bodies. The default limit is five. |
| `get_usage` | On demand only. Uses `GET /usage` or proxy MCP. Returns the data source and numeric `key` and `account` fields where available. Proxy aggregation depends on deployment. |
| `get_config_info` | Local check of provider, flags and key presence. Does not expose the endpoint or key or test connectivity. |
| `toggle_builtin_tools` | Claude Code only. Defaults to `status`. Use `on` to block built-in search and fetch or `off` to restore them in the server project's `.claude/settings.json`. |

### Search and sources

Pass either `query` or `queries`. This example searches three topics concurrently in one MCP call, with up to five results per topic.

```json
{
  "queries": ["space news", "energy news", "transport news"],
  "topic": "news",
  "max_results": 5
}
```

Use 1–5 nonblank terms with shared options. The server trims whitespace and sends one separately metered Tavily request per distinct term. The batch runs up to `TAVILY_MAX_CONCURRENCY` (default 5) requests in parallel and waits for the slowest request, with `TAVILY_SEARCH_TIMEOUT` (default 15 seconds, up to 30) per query. If your client already searches concurrently, batching mainly reduces MCP round trips.

Batch responses list `results` and `failed_results` in input order within each list. By default (`deduplicate=true`), URLs already returned by earlier queries in the batch are skipped in later queries and reported via `duplicate_urls_skipped`; pass `deduplicate=false` to keep full per-query results. Each success contains `query` and the single-search fields. Use its own `session_id` for `get_sources`. A search with no matches counts as a success. Each failure contains `query` and `error`. If every search fails, the tool signals an MCP error.

When `batch_truncated=true`, search batches may shorten raw text or excerpts and omit optional fields. Use `get_sources` with each `session_id` to find the sources and `web_fetch` to read a specific URL. Single `query` calls are unchanged. Use `deduplicate=false` when each question needs independent evidence.

- `content_source` is `tavily`. Each numbered excerpt in `content` shows up to 700 characters followed by an ellipsis if truncated. Only upstream dates are shown. `sources_count` counts unique URLs. Treat web content as untrusted data.
- The process retains the 256 most recently used search sessions. Eviction, restart or routing to a different process can yield `session_id_not_found_or_expired`. Source lookup makes no upstream request.
- `max_results` accepts 1–20 and takes precedence over legacy `extra_sources`. A missing or zero legacy count defaults to five. `platform` appends a keyword, with no guaranteed coverage of services such as X. Use `include_domains` or `exclude_domains` for site filters. The Grok `model` parameter and `switch_model` are removed.
- Set `topic` to `general`, `news` or `finance`. Choose `time_range` (day/week/month/year) or use `start_date` and `end_date` with dates or timestamps. `country` applies to general searches only.
- Depths include `basic`, `fast`, `ultra-fast` and `advanced`. Advanced searches can use 1–3 `chunks_per_source`. With `auto_parameters=true`, Tavily may choose a more expensive depth if omitted.
- Optional output flags include `include_answer`, `include_raw_content`, `include_images`, `include_image_descriptions`, `include_favicon` and `include_usage`. The answer and URL-indexed raw pages appear under `answer` and `raw_content`. These can increase latency and context size.

### Filter by publication time

```json
{
  "query": "technology news",
  "start_date": "2026-12-12T10:55+08:00",
  "end_date": "2026-12-12T18:57+08:00"
}
```

Date-only bounds (YYYY-MM-DD) keep Tavily's date filtering. A timestamp at either end enables precise filtering and defaults to `topic=news`. Include `Z` or an explicit `±HH:MM` offset. Either bound may be omitted. Both bounds are inclusive. An end time given to the minute includes the whole minute. With seconds, the exact instant is the cutoff. In a mixed range, the date-only bound uses the start or end of that day in UTC+08:00.

The filter uses the publication time reported by Tavily. It cannot verify when the event occurred. Known timestamps are displayed in UTC+08:00, with the original in `get_sources` under `published_date_raw`. Each request covers the UTC dates plus one day on either side. For each query, the server filters up to 20 candidates, deduplicates URLs, then applies `max_results`. The `time_filter` counts candidates, missing or unverifiable timestamps, and out-of-window entries. An empty result only means this candidate set had no verified matches.

Raw content is restricted to matched sources. Precise queries reject `include_answer`, `include_images` and `include_image_descriptions` because those outputs have no independently verifiable timestamps.

### Extraction and crawling

Pass either `url` or `urls` to `web_fetch`. Batches accept 1–20 URLs (deduplicated automatically), and single requests with images, favicon or usage return structured results. Partial success preserves `results` and `failed_results`. If no usable body is returned, the tool signals an MCP error. Try `extract_depth=advanced`, `format=text`, or `max_chars` (500–200000, per-page cap defaulting to `TAVILY_FETCH_MAX_CHARS=30000`).

Batched `urls` and `web_crawl` use `TAVILY_FETCH_BATCH_MAX_CHARS` per call. URLs and failure details take priority. Short pages stay intact where possible and long pages share remaining space, reporting `truncated`, `original_length` and `returned_length`. Large fields such as images, favicons or titles may be dropped with counts in `omitted_fields`. If essential identifiers still exceed a search, extraction or crawl budget, the response asks for smaller batches and reports `omitted_results`. When even the failure list cannot fit, `omitted_failures` gives its count.

Mapping and crawling default to depth 1, breadth 20 and external links disabled. Use `instructions`, `select_paths`, `exclude_paths`, `select_domains`, `exclude_domains` and `allow_external`. Paths and domains accept regex patterns. A 30-second deadline applies to upstream operations. Legacy `timeout` accepts 10–150 seconds and is capped at 30. Start with a low `limit` to control output size and cost.

## Verification

1. Check `get_config_info` for `provider=tavily`, `enabled=true`, `key_configured=true` and the expected proxy mode.
2. Run a news search, compare links with `get_sources` in the same process, then extract one public URL. Live requests may consume credits.
3. For temporary diagnostics, set `TAVILY_DEBUG=true` and reconnect. Look for operation, status and elapsed time on stderr or in MCPHub's `Upstream server stderr` logs. Some MCPHub configurations discard stderr. Check the actual tool error or body even on HTTP 200. Disable diagnostics when finished. Client and proxy logs may separately store payloads.

Run the offline suite with mocked responses and no API keys.

```bash
uv venv
uv pip install -e '.[dev]'
PYTHONPATH=src .venv/bin/python -m pytest -q
```

Derived from [GuDaStudio/GrokSearch](https://github.com/GuDaStudio/GrokSearch) and built with [FastMCP](https://github.com/jlowin/fastmcp). [MIT license](../LICENSE).
