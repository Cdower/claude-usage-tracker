# Changelog

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

---

## [Unreleased]

### Added
- **Self-signed certificate renewal while running** — the hub re-checks the server certificate every 12 hours and serves a renewed one to new connections without a restart
- Prices for the Claude 5 models: Fable and Mythos 5 / 5.1 / 5.2, Opus 5 / 5.5 / 5.6, Sonnet 5 / 5.5 / 5.6 and Haiku 5.5. They previously fell back to $3/$15
- Per-model cache-read rates: Fable and Mythos 5.1 / 5.2 charge 0.025× input and Opus and Sonnet 5.5 / 5.6 charge 0.05×, instead of the 0.1× every model used before
- 1-hour cache writes are recorded (`cache_creation_1h_tokens`), pushed by the sync agent and priced at 2× input instead of 1.25×
- Cache-write splits for turns already stored are recovered from logs that still exist: automatically on the hub's own machine, and by running an updated agent once without its state file on remote machines (see README). Turns whose logs are gone keep the 1.25× rate
- Haiku 5.5's higher rates for requests with a prompt over 100K tokens
- Fable and Mythos rank above Opus when new usage is merged into a session that already has a model label
- **Plan usage from an agent machine** — a hub with no signed-in browser (a server or container) can show the plan usage bars. `scripts/setup_mac_agent.sh --web-usage` adds a job that reads plan usage from claude.ai on the Mac, and the sync agent pushes the percentages, reset times and extra-usage amounts to the new `POST /api/remote/web-usage`. Session cookies stay on the Mac. The dashboard shows which machine the numbers came from and when
- Running `scripts/setup_mac_agent.sh` without a hub URL updates an installed agent and keeps its config
- `scripts/setup_mac_agent.sh` installs the sync agent on a Mac and schedules it with a LaunchDaemon, which Apple exempts from local network privacy (LaunchAgents are blocked from LAN addresses)
- Commit hooks for contributors, run with prek: ruff lints and formats the Python code, ty checks its types, shellcheck checks the shell scripts, and `uv.lock` and `requirements.txt` are kept in step with `pyproject.toml`. The hub doesn't install these tools

### Changed
- **The sync agent uses fewer resources** — it continues each log from where it stopped instead of reading it from the start, checks that the hub is reachable before reading anything, skips other record types without decoding them, and loads networking code only when there is something to send. State files from older agents keep working: a log that changes after the update is read and sent once more in full, and the hub ignores the turns it already has
- **Files moved out of the repository root** — `scanner.py`, `scraper.py` and `hub_tls.py` are now in `hub/`, `sync_agent.py` and `agent_config.example.json` in `agent/`, and `CONTRIBUTORS.md` in `docs/`. The hub still starts with `./run.sh` or `app.py`, and `.env`, `usage.db` and `certs/` stay in the root. Agents copied to other machines need no change. If you run the agent from inside a checkout, move `agent_config.json` and `.agent_state.json` (and `ca.pem`, if you use one) into `agent/` and update the path in your cron job

### Fixed
- The sync agent sent its whole backlog in one request, so a first push over the hub's 10 MB limit (roughly 25,000 turns) failed with HTTP 413 on every run, forever. It now sends batches of up to 5,000 turns and saves its progress after each
- The sync agent lost a turn when it read a log while its last line was still being written
- An interrupted run could leave the sync agent's state file half written, which stopped every later run. The file is now replaced in one step, and an unreadable one is rebuilt
- The sync agent's state file kept an entry for every log Claude Code had deleted
- The sync agent wrote nothing when a log had changed but held no new usage, and `scripts/setup_mac_agent.sh` then reported that the background job did not push, with an empty log. It now says "Nothing new to push.", and the Mac job writes its log as it runs
- `claude-opus-4-8` matched the generic `claude-opus-4` entry and was priced at $15/$75 instead of $5/$25
- Remote pushes overwrote a session's token totals, cost and turn count with the latest batch only (the sync agent parses incrementally and sends per-batch deltas); the hub now recomputes each pushed session's totals from its stored turns
- `sync_agent.py` still priced Opus 4.5+ at $15/$75 and Haiku 4.5 at $0.80/$4, overstating costs from remote machines; its table now matches the hub's
- The hub now prices pushed turns itself from token counts instead of trusting the cost sent by the agent, so agents that haven't been updated can't report wrong costs
- Costs already stored are recalculated on first startup (pricing version bumped)
- **Sync Now** looked like it did nothing when claude.ai usage couldn't be fetched. The dashboard now shows the result of each sync, including why the claude.ai fetch failed, and no longer says "Last synced" when the sync itself failed
- `/api/web-usage/latest` returned 404 until the first claude.ai snapshot, which showed up as an error in the browser console. It now returns 200 with an empty `bars` list and a null `timestamp`
- The plan badge could show just "Plan" instead of your plan once a plan usage snapshot existed
- Reset countdowns on the plan usage bars were frozen at the moment of the snapshot; they now count down from the current time

