# GrokSearch maintenance

- The active stdio server uses only Tavily. Keep the existing `grok-search` command and `web_search`, `web_fetch`, `get_sources` names for MCPHub users. The hybrid release lives on `codex/archive-grok-tavily-0.2.3`.
- Use the configured Tavily base URL for all calls. Never store credentials, private endpoints or user queries in the repository. Keep stdout reserved for MCP.
- Run offline checks with `PYTHONPATH=src .venv/bin/python -m pytest -q`. Test with synthetic payloads and no network. Use [README](README.md) for deployment and live smoke checks. Keep [English documentation](docs/README_EN.md) and [changelog](CHANGELOG.md) in sync with public changes.
