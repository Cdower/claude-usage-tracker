#!/usr/bin/env python3
"""
sync_agent.py — Reads local Claude Code JSONL logs and pushes new data to
the hub machine running the claude-usage-tracker Flask app.

Zero external dependencies — stdlib only. Copy this single file to any
machine that runs Claude Code.

Setup:
  1. Copy this file to the remote machine (e.g. ~/claude-usage-tracker/)
  2. Create agent_config.json next to it (see CONFIG below)
  3. Run once manually to verify: python3 sync_agent.py
  4. Add to crontab: */15 * * * * /usr/bin/python3 ~/claude-usage-tracker/sync_agent.py

agent_config.json:
  {
    "hub_url": "https://192.168.1.10:5000",
    "token": "<paste REMOTE_TOKEN from hub .env>",
    "machine_name": "laptop",
    "ca_cert": "ca.pem"
  }

  ca_cert is optional: the path (absolute, or relative to this script) to the
  hub's CA certificate when the hub runs with TLS_MODE=self-signed. Omit it when
  the hub uses a publicly trusted certificate or plain HTTP.

Plan usage (optional): if web_usage.json is next to this script, it is pushed
too. hub/scraper.py --write creates it; this script never reads cookies.
"""

import json
import os
import sys
from collections import Counter, defaultdict

# Most runs find nothing new, so they should cost next to nothing: ssl, socket and
# urllib are imported only where a run needs them, and pathlib not at all.

# ── Config ────────────────────────────────────────────────────────────────────

AGENT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(AGENT_DIR, "agent_config.json")
STATE_PATH = os.path.join(AGENT_DIR, ".agent_state.json")
WEB_USAGE_PATH = os.path.join(AGENT_DIR, "web_usage.json")

# Turns per push. Bounds memory, and keeps a large backlog under the hub's
# limits (10 MB, 5,000 sessions and 50,000 turns per request).
MAX_BATCH = 5_000


def _claude_projects_dirs():
    """Claude Code writes JSONL logs here, across all platforms."""
    home = os.path.expanduser("~")
    dirs = [os.path.join(home, ".claude", "projects")]
    if sys.platform == "darwin":
        # scripts/setup_mac_agent.sh gives the background job access to these two only.
        dirs.append(
            os.path.join(
                home,
                "Library",
                "Developer",
                "Xcode",
                "CodingAssistant",
                "ClaudeAgentConfig",
                "projects",
            )
        )
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            dirs.append(os.path.join(appdata, "Claude", "projects"))
    return dirs


PROJECTS_DIRS = _claude_projects_dirs()

# Pricing per million tokens (input / output / cache read) as of January 2027 — keep identical to hub/scanner.py.
# Cache writes are derived in _estimate_cost: 1.25x input (5-minute) or 2x (1-hour).
# Keys must be ordered most-specific first — matching uses substring search.
MODEL_PRICING = {
    # Fable / Mythos 5.x (cache reads are 0.025x input on 5.1 and 5.2)
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    "claude-mythos-5-2": (8.00, 40.00, 0.20),
    "claude-fable-5-1": (10.00, 50.00, 0.25),
    "claude-mythos-5-1": (10.00, 50.00, 0.25),
    "claude-fable-5": (10.00, 50.00, 1.00),
    "claude-mythos-5": (10.00, 50.00, 1.00),
    # Opus 5.x (cache reads are 0.05x input on 5.5 and 5.6)
    "claude-opus-5-6": (4.00, 20.00, 0.20),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 0.50),
    # Opus 4.5 / 4.6 / 4.7 / 4.8
    "claude-opus-4-8": (5.00, 25.00, 0.50),
    "claude-opus-4-7": (5.00, 25.00, 0.50),
    "claude-opus-4-6": (5.00, 25.00, 0.50),
    "claude-opus-4-5": (5.00, 25.00, 0.50),
    # Opus 4.1 and Opus 4 (retired)
    "claude-opus-4-1": (15.00, 75.00, 1.50),
    "claude-opus-4": (15.00, 75.00, 1.50),
    # Sonnet 5.x (cache reads are 0.05x input on 5.5 and 5.6)
    "claude-sonnet-5-6": (2.00, 10.00, 0.10),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    # Sonnet 4.x
    "claude-sonnet-4": (3.00, 15.00, 0.30),
    # Haiku 5.5, prompts up to 100K tokens (see LONG_PROMPT_PRICING)
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    # Haiku 4.5, then a Haiku 4.x fallback
    "claude-haiku-4-5": (1.00, 5.00, 0.10),
    "claude-haiku-4": (1.00, 5.00, 0.10),
    # Haiku 3.5 (retired)
    "claude-haiku-3-5": (0.80, 4.00, 0.08),
}

