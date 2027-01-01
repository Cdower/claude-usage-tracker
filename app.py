import calendar
import hmac
import json
import os
import sqlite3
from datetime import datetime, timezone
from functools import wraps
from typing import Any

from flask import Flask, jsonify, render_template, request
from flask_cors import CORS

from hub.hub_tls import TLSConfigError, server_ssl_context, tls_mode
from hub.scanner import DB_PATH, _estimate_cost, fill_cache_split, get_db, init_db, scan
from hub.scraper import (
    _fmt_reset,
    auth_browser,
    collect,
    fetch_usage,
    is_authenticated,
    save_snapshot,
)

app = Flask(__name__)

try:
    _SCHEME = "http" if tls_mode() == "off" else "https"
except TLSConfigError as e:
    raise SystemExit(f"TLS configuration error: {e}")
_PORT = int(os.environ.get("PORT", "5000"))
CORS(app, origins=[f"{_SCHEME}://localhost:{_PORT}", f"{_SCHEME}://127.0.0.1:{_PORT}"])

REMOTE_TOKEN = os.environ.get("REMOTE_TOKEN", "")


def _db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


@app.before_request
def ensure_db():
    conn = get_db()
    init_db(conn)
    conn.close()


def _get_setting(key, default=None):
    conn = _db()
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def _set_setting(key, value):
    conn = _db()
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))
    conn.commit()
    conn.close()


# ── Plan ─────────────────────────────────────────────────────────────────────

PLAN_DETAILS: dict[str, dict[str, Any]] = {
    "Pro": {"monthly_usd": 20, "label": "Pro"},
    "Max5": {"monthly_usd": 100, "label": "Max (5×)"},
    "Max20": {"monthly_usd": 200, "label": "Max (20×)"},
}


@app.get("/api/plan")
def get_plan():
    """Return the current plan: API-detected if available, else user-selected."""
    usage = fetch_usage() if is_authenticated() else {}
    detected = usage.get("detected_plan")  # from API
    selected = _get_setting("selected_plan")  # user override

    plan = detected or selected
    return jsonify(
        {
            "plan": plan,
            "detected": detected,
            "selected": selected,
            "details": PLAN_DETAILS.get(plan),
            "options": PLAN_DETAILS,
        }
    )


@app.post("/api/plan")
def set_plan():
    """User explicitly sets their plan (used when auto-detection is unavailable)."""
    body = request.get_json(force=True)
    plan = body.get("plan")
    if plan not in PLAN_DETAILS:
        return jsonify({"error": f"Unknown plan '{plan}'. Choose from: {list(PLAN_DETAILS)}"}), 400
    _set_setting("selected_plan", plan)
    return jsonify({"plan": plan, "details": PLAN_DETAILS[plan]})


# ── Billing start date ────────────────────────────────────────────────────────


@app.get("/api/settings/billing-start-date")
def get_billing_start_date():
    return jsonify({"billing_start_date": _get_setting("billing_start_date")})


@app.post("/api/settings/billing-start-date")
def set_billing_start_date():
    body = request.get_json(force=True)
    raw = (body.get("date") or "").strip()
    try:
        datetime.strptime(raw, "%Y-%m-%d")
    except ValueError:
        return jsonify({"error": "invalid date, expected YYYY-MM-DD"}), 400
    _set_setting("billing_start_date", raw)
    return jsonify({"ok": True, "billing_start_date": raw})


# ── Auth helpers ─────────────────────────────────────────────────────────────


def require_token(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not REMOTE_TOKEN:
            return jsonify({"error": "REMOTE_TOKEN not set on hub"}), 500
        auth = request.headers.get("Authorization", "")
        if not hmac.compare_digest(auth, f"Bearer {REMOTE_TOKEN}"):
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)

    return decorated


# ── Auth ──────────────────────────────────────────────────────────────────────


@app.get("/api/auth/status")
def auth_status():
    browser = auth_browser()
    return jsonify(
        {
            "authenticated": browser is not None,
            "browser": browser,
            "remote": _remote_web_usage(),
        }
    )


# ── Sync ──────────────────────────────────────────────────────────────────────


@app.post("/api/sync")
def sync():
    # When the claude.ai fetch fails, web["error"] says why; the dashboard shows it.
    return jsonify({"local": scan(), "web": collect(), "remote": _remote_web_usage()})


# ── Local JSONL stats ─────────────────────────────────────────────────────────


