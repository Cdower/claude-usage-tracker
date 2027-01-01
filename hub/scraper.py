"""
Fetches claude.ai usage data via its internal API, using cookies borrowed
from the user's local browser. Supports Firefox, Chrome, Brave, and Edge
on macOS, Linux, and Windows. No login window, no headless browser.

Runs inside the hub, and also on its own on an agent machine whose browser is
signed in when the hub's is not: `scraper.py --write FILE` saves the plan usage
for sync_agent.py to push. It must keep working as a single copied file.
"""

import json
import math
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from curl_cffi import requests as cffi_requests

# Same file as scanner.DB_PATH: usage.db in the repository root.
DB_PATH = Path(__file__).parent.parent / "usage.db"
SESSION_COOKIE_NAMES = {"sessionKey", "sessionKeyLC", "__Secure-next-auth.session-token"}

# Browsers tried via browser-cookie3, in priority order.
# Firefox is handled separately (direct SQLite read — no extra deps needed).
CHROMIUM_BROWSERS = ["chrome", "brave", "chromium", "edge"]


# ── Firefox (direct SQLite read) ──────────────────────────────────────────────


def _firefox_profiles_dirs():
    if sys.platform == "darwin":
        return [Path.home() / "Library" / "Application Support" / "Firefox" / "Profiles"]
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "")
        return [Path(appdata) / "Mozilla" / "Firefox" / "Profiles"] if appdata else []
    return [
        Path.home() / ".mozilla" / "firefox",
        Path.home() / "snap" / "firefox" / "common" / ".mozilla" / "firefox",
        Path.home() / ".var" / "app" / "org.mozilla.firefox" / ".mozilla" / "firefox",
    ]


def _query_cookie_db_copy(db, sql):
    """
    Run a read-only query against a private copy of a Firefox cookie DB.

    Firefox holds a lock on cookies.sqlite while running, so we query a copy.
    The copy contains every cookie in the profile, so it lives in a private
    (0700) temp directory that is always removed — even if the copy or the
    query fails partway through.
    """
    with tempfile.TemporaryDirectory(prefix="cut-cookies-") as tmpdir:
        tmp = os.path.join(tmpdir, "cookies.sqlite")
        shutil.copy2(db, tmp)
        conn = sqlite3.connect(tmp)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()


def _find_firefox_cookie_db():
    best, best_hits = None, 0
    for profiles_dir in _firefox_profiles_dirs():
        if not profiles_dir.exists():
            continue
        try:
            entries = list(profiles_dir.iterdir())
        except PermissionError:
            continue
        for profile_dir in entries:
            db = profile_dir / "cookies.sqlite"
            if not db.exists():
                continue
            try:
                names = {
                    r[0]
                    for r in _query_cookie_db_copy(
                        db, "SELECT name FROM moz_cookies WHERE host LIKE '%claude.ai'"
                    )
                }
                hits = len(names & SESSION_COOKIE_NAMES)
                if hits > best_hits:
                    best_hits, best = hits, db
            except Exception:
                continue
    return best


def _load_firefox_cookies():
    db = _find_firefox_cookie_db()
    if not db:
        return {}
    try:
        rows = _query_cookie_db_copy(
            db, "SELECT name, value FROM moz_cookies WHERE host LIKE '%claude.ai'"
        )
    except Exception:
        return {}
    return {name: value for name, value in rows}


# ── Chromium-family (Chrome, Brave, Edge) via browser-cookie3 ─────────────────


def _load_chromium_cookies(browser_name):
    """Return {name: value} for claude.ai cookies from a Chromium-based browser."""
    try:
        import browser_cookie3

        fn = getattr(browser_cookie3, browser_name, None)
        if fn is None:
            return {}
        jar = fn(domain_name="claude.ai")
        return {c.name: c.value for c in jar}
    except Exception:
        return {}


# ── Unified cookie loader ─────────────────────────────────────────────────────