# Models that charge more for the whole request once its prompt (input + cache
# reads + cache writes) is over a threshold: (threshold_tokens, rates).
LONG_PROMPT_PRICING = {
    "claude-haiku-5-5": (100_000, (0.50, 2.50, 0.05)),
}

# Used when a model matches nothing above.
DEFAULT_PRICING = (3.00, 15.00, 0.30)

MODEL_PRIORITY = {"fable": 4, "mythos": 4, "opus": 3, "sonnet": 2, "haiku": 1}


def load_config():
    if not os.path.exists(CONFIG_PATH):
        print(f"ERROR: {CONFIG_PATH} not found. Create it with hub_url, token, machine_name.")
        raise SystemExit(1)
    with open(CONFIG_PATH) as f:
        cfg = json.load(f)
    for key in ("hub_url", "token", "machine_name"):
        if not cfg.get(key):
            print(f"ERROR: '{key}' missing from {CONFIG_PATH}")
            raise SystemExit(1)
    if cfg.get("ca_cert"):
        ca = os.path.join(AGENT_DIR, os.path.expanduser(cfg["ca_cert"]))
        if not os.path.isfile(ca):
            print(f"ERROR: ca_cert '{ca}' not found")
            raise SystemExit(1)
        cfg["ca_cert"] = ca
    return cfg


def ssl_context_for(hub_url, ca_cert=None):
    """
    Return the SSL context used to reach the hub, or None for plain HTTP.
    Certificates are always verified: against ca_cert when given (self-signed
    hub), otherwise against the system trust store.
    """
    from urllib.parse import urlparse

    parsed = urlparse(hub_url)
    if parsed.scheme == "https":
        import ssl

        return ssl.create_default_context(cafile=ca_cert)
    if parsed.scheme != "http":
        print(f"ERROR: hub_url must start with http:// or https:// (got '{hub_url}')")
        raise SystemExit(1)
    if ca_cert:
        print("ERROR: ca_cert is set but hub_url uses http:// — change it to https://")
        raise SystemExit(1)
    if parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        print("WARNING: hub_url uses plain HTTP; the token and usage data are sent unencrypted.")
    return None


