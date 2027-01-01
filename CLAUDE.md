# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

This is a **public repository**. Never commit `.env`, `agent_config.json`, `usage.db`, `.agent_state.json`, `certs/`, real tokens, cookie values, or real org UUIDs/IPs.

## Commands

```bash
./run.sh                          # start hub: exports .env, then `uv run --locked python app.py` (http://localhost:5000, https:// if TLS on)
uv run python hub/scanner.py      # one-off scan of ~/.claude/projects JSONL into usage.db, prints stats
uv run python hub/scraper.py      # fetch claude.ai usage via browser cookies, save snapshot, print JSON
uv run python hub/hub_tls.py      # create/refresh TLS certs in certs/ without starting the hub
python3 agent/sync_agent.py       # remote agent push (needs agent_config.json next to it)
prek run --all-files              # every check that runs on commit
```

Dependencies are managed with uv: exact pins in `pyproject.toml`, hashes in `uv.lock`. After changing them, run `prek run --all-files`: it updates `uv.lock` and the pip fallback `requirements.txt`, which is generated, so never edit it by hand (`run.sh` uses `--locked` and refuses a stale lock).

`.pre-commit-config.yaml` checks every commit: secrets (gitleaks with the extra rules in `.gitleaks.toml`, plus a block on private files), ruff lint and format, ty, shellcheck, the lock files, and basic file hygiene. Turn it on once per clone with `prek install --allow-missing-config`; never bypass it with `--no-verify`. Hooks that fix files still fail that commit: stage the fixes and commit again. The agent is type-checked apart from the hub, as Python 3.9 (Apple's version) and with no packages installed, so a third-party import in it fails the commit.

There is no test suite or build step. Frontend is plain JS/CSS served by Flask (no bundler); the Chart.js `<script>` tag carries an SRI hash that must be updated if the version changes.

Env vars read by the hub: `REMOTE_TOKEN`, `HOST` (default `127.0.0.1`), `PORT` (default 5000), `FLASK_DEBUG`, and `TLS_MODE` (`off` | `self-signed` | `custom`) with `TLS_HOSTNAMES`, `TLS_CERT_DIR`, `TLS_CERT_FILE`, `TLS_KEY_FILE`.

## Architecture

Hub-and-agent design around a single SQLite file, `usage.db` (repo root, git-ignored).

`app.py`, `run.sh`, `requirements.txt`, `usage.db` and `certs/` must stay in the repo root: existing installs use those paths. Modules in `hub/` sit one level down, so they reach the root with `Path(__file__).parent.parent`. They don't import each other, which is what lets `python hub/<module>.py` run them directly.

- **`hub/scanner.py`** — owns the DB schema (`init_db`) and local ingestion. Parses `~/.claude/projects/**/*.jsonl`, dedupes streaming events by `message.id`, aggregates turns into sessions, and tracks per-file mtime/line count in `processed_files` to skip unchanged files. Also owns `MODEL_PRICING` and `_estimate_cost` (cache read = per-model rate in the table, cache write = 1.25× input rate for the 5-minute cache, 2× for the 1-hour cache). `turns.cache_creation_1h_tokens` is NULL when the split is unknown (stored before it was recorded, or pushed by an older agent); never fill it with a guess. `backfill_cache_splits` recovers it from local logs once per database, and `fill_cache_split` from re-pushed turns.
- **`hub/scraper.py`** — pulls live plan utilization from claude.ai's internal `/api/organizations/{uuid}/usage` using session cookies copied from a local browser (Firefox directly via a copy of `cookies.sqlite` in a private `TemporaryDirectory`; Chromium-family via `browser_cookie3`) and `curl_cffi` with browser TLS impersonation to get past Cloudflare. `detect_plan` maps `extra_usage.monthly_limit` (cents) to Pro / Max 5× / Max 20×. Snapshots go to `web_usage_snapshots` (`machine` is NULL for the hub's own, else the agent that pushed it). `scraper.py --write FILE` saves plan usage for the agent instead; `setup_mac_agent.sh --web-usage` copies this one file to the Mac as `web_usage.py`, so it must not import other repo modules. `plan_usage_fields` is the whitelist of what leaves that machine and the validation of what the hub accepts: never add account identifiers to it.
- **`hub/hub_tls.py`** — TLS for the hub. `self-signed` mode keeps a private CA plus a server cert in `certs/` (re-issued near expiry, when `TLS_HOSTNAMES` changes, or when the key doesn't match; CA is kept and never silently replaced). A daemon thread re-checks every 12 hours and swaps a renewed cert in through the SNI callback, without a restart. Any misconfiguration raises `TLSConfigError` and the hub exits — it must never fall back to plain HTTP.
- **`app.py`** — Flask API + dashboard. `@app.before_request` runs `init_db` on every request, so schema migrations happen lazily; `init_db` creates every table, including `settings`. `POST /api/sync` runs `scan()` then `collect()`. `POST /api/remote/push` (Bearer `REMOTE_TOKEN`, constant-time compare, 10 MB / record-count caps) ingests agent data tagged with a `machine` name. `POST /api/remote/web-usage` (same token, 64 KB cap) takes an agent's plan usage, or why its fetch failed; the last report is in the `remote_web_usage` setting. Settings (plan override, billing start date, `pricing_version`) live in a key/value `settings` table. Billing-period logic is in `/api/stats/billing-periods` (design in `docs/superpowers/specs/`).
- **`agent/sync_agent.py`** — **stdlib-only by design** (copied alone to remote machines; do not add third-party imports). Re-implements JSONL parsing/aggregation/pricing independently of `hub/scanner.py`, reads `agent_config.json` and keeps incremental state (a byte offset per log, and the last plan usage sent) in `.agent_state.json`, both next to itself, and only advances that state after a successful push. Runs every 15 minutes on people's laptops and usually finds nothing new, so keep that path cheap: import network modules only inside the functions that use them. Pushes `web_usage.json` if it holds a new fetch, before reading any log, because that step saves the state. The Mac setup runs it in a sandbox that can read only its own directory and the logs, and write only its state file. Always verifies the hub's certificate and hostname (optional `ca_cert` in its config).
- **Frontend** — `templates/index.html` + `static/app.js` fetch the `/api/*` endpoints and render with charts; `static/style.css`.

### Things that must stay in sync

- **Pricing** is duplicated in `hub/scanner.py` and `agent/sync_agent.py`. `MODEL_PRICING` uses substring matching in dict order, so more-specific keys (e.g. `claude-opus-4-7`) must come before generic ones (`claude-opus-4`). The hub ignores agent-sent costs and reprices pushed turns with `scanner._estimate_cost`, so the agent's table only matters for its own output, but keep both identical. `LONG_PROMPT_PRICING` (models that cost more above a prompt-size threshold) and `MODEL_PRIORITY` are duplicated too.
- **Repricing**: after changing `MODEL_PRICING` or `LONG_PROMPT_PRICING`, bump `PRICING_VERSION` inside `recalculate_all_costs` (`hub/scanner.py`); on next startup all turn/session costs are recomputed from stored token counts.
- **Schema changes**: add columns via the try-`SELECT`/`except OperationalError`/`ALTER TABLE` pattern in `init_db`; remote push SQL in `app.py` must match.
- **macOS sandbox**: `scripts/setup_mac_agent.sh` runs the agent under a deny-by-default sandbox profile. If the agent reads a new directory, writes a new file or connects anywhere else, the profile must allow it, or the job fails on macOS only.
- The README's pricing table, API endpoint table, and `CHANGELOG.md` (Keep a Changelog format) are user-facing docs updated alongside code changes.