@app.get("/api/stats/summary")
def stats_summary():
    conn = _db()

    # All-time totals
    totals = conn.execute("""
        SELECT
            SUM(total_input_tokens)  AS input_tokens,
            SUM(total_output_tokens) AS output_tokens,
            SUM(total_cache_read)    AS cache_read,
            SUM(total_cache_creation) AS cache_creation,
            SUM(estimated_api_cost)  AS api_cost,
            COUNT(*)                 AS sessions
        FROM sessions
    """).fetchone()

    # This month
    month_start = datetime.now().replace(day=1, hour=0, minute=0, second=0).isoformat()
    monthly = conn.execute(
        """
        SELECT
            SUM(total_input_tokens + total_output_tokens + total_cache_read + total_cache_creation) AS tokens,
            SUM(estimated_api_cost) AS api_cost,
            COUNT(*) AS sessions
        FROM sessions WHERE first_timestamp >= ?
    """,
        (month_start,),
    ).fetchone()

    # Rolling 30-day projection based on recent daily usage rate.
    # Use the last 14 days (or however many have data) to compute average
    # daily API cost, then project forward 30 days. This is subscription-
    # cycle-agnostic and reflects the user's actual current pace.
    recent = conn.execute("""
        SELECT
            SUM(estimated_api_cost) AS cost,
            COUNT(DISTINCT substr(first_timestamp, 1, 10)) AS days_with_data,
            MIN(substr(first_timestamp, 1, 10)) AS earliest_day
        FROM sessions
        WHERE first_timestamp >= date('now', '-14 days')
    """).fetchone()

    recent_cost = (recent["cost"] or 0) if recent else 0
    days_with_data = (recent["days_with_data"] or 0) if recent else 0

    # Use actual days in the window, not just days with sessions, so idle days
    # correctly pull the average down.
    window_days = 14
    daily_rate = recent_cost / window_days if window_days > 0 else 0
    projected_30d = daily_rate * 30

    # Use last saved web-usage snapshot for plan — avoids a live HTTP call per page load
    plan_data = _get_setting("selected_plan")
    snap = conn.execute(
        "SELECT plan FROM web_usage_snapshots ORDER BY timestamp DESC LIMIT 1"
    ).fetchone()
    detected_plan = snap["plan"] if snap else None
    active_plan = detected_plan or plan_data

    # Savings vs each plan over 30 days
    plan_comparisons = {
        name: {
            "monthly_usd": p["monthly_usd"],
            "label": p["label"],
            "savings_30d": round(p["monthly_usd"] - projected_30d, 2),
            "api_is_cheaper": projected_30d < p["monthly_usd"],
        }
        for name, p in PLAN_DETAILS.items()
    }

    conn.close()
    return jsonify(
        {
            "allTime": dict(totals) if totals else {},
            "thisMonth": dict(monthly) if monthly else {},
            "projected": {
                "daily_rate": round(daily_rate, 4),
                "projected_30d_api_cost": round(projected_30d, 2),
                "window_days": window_days,
                "days_with_data": days_with_data,
                "active_plan": active_plan,
                "plan_comparisons": plan_comparisons,
            },
        }
    )


@app.get("/api/stats/daily")
def stats_daily():
    """Daily token + cost totals for the past 30 days."""
    conn = _db()
    rows = conn.execute("""
        SELECT
            substr(first_timestamp, 1, 10) AS date,
            SUM(total_input_tokens + total_output_tokens + total_cache_read + total_cache_creation) AS tokens,
            SUM(estimated_api_cost) AS api_cost,
            COUNT(*) AS sessions
        FROM sessions
        WHERE first_timestamp >= date('now', '-30 days')
        GROUP BY date
        ORDER BY date
    """).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.get("/api/stats/models")
def stats_models():
    conn = _db()
    rows = conn.execute("""
        SELECT
            model,
            SUM(total_input_tokens + total_output_tokens) AS tokens,
            SUM(estimated_api_cost) AS api_cost,
            COUNT(*) AS sessions
        FROM sessions
        WHERE model IS NOT NULL
        GROUP BY model
        ORDER BY tokens DESC
    """).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.get("/api/stats/projects")
def stats_projects():
    conn = _db()
    rows = conn.execute("""
        SELECT
            project_name,
            SUM(total_input_tokens + total_output_tokens) AS tokens,
            SUM(estimated_api_cost) AS api_cost,
            COUNT(*) AS sessions
        FROM sessions
        GROUP BY project_name
        ORDER BY tokens DESC
        LIMIT 20
    """).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


# ── Web usage (scraped from claude.ai) ───────────────────────────────────────


def _remote_web_usage():
    """The last plan usage report from an agent, {machine, fetched_at, error}, or None."""
    raw = _get_setting("remote_web_usage")
    return json.loads(raw) if raw else None