def hub_error(hub_url):
    """Return why the hub can't be reached, or None if it accepts connections."""
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(hub_url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        socket.create_connection((parsed.hostname, port), timeout=5).close()
    except OSError as e:
        return e
    return None


def load_state():
    """
    Return {"processed": ..., "web_usage_pushed": fetched_at of the last plan usage sent}.
    "processed" is {filepath: {"mtime": float, "offset": int}}: how far each log was
    pushed. "mtime" is missing while a log is only partly pushed. Entries written by older
    agents have "lines" instead of "offset"; once such a log changes it is read
    again from the start, and the hub ignores the turns it already has.
    """
    try:
        with open(STATE_PATH) as f:
            state = json.load(f)
            return {
                "processed": state["processed"],
                "web_usage_pushed": state.get("web_usage_pushed"),
            }
    except FileNotFoundError:
        return {"processed": {}}
    except (ValueError, KeyError, TypeError) as e:
        print(f"WARNING: {STATE_PATH} is unreadable ({e}); sending everything again.")
        return {"processed": {}}


def save_state(state):
    # Replace the file in one step, so an interrupted run can't leave half of it.
    tmp = f"{STATE_PATH}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, separators=(",", ":"))
    os.replace(tmp, STATE_PATH)


def find_logs():
    """Return {filepath: mtime} for every JSONL log under PROJECTS_DIRS."""
    logs = {}
    pending = list(PROJECTS_DIRS)
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.startswith(".") or entry.name == "tool-results":
                        continue  # tool-results holds saved command output, never logs
                    if entry.name.endswith(".jsonl"):
                        try:
                            logs[entry.path] = os.path.getmtime(entry.path)
                        except OSError:
                            pass  # deleted since it was listed
                    elif entry.is_dir():
                        pending.append(entry.path)
        except FileNotFoundError:
            pass  # not every directory exists on every machine
        except OSError as e:
            print(f"  Warning: cannot list {directory}: {e}")
    return logs


# ── JSONL parsing (mirrors hub/scanner.py, stdlib only) ───────────────────────────


def _model_priority(model):
    if not model:
        return 0
    m = model.lower()
    for kw, p in MODEL_PRIORITY.items():
        if kw in m:
            return p
    return 0


def _model_rates(model, prompt_tokens=0):
    """Return (input, output, cache read) $/Mtok for a model and prompt size."""
    m = (model or "").lower()
    for key, rates in MODEL_PRICING.items():
        if key in m:
            threshold, long_rates = LONG_PROMPT_PRICING.get(key, (None, None))
            if threshold is not None and prompt_tokens > threshold:
                return long_rates
            return rates
    return DEFAULT_PRICING


def _cache_1h_tokens(usage):
    """Return how many cache-write tokens went to the 1-hour cache, or None if the log doesn't say."""
    if not usage.get("cache_creation_input_tokens"):
        return 0
    split = usage.get("cache_creation")
    if not isinstance(split, dict) or "ephemeral_1h_input_tokens" not in split:
        return None
    return split["ephemeral_1h_input_tokens"] or 0


def _estimate_cost(model, inp, out, cache_read, cache_creation, cache_creation_1h=None):
    input_rate, output_rate, cache_read_rate = _model_rates(
        model, inp + cache_read + cache_creation
    )
    # cache_creation_1h is None when the split is unknown; those writes get the 5-minute rate.
    one_hour = min(cache_creation_1h or 0, cache_creation)
    return (
        (inp / 1_000_000) * input_rate
        + (out / 1_000_000) * output_rate
        + (cache_read / 1_000_000) * cache_read_rate
        + ((cache_creation - one_hour) / 1_000_000) * (input_rate * 1.25)
        + (one_hour / 1_000_000) * (input_rate * 2)
    )


def _project_name(cwd):
    if not cwd:
        return "unknown"
    parts = cwd.replace("\\", "/").rstrip("/").split("/")
    return "/".join(parts[-2:]) if len(parts) >= 2 else parts[-1] or "unknown"


def parse_jsonl(filepath, offset=0, max_turns=MAX_BATCH):
    """
    Parse a JSONL log from a byte offset, stopping after max_turns turns.
    Returns (session_metas, turns, new_offset, reached_end).
    """
    seen_messages = {}
    turns_no_id = []
    session_meta = {}
    reached_end = True

    with open(filepath, "rb") as f:
        if offset:
            # Start over if the log was rewritten: the offset must follow a newline.
            f.seek(offset - 1)
            if f.read(1) != b"\n":
                f.seek(0)
                offset = 0

        for line in f:
            if not line.endswith(b"\n"):
                break  # still being written; read it next time

            # Most bytes are in other record types, so skip those without decoding them.
            # Quotes inside JSON strings are escaped, so text can't match by accident.
            record = None
            if b'"assistant"' in line or b'"user"' in line:
                try:
                    record = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    pass
            if not isinstance(record, dict):
                record = {}

            rtype = record.get("type")
            msg = (record.get("message") or {}) if rtype == "assistant" else {}
            if (
                len(seen_messages) + len(turns_no_id) >= max_turns
                and msg
                and msg.get("id") not in seen_messages
            ):
                reached_end = False
                break

            offset += len(line)
            if rtype not in ("assistant", "user"):
                continue

            session_id = record.get("sessionId")
            if not session_id:
                continue

            timestamp = record.get("timestamp") or ""
            cwd = record.get("cwd", "")

            if session_id not in session_meta:
                session_meta[session_id] = {
                    "session_id": session_id,
                    "project_name": _project_name(cwd),
                    "first_timestamp": timestamp,
                    "last_timestamp": timestamp,
                    "git_branch": record.get("gitBranch", ""),
                    "model": None,
                }
            else:
                m = session_meta[session_id]
                if timestamp:
                    if not m["first_timestamp"] or timestamp < m["first_timestamp"]:
                        m["first_timestamp"] = timestamp
                    if not m["last_timestamp"] or timestamp > m["last_timestamp"]:
                        m["last_timestamp"] = timestamp

            if rtype == "assistant":
                usage = msg.get("usage") or {}
                model = msg.get("model", "")
                msg_id = msg.get("id", "")

                inp = usage.get("input_tokens", 0) or 0
                out = usage.get("output_tokens", 0) or 0
                cr = usage.get("cache_read_input_tokens", 0) or 0
                cc = usage.get("cache_creation_input_tokens", 0) or 0
                cc1h = _cache_1h_tokens(usage)

                if inp + out + cr + cc == 0:
                    continue

                tool_name = None
                for item in msg.get("content") or []:
                    if isinstance(item, dict) and item.get("type") == "tool_use":
                        tool_name = item.get("name")
                        break

                if model:
                    session_meta[session_id]["model"] = model

                turn = {
                    "session_id": session_id,
                    "timestamp": timestamp,
                    "model": model,
                    "input_tokens": inp,
                    "output_tokens": out,
                    "cache_read_tokens": cr,
                    "cache_creation_tokens": cc,
                    "cache_creation_1h_tokens": cc1h,
                    "tool_name": tool_name,
                    "cwd": cwd,
                    "message_id": msg_id,
                    "estimated_api_cost": _estimate_cost(model, inp, out, cr, cc, cc1h),
                }
                if msg_id:
                    seen_messages[msg_id] = turn
                else:
                    turns_no_id.append(turn)

    turns = turns_no_id + list(seen_messages.values())
    return list(session_meta.values()), turns, offset, reached_end


def aggregate(session_metas, turns):
    stats = defaultdict(
        lambda: {
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_cache_read": 0,
            "total_cache_creation": 0,
            "turn_count": 0,
            "estimated_api_cost": 0.0,
        }
    )
    model_counts = defaultdict(Counter)

    for t in turns:
        s = stats[t["session_id"]]
        s["total_input_tokens"] += t["input_tokens"]
        s["total_output_tokens"] += t["output_tokens"]
        s["total_cache_read"] += t["cache_read_tokens"]
        s["total_cache_creation"] += t["cache_creation_tokens"]
        s["turn_count"] += 1
        s["estimated_api_cost"] += t["estimated_api_cost"]
        if t["model"]:
            model_counts[t["session_id"]][t["model"]] += 1

    models = {sid: counts.most_common(1)[0][0] for sid, counts in model_counts.items()}
    return [
        {**meta, **stats[meta["session_id"]], "model": models.get(meta["session_id"])}
        for meta in session_metas
    ]


# ── Push to hub ───────────────────────────────────────────────────────────────


def post(hub_url, path, token, body, ssl_context=None):
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        f"{hub_url.rstrip('/')}{path}",
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30, context=ssl_context) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        raise RuntimeError(f"HTTP {e.code}: {body}")