def _best_cookies():
    """
    Try each supported browser in order and return (cookies_dict, browser_name)
    for the first one that has a live claude.ai session.

    Order: Firefox → Chrome → Brave → Chromium → Edge
    """
    # Firefox first — direct SQLite, no decryption needed
    ff = _load_firefox_cookies()
    if set(ff) & SESSION_COOKIE_NAMES:
        return ff, "firefox"

    # Chromium-family browsers via browser-cookie3
    for browser in CHROMIUM_BROWSERS:
        cookies = _load_chromium_cookies(browser)
        if set(cookies) & SESSION_COOKIE_NAMES:
            return cookies, browser

    return {}, None


def is_authenticated():
    _, browser = _best_cookies()
    return browser is not None


def auth_browser():
    """Return the name of the browser providing the session, or None."""
    _, browser = _best_cookies()
    return browser


def _session():
    cookies, _ = _best_cookies()
    # Impersonate Firefox for TLS fingerprinting regardless of source browser —
    # curl_cffi doesn't have a Chrome profile that passes Cloudflare, and
    # Firefox impersonation works fine for all cookie sources.
    s = cffi_requests.Session(impersonate="firefox133")
    s.cookies.update(cookies)
    return s


def _get_org_uuid(session):
    r = session.get("https://claude.ai/api/organizations", timeout=10)
    r.raise_for_status()
    orgs = r.json()
    if not orgs:
        raise ValueError("No organizations found")
    # Use first org that has an active subscription
    return orgs[0]["uuid"]


def detect_plan(usage_data):
    """
    Infer Pro / Max5 / Max20 from the usage API response.

    The extra_usage.monthly_limit field is denominated in cents:
      2000  cents = $20  → Pro
      10000 cents = $100 → Max5
      20000 cents = $200 → Max20

    Both Pro and Max plans may have extra_usage enabled, so we cannot use
    its presence alone — we must check the monthly_limit value.

    Returns "Pro", "Max5", "Max20", or None if the value is unrecognised.
    """
    extra = usage_data.get("extra_usage")
    if not extra:
        return None
    limit = extra.get("monthly_limit") or 0
    if limit <= 2000:  # $20 → Pro
        return "Pro"
    if limit <= 10000:  # $100 → Max5
        return "Max5"
    if limit <= 20000:  # $200 → Max20
        return "Max20"
    return None  # Unknown — fall back to user selection


def fetch_usage():
    """
    Returns dict with utilization percentages and reset times from claude.ai API.
    Includes 'detected_plan' key with the inferred plan name.
    """
    if not is_authenticated():
        return {
            "authenticated": False,
            "error": "no claude.ai session found in Firefox, Chrome, Brave, Chromium "
            f"or Edge on {socket.gethostname()}",
        }

    try:
        session = _session()
        org_uuid = _get_org_uuid(session)
        r = session.get(f"https://claude.ai/api/organizations/{org_uuid}/usage", timeout=10)
        r.raise_for_status()
        data = r.json()
        return {
            "authenticated": True,
            "org_uuid": org_uuid,
            "detected_plan": detect_plan(data),
            **data,
        }
    except Exception as e:
        # HTTP/2 responses have no reason phrase: "HTTP Error 403: ".
        return {"authenticated": False, "error": str(e).strip(" :") or type(e).__name__}


USAGE_LABELS = {
    "five_hour": "Current session",
    "seven_day": "All models (7-day)",
    "seven_day_sonnet": "Sonnet only",
    "seven_day_opus": "Opus only",
    "seven_day_oauth_apps": "OAuth apps",
}


def _number(value):
    """Return value as a finite float (None counts as 0); raise ValueError otherwise."""
    try:
        number = float(value or 0)
    except TypeError as e:
        raise ValueError(f"expected a number, got {type(value).__name__}") from e
    if not math.isfinite(number):
        raise ValueError("expected a finite number")
    return number


