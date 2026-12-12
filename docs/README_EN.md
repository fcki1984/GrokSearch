# GrokSearch · Tavily-only MCP

[中文](../README.md) · [Changelog](../CHANGELOG.md) · [Archived Grok + Tavily 0.2.3](https://github.com/fcki1984/GrokSearch/tree/codex/archive-grok-tavily-0.2.3)

This branch uses Tavily for search, extraction, mapping and crawling. A search sends one request and returns numbered excerpts with links for the calling model to cite. It makes no calls to Grok, Firecrawl, page extraction or quota reporting.

## MCPHub setup

Install Git and [uv](https://docs.astral.sh/uv/) with Python 3.10+. This example uses [TavilyProxyManager](https://github.com/xuncv/TavilyProxyManager). Keep your existing server name, Tavily base URL and key. Store credentials in your deployment configuration.

```json
{
  "mcpServers": {
    "grok-tavily-search": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/fcki1984/GrokSearch@codex/tavily-only",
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

- `content_source` is `tavily`. Each numbered excerpt in `content` shows up to 700 characters followed by an ellipsis if truncated. Only upstream dates are shown. `sources_count` counts unique URLs. Treat web content as untrusted data.
- The process retains the 256 most recently used search sessions. Eviction, restart or routing to a different process can yield `session_id_not_found_or_expired`. Source lookup makes no upstream request.
- `max_results` accepts 1–20 and takes precedence over legacy `extra_sources`. A missing or zero legacy count defaults to five. `platform` appends a keyword, with no guaranteed coverage of services such as X. Use `include_domains` or `exclude_domains` for site filters. The Grok `model` parameter and `switch_model` are removed.
- Set `topic` to `general`, `news` or `finance`. Choose `time_range` (day/week/month/year) or use `start_date` and `end_date` (YYYY-MM-DD). `country` applies to general searches only.
- Depths include `basic`, `fast`, `ultra-fast` and `advanced`. Advanced searches can use 1–3 `chunks_per_source`. With `auto_parameters=true`, Tavily may choose a more expensive depth if omitted.
- Optional output flags include `include_answer`, `include_raw_content`, `include_images`, `include_image_descriptions`, `include_favicon` and `include_usage`. The answer and URL-indexed raw pages appear under `answer` and `raw_content`. These can increase latency and context size.

### Extraction and crawling

Pass either `url` or `urls` to `web_fetch`. Batches and single requests with images, favicon or usage return structured results. Partial success preserves `results` and `failed_results`. If no usable body is returned, the tool signals an MCP error. Try `extract_depth=advanced` or `format=text` as needed. Filter support depends on the upstream. If extraction is blocked, label any cited search excerpt accordingly.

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