### Security
- `scripts/setup_mac_agent.sh` runs the agent in a macOS sandbox: it can read Claude Code's logs and its own directory, write its state file and module cache, and connect to the hub's port, and nothing else. Run the script again to apply it to an existing install
- Pre-commit hooks scan every commit for secrets with gitleaks, including claude.ai session cookies, which its built-in rules miss, and refuse `.env`, `agent_config.json`, `*.db` and `certs/`
- Self-signed CA is never silently replaced: a missing or mismatched `ca.pem` / `ca-key.pem` stops the hub with instructions; CA expiry is checked (warning in the final year, error within 30 days) and server certificates never outlive the CA
- Certificate and key files are written atomically, and a server key that doesn't match its certificate triggers re-issue, so an interrupted renewal can't leave the hub unable to start

### Removed
- Unused `ANTHROPIC_ADMIN_API_KEY`, `CLAUDE_PLAN` and `MONTHLY_TOKEN_LIMIT` from `.env.example`

---

## [0.7.0] — 2026-09-27

### Added
- **TLS for the hub** — `TLS_MODE=self-signed` generates a private CA and server certificate (reused across restarts, server cert re-issued on expiry or hostname change); `TLS_MODE=custom` serves an externally managed certificate from `TLS_CERT_FILE` / `TLS_KEY_FILE`. With TLS on the hub serves HTTPS only; `TLS_MODE=off` (default) keeps plain HTTP
- **Sync agent `ca_cert` option** — verifies a self-signed hub against its CA certificate; certificates and hostnames are always verified. The agent warns when pushing over plain HTTP to a non-local hub
- `REMOTE_TOKEN` and TLS settings documented in `.env.example`

### Changed
- Dependencies managed with uv: exact pins in `pyproject.toml`, hashes in `uv.lock`, `run.sh` uses `uv run --locked`; `requirements.txt` is now a hash-pinned export for `pip install --require-hashes`
- Upgraded Flask 3.0.0 → 3.1.3 (fixes CVE-2026-27205) and Flask-CORS 4.0.0 → 6.0.5 (fixes CVE-2024-1681, CVE-2024-6221, CVE-2024-6839, CVE-2024-6844, CVE-2024-6866); curl_cffi pinned to 0.16.3, browser-cookie3 to 0.20.1
- Removed unused `python-dotenv` dependency (`run.sh` loads `.env` itself)
- CORS origins follow the configured scheme and port

### Security
- Chart.js script tag carries a Subresource Integrity hash (verified against the npm registry tarball)
- Temporary copies of the Firefox cookie database are always deleted, including when the copy or query fails (previously a failed query left a full copy of the cookie DB in the temp directory)

### Fixed
- Fresh installs returned HTTP 500 on every request: cost recalculation read the `settings` table before it was created

---

## [0.6.0] — 2026-05-15

### Added
- **Billing History section** — per-billing-period breakdown of tokens, estimated API cost, plan cost, and savings; Period 0 covers pre-paid (free plan) usage; empty completed periods suppressed
- **Billing start date banner** — prominent date input below the header prompts users to enter their first billing cycle date, with a hint to check Claude → Settings → Billing; collapses to a compact display once set
- **Methodology & Sources section** — explains cache token accounting, plan vs. API comparison caveats, and links to the Anthropic pricing page and the May 2026 usage limits announcement