def push(hub_url, token, machine_name, sessions, turns, ssl_context=None):
    return post(
        hub_url,
        "/api/remote/push",
        token,
        {
            "machine": machine_name,
            "sessions": sessions,
            "turns": turns,
        },
        ssl_context,
    )


def new_web_usage(state):
    """Return the plan usage saved in web_usage.json, or None if there is none to send."""
    try:
        with open(WEB_USAGE_PATH, encoding="utf-8") as f:
            snapshot = json.load(f)
        return snapshot if snapshot["fetched_at"] != state.get("web_usage_pushed") else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"WARNING: {WEB_USAGE_PATH} is unreadable: {e}")
        return None


def push_web_usage(cfg, state, snapshot, ssl_context=None):
    """
    Push plan usage, once per fetch. Call it before any log is read: it saves the
    state, which must not say yet that those logs were sent.
    """
    try:
        post(
            cfg["hub_url"],
            "/api/remote/web-usage",
            cfg["token"],
            {**snapshot, "machine": cfg["machine_name"]},
            ssl_context,
        )
    except Exception as e:
        print(f"✗ Plan usage not pushed: {e}")
        return
    state["web_usage_pushed"] = snapshot["fetched_at"]
    save_state(state)
    if snapshot.get("error"):
        print(f"✓ Told the hub that the plan usage fetch failed: {snapshot['error']}")
    else:
        print(f"✓ Pushed plan usage fetched at {snapshot['fetched_at']}")