@app.get("/api/web-usage/latest")
def web_usage_latest():
    conn = _db()
    row = conn.execute("""
        SELECT * FROM web_usage_snapshots ORDER BY timestamp DESC LIMIT 1
    """).fetchone()
    conn.close()
    if not row:
        # Normal until the first successful claude.ai fetch, so not an error.
        return jsonify({"timestamp": None, "bars": []})
    data = dict(row)
    data["bars"] = json.loads(data["bars_json"] or "[]")
    del data["bars_json"]
    for bar in data["bars"]:
        # Count down from now, not from when the snapshot was taken.
        if bar.get("resets_at"):
            bar["resetInfo"] = _fmt_reset(bar["resets_at"])
    # timestamp has no offset; browsers in another time zone need one.
    data["fetched_at"] = datetime.fromisoformat(data["timestamp"]).astimezone().isoformat()
    return jsonify(data)


@app.get("/api/web-usage/history")
def web_usage_history():
    conn = _db()
    rows = conn.execute("""
        SELECT timestamp, plan, bars_json, reset_date, credit_balance
        FROM web_usage_snapshots
        ORDER BY timestamp DESC LIMIT 60
    """).fetchall()
    conn.close()
    result = []
    for r in rows:
        d = dict(r)
        d["bars"] = json.loads(d["bars_json"] or "[]")
        del d["bars_json"]
        result.append(d)
    return jsonify(result)


# ── Plan comparison ───────────────────────────────────────────────────────────


@app.get("/api/plan-comparison")
def plan_comparison():
    """Compare what user actually paid vs. what API would cost at their usage."""
    conn = _db()
    monthly = conn.execute("""
        SELECT SUM(estimated_api_cost) AS api_cost
        FROM sessions
        WHERE first_timestamp >= date('now', 'start of month')
    """).fetchone()
    conn.close()

    api_cost = monthly["api_cost"] or 0

    return jsonify(
        {
            "this_month_api_equivalent": round(api_cost, 4),
            "plans": {
                name: {
                    "monthly_usd": plan["monthly_usd"],
                    "label": plan["label"],
                    "savings_vs_api": round(api_cost - plan["monthly_usd"], 2),
                    "api_is_cheaper": api_cost < plan["monthly_usd"],
                }
                for name, plan in PLAN_DETAILS.items()
            },
        }
    )


# ── Billing periods ───────────────────────────────────────────────────────────


def _add_months(d, n):
    """Return date d advanced by n calendar months, clamping to last day of month."""
    month = d.month - 1 + n
    year = d.year + month // 12
    month = month % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return d.replace(year=year, month=month, day=day)