### Fixed
- `claude-opus-4-7` was priced at $15/MTok (old Opus 4.1 rate) instead of the correct $5/MTok — a 3x overcharge on all Opus 4.5/4.6/4.7 sessions
- `claude-haiku-4-5` was priced at $0.80/MTok (Haiku 3.5 rate) instead of $1.00/MTok
- Model pricing lookup used substring matching with shorter keys first, causing more-specific entries (e.g. `claude-opus-4-7`) to be shadowed by the generic `claude-opus-4` entry
- `HOST` defaulted to `0.0.0.0` (LAN-visible); changed to `127.0.0.1` for safer out-of-box installs; `HOST=0.0.0.0` documents the opt-in for multi-machine use

### Changed
- All historical session costs automatically recalculated on first startup after the pricing fix (versioned via a `pricing_version` settings key — no manual migration needed)
- Fine-print text (accuracy notice, limits note, methodology, footer disclaimer, section subtitles) increased by 1.5pt and set to full white for legibility
- README pricing table corrected and expanded to include cache write/read columns; multi-machine sync section clarified to state that agent setup is required on each remote machine

---

## [0.5.0] — 2026-05-15

### Security
- CORS restricted to localhost origins only (was previously open to any origin)
- Remote push token comparison made constant-time to resist timing-based inference
- Debug server now off by default; controlled via `FLASK_DEBUG` environment variable
- Temporary browser cookie database copies now created with a secure API (no race condition)
- Incoming push payloads bounded by size (10 MB) and record count

### Fixed
- Extra usage credits and monthly limit were displayed in cents (e.g. $105) rather than dollars ($1.05) — divided by 100 throughout
- `stats/summary` was making a live HTTP call to claude.ai on every page load; now reads plan from the most recent saved snapshot instead
- Month-end projection used a fragile manual day-count calculation; replaced with `calendar.monthrange()`

### Changed
- Removed dead `collector.py` (superseded by `scraper.py`)
- Removed duplicate and unused imports across `sync_agent.py` and `app.py`

---

## [0.4.0] — 2026-05-15

### Added
- Accuracy notice banner explaining that cost estimates improve as more Claude Code sessions accumulate
- Author contact card for AI/healthcare/privacy legal enquiries
- Projected month-end API cost card, with savings vs. plan price highlighted
- Usage Limits table showing current utilization % and reset countdowns for each quota window, with link to Anthropic's May 2026 rate-limit announcement

---

## [0.3.0] — 2026-05-15

### Added
- Automatic plan detection (Pro / Max 5× / Max 20×) from the claude.ai usage API — inferred from the extra-usage monthly credit limit
- Manual plan selector modal shown when auto-detection is unavailable or ambiguous
- Plan badge in the header reflects the active plan; clickable to override
- Footer with MIT license link, credits to prior-art projects, and legal disclaimer
- `/api/plan` GET and POST endpoints; plan selection persisted to a `settings` table in SQLite

---

## [0.2.0] — 2026-05-15

### Added
- Chrome, Brave, Chromium, and Edge cookie support via `browser-cookie3` (handles OS-level cookie encryption on macOS, Linux, and Windows)
- Auth status endpoint now returns the browser name that provided the session
- Firefox profile paths updated for Ubuntu snap and Flatpak installations
- Claude Code JSONL log paths updated for Windows (`%APPDATA%\Claude\projects`) and macOS Xcode assistant path

### Changed
- Priority order for cookie sources: Firefox → Chrome → Brave → Chromium → Edge

---

## [0.1.0] — 2026-05-15

### Added
- Initial release
- Flask dashboard with SQLite backend
- Local JSONL log scanner adapted from [phuryn/claude-usage](https://github.com/phuryn/claude-usage): incremental scanning, streaming deduplication, session aggregation, estimated API cost per turn
- claude.ai usage API integration using Firefox session cookies via `curl_cffi` with Firefox TLS fingerprint impersonation — bypasses Cloudflare without a login window
- Real-time plan usage bars (current session %, 7-day %, extra usage) with reset countdowns
- 30-day historical charts: daily tokens, daily API cost equivalent, model breakdown, top projects
- Plan vs. API cost comparison table (Pro / Max 5× / Max 20×)
- Multi-machine sync: hub exposes a token-authenticated push endpoint; `sync_agent.py` (stdlib only, zero pip installs) runs on remote machines via cron
- Sessions tagged by originating machine; `/api/machines` endpoint lists all sources
- Cross-platform support: macOS, Linux, Windows for both Firefox cookie reading and JSONL log discovery