# ── Main ─────────────────────────────────────────────────────────────────────


def merge_sessions(all_sessions, sessions):
    """Add one log's sessions to all_sessions ({session_id: session})."""
    for s in sessions:
        existing = all_sessions.setdefault(s["session_id"], s)
        if existing is s:
            continue
        for key in (
            "total_input_tokens",
            "total_output_tokens",
            "total_cache_read",
            "total_cache_creation",
            "turn_count",
            "estimated_api_cost",
        ):
            existing[key] += s[key]
        existing["last_timestamp"] = max(existing["last_timestamp"], s["last_timestamp"])
        if _model_priority(s["model"]) > _model_priority(existing["model"]):
            existing["model"] = s["model"]


def main():
    os.umask(0o077)  # the state file names every project
    cfg = load_config()
    state = load_state()
    processed = state["processed"]

    web_usage = new_web_usage(state)
    logs = find_logs()
    if not logs and not web_usage:
        print(f"No JSONL files found in: {', '.join(PROJECTS_DIRS)}")
        return
    changed = sorted(f for f, mtime in logs.items() if processed.get(f, {}).get("mtime") != mtime)
    if not changed and not web_usage:
        print("Nothing new to push.")
        return

    # Check the hub before reading any log: a laptop away from home would
    # otherwise parse the same growing backlog on every run.
    hub_url = cfg["hub_url"]
    ssl_context = ssl_context_for(hub_url, cfg.get("ca_cert"))
    error = hub_error(hub_url)
    if error:
        print(f"✗ Hub not reachable, will retry on the next run: {error}")
        return

    if web_usage:
        push_web_usage(cfg, state, web_usage, ssl_context)
        if not changed:
            return

    # Forget logs that Claude Code has deleted.
    state["processed"] = processed = {f: p for f, p in processed.items() if f in logs}
    sessions, turns, progress = {}, [], {}
    pushed = False

    def send():
        nonlocal pushed
        if sessions:
            print(f"Pushing {len(sessions)} sessions, {len(turns)} turns → {hub_url} ...")
            result = push(
                hub_url,
                cfg["token"],
                cfg["machine_name"],
                list(sessions.values()),
                turns,
                ssl_context,
            )
            print(f"✓ {result}")
            pushed = True
        processed.update(progress)
        save_state(state)
        sessions.clear()
        turns.clear()
        progress.clear()

    try:
        for filepath in changed:
            offset, reached_end = processed.get(filepath, {}).get("offset", 0), False
            while not reached_end:
                try:
                    metas, new_turns, offset, reached_end = parse_jsonl(
                        filepath, offset, MAX_BATCH - len(turns)
                    )
                except Exception as e:
                    print(f"  Warning reading {filepath}: {e}")
                    break  # skip this log only; it is retried on the next run
                merge_sessions(sessions, aggregate(metas, new_turns))
                turns.extend(new_turns)
                progress[filepath] = {"offset": offset}
                if reached_end:
                    progress[filepath]["mtime"] = logs[filepath]
                if max(len(turns), len(sessions)) >= MAX_BATCH:
                    send()
        send()
        if not pushed:
            # Claude Code also writes lines that aren't usage. Say so: an empty log looks like a
            # crash, and scripts/setup_mac_agent.sh waits for a line.
            print("Nothing new to push.")
    except Exception as e:
        # Batches already accepted are saved; the rest is retried on the next run.
        print(f"✗ Push failed: {e}")


if __name__ == "__main__":
    main()
