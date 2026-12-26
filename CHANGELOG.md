# Changelog

## 0.3.6 - 2026-12-13

- Bound serialized extraction and crawl batches even when images, titles or other metadata exceed the budget. Report omitted fields or ask for smaller batches if essential identifiers cannot fit.
- Add an independent search batch limit, `TAVILY_SEARCH_BATCH_MAX_CHARS` (default `80000`, `0` disables), exposed as `search_batch_max_chars` by `get_config_info`. Prioritize session IDs and partial failures over raw pages and optional data. Single queries and upstream concurrency are unchanged.

## 0.3.5 - 2026-12-26

- Add a total serialized JSON output budget (`TAVILY_FETCH_BATCH_MAX_CHARS`, default `80000`, `0` disables) for batched `web_fetch(urls=[...])` and `web_crawl`, preventing host-side hard truncation (such as Open WebUI's 100,000-char limit) from dropping trailing URLs, `failed_results`, or breaking JSON.
- Preserve all page metadata and complete `failed_results` first, then allocate remaining JSON-escaped body budget via water-filling so short pages stay intact while long pages share remaining budget fairly and report `truncated`, `original_length`, and `returned_length` alongside a single-page deep-read hint.
- Expose `fetch_batch_max_chars` in `get_config_info`.

## 0.3.4 - 2026-12-13

- Add cross-query URL deduplication to batched `web_search` (`deduplicate=true` by default, reporting `duplicate_urls_skipped` when repeated URLs are omitted).
- Add page body length protection via `max_chars` on `web_fetch` and `web_crawl` (default `TAVILY_FETCH_MAX_CHARS=30000`, `0` disables), clearly marking truncated responses with original lengths.
- Add an in-process LRU + TTL response cache (`TAVILY_CACHE_TTL`, 0–3600s, default 60s) keyed by complete normalized request parameters for `search` and `extract`, avoiding proxy cache-key collisions while cutting repeat latency and credit usage.
- Increase HTTP keep-alive expiry from 30s to 90s and expose `cache_ttl_seconds` and `fetch_max_chars` in `get_config_info`.

## 0.3.3 - 2026-12-13

- Enable HTTP redirects (`follow_redirects=True`) on Tavily clients and retry once within the same deadline when a pooled keep-alive connection hits `RemoteProtocolError`.
- Remove `/crawl`-only parameters (`extract_depth`, `format`, `include_images`, `include_favicon`) from `web_map` and add `TextContent` JSON fallback plus timeout handling to `proxy_usage`.
- Add `TAVILY_SEARCH_TIMEOUT` (1–30s, default 15s) and `TAVILY_MAX_CONCURRENCY` (1–5, default 5) to bound batch search tail latency and proxy concurrency, and expose them in `get_config_info`.
- Deduplicate `web_fetch` target URLs and extracted pages, validate `chunks_per_source` locally for `search_depth=advanced`, support nanosecond/lowercase-`z`/compact-offset ISO timestamps in `publication.py`, and re-raise any non-`Exception` `BaseException` cleanly in batch searches.

## 0.3.2 - 2026-12-13

- Add parallel `queries` to `web_search` for up to five terms. Keep the single `query` response unchanged. Each distinct term uses one Tavily request and has its own result limit and source session.
- Preserve successful searches alongside `failed_results` on partial failure. Report an MCP tool error if every search fails.

## 0.3.1 - 2026-12-12

- Accept offset-aware timestamps in `web_search` date bounds. Filter publication times before deduplication, source caching and raw content output. Report missing and out-of-window timestamps.
- Display known publication times in UTC+08:00 and preserve the original in `get_sources`. Date-only queries keep the existing upstream filters.

## 0.3.0 - 2026-12-12 (Tavily-only branch)

- Simplify MCP tool descriptions to cover purpose, parameter constraints and return values.
- Use one Tavily request per search with a shared HTTP client. Keep `grok-search` and add `tavily-search` as equivalent entry points. Remove Grok, Firecrawl, model selection and the `tenacity` dependency.
- Return numbered excerpts, links and available dates. Cache all unique sources for `get_sources`, including searches with legacy `extra_sources=0`. Add search filters, optional answers, raw content, images and usage.
- Keep plain single-page extraction and add batch results with partial failures. Add `web_crawl`, extend `web_map` and report sanitized upstream errors.
- Add `get_usage`, local configuration checks, optional timing logs and TavilyProxyManager support. See the [migration guide](README.md) for deployment and rollback.

## 0.2.3

### Bug Fixes & Reliability
- Extracted structured `citations` and `annotations` (`url_citation`) from Grok SSE and non-streaming responses so `web_search` and `get_sources` preserve upstream Grok citations instead of dropping them.
- Streamlined `search_prompt` to avoid forcing multi-round parallel pre-response searches that frequently pushed first-token latency past upstream 30s empty-stream abort thresholds.
- Fixed SSE/non-streaming crash (`TypeError`) when `delta.content` or `message.content` is `null`, and stripped trailing slashes from `GROK_API_URL` before appending `/chat/completions`.
- Fixed `sources.py` stripping prose paragraphs containing inline Markdown links, truncating answers on mid-document headings, and truncating URLs containing balanced parentheses; added multi-loop-safe `asyncio.Lock` and metadata enrichment in `merge_sources`.
- Fixed `toggle_builtin_tools` escaping to filesystem root `/` outside git repositories, and added `action` validation and malformed JSON/IO error handling.
- Fixed Firecrawl scrape skipping all attempts when `GROK_RETRY_MAX_ATTEMPTS=0`, added retry backoff, and handled both Firecrawl v1/v2 `data` shapes safely.
- Fixed `web_fetch` reporting a clear configuration error when `TAVILY_ENABLED=false` and `FIRECRAWL_API_KEY` is unset.
- Added 300s TTL and per-loop lock to `_AVAILABLE_MODELS_CACHE` without caching failed fetches; applied OpenRouter `:online` suffix to per-request `model` overrides; added sanitized warning logging on Grok unavailability.
- Switched `grok_search.__init__` to lazy `mcp` export to eliminate `RuntimeWarning` when launching via `python -m grok_search.server`.
- Hardened `config.py` numeric environment parsing and cross-platform temp log directory fallback, switched `logger.py` to daily log rotation, and replaced abrupt `os._exit(0)` shutdown in `main()`.
- Added `.gitignore` for local virtualenvs, build/test caches, and secret files.

### Refactoring
- Extracted Tavily and Firecrawl clients into `providers/tavily.py` and `providers/firecrawl.py` with `follow_redirects=True` while preserving compatibility wrappers in `server.py`.
- Removed unused dead code and unused prompts from `providers/grok.py`, `providers/base.py`, and `utils.py`.

## 0.2.2 - 2026-09-12 (task branch, unreleased; no tag)

- `web_fetch` now returns an MCP tool error, rather than successful failure text, when all configured extraction services provide no usable content.
- This change does not identify 404 separately because the current extraction helpers do not retain a provider-specific failure reason.
- Verification: focused regression 1/1, full suite 34/34, and source compilation passed.

## 0.2.1 - 2026-09-11 (task branch, unreleased; no tag)

Implementation base commit: `7aa972843dad643da059c02819b61aefcd85527f`; current `server.py` SHA-256: `58d23341c4a09a5617782d4d94d6e5a43182ad7fc0a2ea06b1b5ba6a7e30a1c4` (unreleased; no tag).

- `web_search` still requires Grok and preserves pre-provider validation errors. When Tavily is enabled and configured, every locally validated request schedules one standby Tavily Search concurrently with the single Grok Search call, with `max_results` at least 5. No retry or second Tavily Search is added.
- Nonblank Grok content wins. Blank content, Grok's 30-second whole-operation deadline, and upstream HTTP/transport errors can use the complete already-fetched standby Tavily results. Otherwise the call fails explicitly instead of succeeding with blank content.
- `extra_sources` still controls supplementary sources exposed and cached on the Grok-success path and the existing Firecrawl allocation. Setting it to `0` disables those extras and Firecrawl, but not configured Tavily standby. Standby-only results do not affect `sources_count` or `get_sources`; Firecrawl never supplies fallback body content.
- Successful provider responses retain `session_id`, `content`, and `sources_count` and include `content_source` (`grok` or `tavily_search_fallback`). Fallback excerpts remain explicitly labeled and are not claimed to be Grok-generated or synthesized.
- Grok Search and Tavily Search/Extract/Map each have a 30-second whole-operation cap. `web_fetch` retains its Firecrawl fallback. `web_map` still accepts `timeout` 10-150 with default 150, while its effective Tavily cap is `min(timeout, 30)`.
- Known limitations: these operation caps are product budgets, not end-to-end SLAs. Optional uncached model validation can add time, Firecrawl retains independent timing, and both-provider allocation may wait for Firecrawl. There is no Grok retry, second Tavily request, automatic Extract fallback for search, or supplementary-provider reallocation. This change does not establish production reliability, an SLA, all upstream-failure behavior, or the Grok2API root cause.
- Verification for the standby change is pending the focused regression, complete suite, compile, and metadata checks listed in the design. Earlier 30/30 and quick-smoke evidence applies only to the previous runtime source patch and does not verify this implementation.

## 0.2.0 - 2026-08-30 (task branch, unreleased; no tag)

Runtime patch artifact: `17c24700e30c440bf1ed7b6ff4324385d650e032d32aff0dfd265960630b80c3` (SHA-256).

- Breaking MCP contract change: `tools/list` now exposes seven tools instead of 13. Removed `plan_intent`, `plan_complexity`, `plan_sub_query`, `plan_search_term`, `plan_tool_mapping`, and `plan_execution`; retained `get_config_info`, `get_sources`, `switch_model`, `toggle_builtin_tools`, `web_fetch`, `web_map`, and `web_search`.
- Migration: remove calls to the six deleted `plan_*` tools and their explicit planning prerequisites, then invoke the required search or retrieval tool directly.
- Persistence: removed the in-memory planning engine and planning-session state. No environment variable, credential, transport, provider API, or persistent-storage contract changed.
- Verified with Python 3.12.4, FastMCP 3.4.7, and MCP 1.29.1: pre/post metadata SHA-256 `29a4b58ea2b9737692fd4272b37d599840e3e42536a22352071f90bd47aa3595` / `8d33d6c60d59d0488a255409173e436b5ad3f221036dc2f12a69483cab41956a` produced diff SHA-256 `3b70e28062dc82d9c24b03730f38e9e0d4902bf6ca8715dd1e860f369252fa76`, matching retained metadata except for the approved `web_search.description` change; package stdio initialization and `tools/list` exited 0 in 0.589 seconds with exactly the seven retained names and zero stderr; the focused regression and complete existing suite each collected five tests and passed 5/5 with exit 0; `compileall` exited 0; and the planning-name residual scan found no matches in runtime, tests, README variants, or `pyproject.toml`.
- Known issues: external consumers of the removed tools remain unknown, so migration is breaking. The observed 120-second remote aggregator timeout is not addressed. Context, latency, and tool-selection benefits remain hypotheses.
