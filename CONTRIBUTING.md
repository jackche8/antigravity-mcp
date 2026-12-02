# Contributing to Antigravity Agent Hub

Thank you for your interest in contributing! Bug reports, documentation improvements, English Web UI i18n, and focused pull requests are all welcome.

## Development Setup

```bash
git clone https://github.com/jackche8/antigravity-mcp.git
cd antigravity-mcp
uv sync --python 3.12
```

If you plan to run the Playwright Web UI end-to-end tests locally, install Chromium once:

```bash
uv run playwright install chromium
```

## Architecture Rules

This repository enforces strict architectural boundaries via automated AST checks in [`tests/guards/test_architecture_guards.py`](tests/guards/test_architecture_guards.py):

1. **Zero-dependency SDK (`libs/agy_sdk`):** Must use only the Python standard library and never read `os.environ` directly.
2. **One-way 3-layer architecture (`src/agy_hub`):**
   - `logic/` — pure data models, SQLite WAL store, migrations, event bus, and `HubClient` (no FastAPI/MCP imports, no `os.environ` reads).
   - `biz/` — business orchestration and use-case rules (no API/MCP/CLI framework imports).
   - `api/`, `mcp_bridge/`, `cli.py` — thin entrypoints.
   - `web/ui/` — pure UI rendering components (no network calls, no `EventSource`, no `localStorage`, no imports from `web/biz/`).
3. **Single-source Daemon:** Both `mcp_bridge` and `cli.py` communicate exclusively through `HubClient` over HTTP/SSE — never accessing SQLite, `agy_sdk`, or `ProfileStore` directly.
4. **Compact 4-Tool MCP Surface:** `agy-mcp` exposes only `agent`, `session`, `mcp`, and `hub` via the `(op, params)` protocol.

## Verification Gate

Before opening a pull request, run the unified verification gate and ensure every check passes:

```bash
uv run python scripts/gate.py
```

This runs:
- `ruff check`
- `mypy --strict` across `src` and `libs/agy_sdk/src`
- `node --check` across all frontend JS modules
- AST architectural guards, SDK unit tests, backend/API/SSE tests, MCP/CLI E2E tests, and Playwright Web Console E2E tests

If you have `agy` installed and authenticated locally, you can also run live smoke tests:

```bash
uv run python scripts/gate.py --live-agy
```

## Pull Request Guidelines

- Keep changes focused on a single bug fix or feature.
- Add or update tests at the layer that owns the behavior.
- Describe the motivation, behavior change, and verification output in your PR description.
- By contributing, you agree that your contributions will be licensed under the [MIT License](LICENSE).