def plan_usage_fields(usage_data):
    """
    Keep only what a snapshot is built from: percentages, reset times and
    extra-usage amounts. Drops everything that identifies the account, and
    raises ValueError on malformed values, because the hub also runs this on
    what agents push.
    """
    fields = {}
    for key in USAGE_LABELS:
        val = usage_data.get(key)
        if isinstance(val, dict) and val.get("utilization") is not None:
            resets_at = val.get("resets_at")
            fields[key] = {
                "utilization": _number(val["utilization"]),
                "resets_at": resets_at if isinstance(resets_at, str) else None,
            }
    extra = usage_data.get("extra_usage")
    if isinstance(extra, dict) and extra.get("utilization") is not None:
        fields["extra_usage"] = {
            key: _number(extra.get(key)) for key in ("utilization", "used_credits", "monthly_limit")
        }
    return fields


def save_snapshot(usage_data, fetched_at=None, machine=None):
    """
    Persist a usage snapshot to SQLite. An agent's snapshot carries the machine
    that fetched it and when; the hub's own has machine NULL and is from now.
    """
    usage = plan_usage_fields(usage_data)
    bars = []
    for key, label in USAGE_LABELS.items():
        val = usage.get(key)
        if val:
            bars.append(
                {
                    "label": label,
                    "percentage": round(val["utilization"], 1),
                    "resets_at": val["resets_at"],
                    "resetInfo": _fmt_reset(val["resets_at"]),
                }
            )

    extra = usage.get("extra_usage")
    credit_balance = None
    if extra:
        # monthly_limit and used_credits are in cents (e.g. 2000 = $20.00)
        used_usd = extra["used_credits"] / 100
        limit_usd = extra["monthly_limit"] / 100
        bars.append(
            {
                "label": "Extra usage",
                "percentage": round(extra["utilization"], 1),
                "resetInfo": f"${used_usd:.2f} of ${limit_usd:.2f} used",
            }
        )
        if limit_usd > 0:
            credit_balance = round(limit_usd - used_usd, 2)

    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        INSERT INTO web_usage_snapshots
            (timestamp, plan, email, bars_json, reset_date, credit_balance, machine)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """,
        (
            # Stored in the hub's local time, without an offset.
            (fetched_at or datetime.now(timezone.utc))
            .astimezone()
            .replace(tzinfo=None)
            .isoformat(),
            None,
            None,
            json.dumps(bars),
            None,
            credit_balance,
            machine,
        ),
    )
    conn.commit()
    conn.close()
    return bars


def _fmt_reset(iso_str):
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        delta = dt - now
        hours = int(delta.total_seconds() // 3600)
        mins = int((delta.total_seconds() % 3600) // 60)
        if delta.total_seconds() < 0:
            return "Has reset since this was fetched"
        if hours >= 24:
            return f"Resets in {hours // 24}d {hours % 24}h"
        return f"Resets in {hours}h {mins}m"
    except Exception:
        return ""


def collect():
    usage = fetch_usage()
    if not usage.get("authenticated"):
        return usage
    bars = save_snapshot(usage)
    return {**usage, "bars_summary": bars}


def write_snapshot(path):
    """
    Fetch plan usage and write it to path for sync_agent.py to push. A failed
    fetch is written too, so the hub can show why. Returns the error, or None.
    """
    usage = fetch_usage()
    snapshot = {"fetched_at": datetime.now(timezone.utc).isoformat()}
    if usage.get("authenticated"):
        snapshot["usage"] = plan_usage_fields(usage)
    else:
        snapshot["error"] = usage["error"]

    # Replace in one step, so the agent never reads half a file.
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, indent=2)
    os.replace(tmp, path)
    return snapshot.get("error")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--write":
        failure = write_snapshot(sys.argv[2])
        now = datetime.now().isoformat(timespec="seconds")
        print(f"{now} ERROR: {failure}" if failure else f"{now} plan usage saved")
        raise SystemExit(1 if failure else 0)
    if len(sys.argv) > 1:
        raise SystemExit("usage: scraper.py [--write FILE]")
    print(json.dumps(collect(), indent=2))