@app.get("/api/stats/billing-periods")
def billing_periods():
    raw = _get_setting("billing_start_date")
    if not raw:
        return jsonify([])

    try:
        start = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return jsonify([])

    today = datetime.now().date()
    conn = _db()

    snap = conn.execute(
        "SELECT plan FROM web_usage_snapshots ORDER BY timestamp DESC LIMIT 1"
    ).fetchone()
    selected = _get_setting("selected_plan")
    active_plan = (snap["plan"] if snap else None) or selected
    plan_cost = PLAN_DETAILS.get(active_plan, {}).get("monthly_usd")

    def query_period(date_from, date_to):
        if date_from is None and date_to is None:
            row = conn.execute("""
                SELECT SUM(total_input_tokens + total_output_tokens +
                           total_cache_read + total_cache_creation) AS tokens,
                       SUM(estimated_api_cost) AS api_cost,
                       COUNT(*) AS sessions
                FROM sessions
            """).fetchone()
        elif date_from is None:
            row = conn.execute(
                """
                SELECT SUM(total_input_tokens + total_output_tokens +
                           total_cache_read + total_cache_creation) AS tokens,
                       SUM(estimated_api_cost) AS api_cost,
                       COUNT(*) AS sessions
                FROM sessions WHERE first_timestamp < ?
            """,
                (date_to.isoformat(),),
            ).fetchone()
        elif date_to is None:
            row = conn.execute(
                """
                SELECT SUM(total_input_tokens + total_output_tokens +
                           total_cache_read + total_cache_creation) AS tokens,
                       SUM(estimated_api_cost) AS api_cost,
                       COUNT(*) AS sessions
                FROM sessions WHERE first_timestamp >= ?
            """,
                (date_from.isoformat(),),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT SUM(total_input_tokens + total_output_tokens +
                           total_cache_read + total_cache_creation) AS tokens,
                       SUM(estimated_api_cost) AS api_cost,
                       COUNT(*) AS sessions
                FROM sessions WHERE first_timestamp >= ? AND first_timestamp < ?
            """,
                (date_from.isoformat(), date_to.isoformat()),
            ).fetchone()
        return dict(row) if row else {"tokens": 0, "api_cost": 0, "sessions": 0}

    periods = []

    # Period 0 — free plan (before billing start)
    p0 = query_period(None, start)
    if (p0["sessions"] or 0) > 0:
        periods.append(
            {
                "period": 0,
                "label": "Free Plan",
                "start": None,
                "end": start.isoformat(),
                "tokens": p0["tokens"] or 0,
                "api_cost": round(p0["api_cost"] or 0, 2),
                "sessions": p0["sessions"] or 0,
                "plan_cost": None,
                "savings": None,
            }
        )

    # Paid periods
    period_num = 1
    period_start = start
    while period_start <= today:
        period_end = _add_months(period_start, 1)
        is_current = period_end > today

        if is_current:
            data = query_period(period_start, None)
            label = "Current Period"
            end = None
            savings = None
        else:
            data = query_period(period_start, period_end)
            label = f"Period {period_num}"
            end = period_end.isoformat()
            savings = round((data["api_cost"] or 0) - plan_cost, 2) if plan_cost else None

        # Skip empty completed periods — only show periods with actual usage
        if not is_current and (data["sessions"] or 0) == 0:
            period_start = period_end
            period_num += 1
            continue

        periods.append(
            {
                "period": period_num,
                "label": label,
                "start": period_start.isoformat(),
                "end": end,
                "tokens": data["tokens"] or 0,
                "api_cost": round(data["api_cost"] or 0, 2),
                "sessions": data["sessions"] or 0,
                "plan_cost": plan_cost,
                "savings": savings,
            }
        )

        if is_current:
            break
        period_start = period_end
        period_num += 1

    conn.close()
    return jsonify(periods)


# ── Remote push (from other machines) ────────────────────────────────────────


@app.post("/api/remote/push")
@require_token
def remote_push():
    """
    Accept sessions + turns from a remote agent.
    Body: { "machine": "laptop", "sessions": [...], "turns": [...] }
    """
    if request.content_length and request.content_length > 10 * 1024 * 1024:
        return jsonify({"error": "Payload too large"}), 413
    body = request.get_json(force=True)
    machine = body.get("machine", "unknown")[:64]  # cap length
    sessions = body.get("sessions", [])[:5_000]
    turns = body.get("turns", [])[:50_000]

    conn = _db()
    inserted_sessions = 0
    inserted_turns = 0
    filled_sessions = []

    for s in sessions:
        existing = conn.execute(
            "SELECT session_id FROM sessions WHERE session_id = ?", (s["session_id"],)
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO sessions
                    (session_id, project_name, first_timestamp, last_timestamp,
                     git_branch, total_input_tokens, total_output_tokens,
                     total_cache_read, total_cache_creation, model,
                     turn_count, estimated_api_cost, machine)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    s["session_id"],
                    s.get("project_name"),
                    s.get("first_timestamp"),
                    s.get("last_timestamp"),
                    s.get("git_branch"),
                    s.get("total_input_tokens", 0),
                    s.get("total_output_tokens", 0),
                    s.get("total_cache_read", 0),
                    s.get("total_cache_creation", 0),
                    s.get("model"),
                    s.get("turn_count", 0),
                    s.get("estimated_api_cost", 0),
                    machine,
                ),
            )
            inserted_sessions += 1
        else:
            conn.execute(
                """
                UPDATE sessions SET
                    last_timestamp = MAX(last_timestamp, ?),
                    total_input_tokens = ?,
                    total_output_tokens = ?,
                    total_cache_read = ?,
                    total_cache_creation = ?,
                    turn_count = ?,
                    estimated_api_cost = ?,
                    machine = ?
                WHERE session_id = ?
            """,
                (
                    s.get("last_timestamp"),
                    s.get("total_input_tokens", 0),
                    s.get("total_output_tokens", 0),
                    s.get("total_cache_read", 0),
                    s.get("total_cache_creation", 0),
                    s.get("turn_count", 0),
                    s.get("estimated_api_cost", 0),
                    machine,
                    s["session_id"],
                ),
            )

    for t in turns:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO turns
                (session_id, timestamp, model, input_tokens, output_tokens,
                 cache_read_tokens, cache_creation_tokens, cache_creation_1h_tokens,
                 tool_name, cwd, message_id, estimated_api_cost)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            (
                t["session_id"],
                t.get("timestamp"),
                t.get("model"),
                t.get("input_tokens", 0),
                t.get("output_tokens", 0),
                t.get("cache_read_tokens", 0),
                t.get("cache_creation_tokens", 0),
                t.get("cache_creation_1h_tokens"),  # absent from older agents
                t.get("tool_name"),
                t.get("cwd"),
                t.get("message_id", ""),
                # Price with the hub's table; agents may run outdated pricing.
                _estimate_cost(
                    t.get("model"),
                    t.get("input_tokens") or 0,
                    t.get("output_tokens") or 0,
                    t.get("cache_read_tokens") or 0,
                    t.get("cache_creation_tokens") or 0,
                    t.get("cache_creation_1h_tokens"),
                ),
            ),
        )
        if cur.rowcount:
            inserted_turns += 1
        else:
            sid = fill_cache_split(conn, t)
            if sid:
                filled_sessions.append(sid)

    # Agents parse incrementally and push per-batch deltas, so rebuild totals
    # from the stored turns rather than trusting the pushed session values.
    session_ids = (
        {s["session_id"] for s in sessions}
        | {t["session_id"] for t in turns}
        | set(filled_sessions)
    )
    for sid in session_ids:
        conn.execute(
            """
            UPDATE sessions SET
                total_input_tokens = COALESCE((SELECT SUM(input_tokens) FROM turns WHERE turns.session_id = sessions.session_id), 0),
                total_output_tokens = COALESCE((SELECT SUM(output_tokens) FROM turns WHERE turns.session_id = sessions.session_id), 0),
                total_cache_read = COALESCE((SELECT SUM(cache_read_tokens) FROM turns WHERE turns.session_id = sessions.session_id), 0),
                total_cache_creation = COALESCE((SELECT SUM(cache_creation_tokens) FROM turns WHERE turns.session_id = sessions.session_id), 0),
                estimated_api_cost = COALESCE((SELECT SUM(estimated_api_cost) FROM turns WHERE turns.session_id = sessions.session_id), 0),
                turn_count = COALESCE((SELECT COUNT(*) FROM turns WHERE turns.session_id = sessions.session_id), 0)
            WHERE session_id = ?
        """,
            (sid,),
        )

    conn.commit()
    conn.close()

    return jsonify(
        {
            "machine": machine,  # echoes back the (already capped) value
            "sessions_received": len(sessions),
            "sessions_inserted": inserted_sessions,
            "turns_received": len(turns),
            "turns_inserted": inserted_turns,
        }
    )


@app.post("/api/remote/web-usage")
@require_token
def remote_web_usage():
    """
    Accept plan usage that an agent machine fetched from claude.ai, for hubs
    with no signed-in browser of their own.
    Body: { "machine": "laptop", "fetched_at": ISO time with offset,
            "usage": {...} or "error": "why the fetch failed" }
    """
    if request.content_length is None or request.content_length > 64 * 1024:
        return jsonify({"error": "Payload too large or of unknown size"}), 413
    try:
        body = request.get_json(force=True)
        machine = str(body["machine"])[:64]
        fetched_at = datetime.fromisoformat(body["fetched_at"])
        if fetched_at.tzinfo is None:
            raise ValueError("fetched_at has no UTC offset")
        # A clock that runs ahead must not hide later snapshots.
        fetched_at = min(fetched_at, datetime.now(timezone.utc))
        error = str(body["error"])[:300] if body.get("error") else None
        bars = [] if error else save_snapshot(body["usage"], fetched_at, machine)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        return jsonify({"error": f"Invalid plan usage: {e}"}), 400

    _set_setting(
        "remote_web_usage",
        json.dumps(
            {
                "machine": machine,
                "fetched_at": fetched_at.isoformat(),
                "error": error,
            }
        ),
    )
    return jsonify({"machine": machine, "bars": len(bars)})


@app.get("/api/machines")
def machines():
    """List all machines that have pushed data."""
    conn = _db()
    rows = conn.execute("""
        SELECT machine,
               COUNT(*) AS sessions,
               SUM(estimated_api_cost) AS api_cost,
               MAX(last_timestamp) AS last_seen
        FROM sessions
        GROUP BY machine
        ORDER BY last_seen DESC
    """).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.get("/")
def index():
    return render_template("index.html")


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    # With the debug reloader, only the child process (WERKZEUG_RUN_MAIN) serves
    # requests, so only it runs the certificate renewal timer.
    serving = not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    try:
        ssl_context = server_ssl_context(auto_renew=serving)
    except TLSConfigError as e:
        raise SystemExit(f"TLS configuration error: {e}")
    app.run(debug=debug, host=host, port=_PORT, ssl_context=ssl_context)
