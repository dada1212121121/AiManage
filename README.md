# AiManage Studio (`agy`)

Multi-Agent OAuth Account Pool, Quota Telemetry, Process Lifecycle & Hot-Switch Management Suite — zero external Python dependencies (pure Python 3.8+ standard library + vanilla HTML/CSS/JS Web Studio).

Supports **6 AI Coding Agent Platforms**:
- **Google Antigravity** (Official OAuth, 5h/Weekly/Model Quota Telemetry, ACP Token Sync)
- **Kiro IDE / CLI** (AWS SSO / Builder ID / Enterprise IAM Identity Center + `kiro-cli` SQLite bridge)
- **OpenAI Codex** (OAuth / API Key / `auth.json` pool & auto-refresh)
- **Claude Code** (`~/.claude/.credentials.json` atomic switching & quota tracking)
- **Cursor Agent** (Official OAuth login, `crsr_` API key exchange, plan/usage telemetry)
- **Grok Code** (OAuth device flow & quota tracking)

## Highlights (v3.0 UX & Reliability Edition)

- **Responsive Obsidian & Gold Web Studio**: Dual Dark/Light theme, real-time SSE (`/api/events`) updates with visibility-aware fallback polling, diff-skipped zero-flicker rendering, debounced search, 3-state quota sort, styled confirm/prompt dialogs, keyboard shortcuts (`/` search, `Esc` dismiss, `Enter` submit), and click-to-copy across all 6 platforms.
- **High-Speed Parallel Backend**: HTTP/1.1 Keep-Alive, in-memory pre-gzipped static caching with ETag/304, concurrent 4-way Cloud Code / Cursor quota telemetry, parallel batch imports & Kiro verification, single-scan process discovery across all 6 agents, and thread-local WAL SQLite projections.
- **Atomic Switching & Security**: `0o600` atomic file writes (`core/atomic_fs.py`), locked `meta.json` read-modify-write, switch-generation guards preventing background refresh races, isolated temporary `GEMINI_HOME` during Antigravity OAuth login, static path-traversal protection, and same-origin/LAN cross-site request guards.
- **Unified Multi-Agent CLI**: Manage all 6 platforms (`antigravity`, `kiro`, `codex`, `claude`, `cursor`, `grok`) via `agy` CLI with `#` index switching, rollback, auto-switch, process inspection/cleanup, and verify commands.

## Quick Start

```bash
# Start Web Studio (default port 18902)
python3 main.py server --port 18902

# CLI examples
python3 main.py --version
python3 main.py list
python3 main.py switch 1
python3 main.py kiro list
python3 main.py cursor list
python3 main.py codex ps
```

## Environment Variables

| Variable | Description |
|---|---|
| `AGY_PORT` | Default Web Studio HTTP port (`18902`) |
| `AGY_DATA_DIR` | Data directory for account pool, metadata, and SQLite cache |
| `AGY_OAUTH_CLIENT_ID` | Google Antigravity OAuth Client ID (required for Google OAuth refresh) |
| `AGY_OAUTH_CLIENT_SECRET` | Google Antigravity OAuth Client Secret |
| `AGY_PROXY` / `AGY_NO_PROXY` | HTTP proxy URL, or set `AGY_NO_PROXY=1` / `AGY_PROXY=none` to disable fallback proxy |
| `AGY_ALLOWED_ORIGINS` | Comma-separated extra CORS origins if accessed cross-site from a custom domain |
| `AGY_T3_MODE` | Set `1` to enable T3 Code runtime adapter & busy-thread switch protection |
