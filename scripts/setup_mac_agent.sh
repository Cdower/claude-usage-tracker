#!/bin/bash
# setup_mac_agent.sh — install agent/sync_agent.py on this Mac and run it every 15 minutes.
#
#   <command that prints REMOTE_TOKEN> | scripts/setup_mac_agent.sh HUB_URL [MACHINE_NAME]
#   scripts/setup_mac_agent.sh HUB_URL [MACHINE_NAME]     # asks for the token instead
#   scripts/setup_mac_agent.sh                            # updates an installed agent, keeping its config
#   scripts/setup_mac_agent.sh --web-usage [HUB_URL [MACHINE_NAME]]
#   scripts/setup_mac_agent.sh --uninstall
#
# Run it as yourself, not with sudo; it asks for your password when it needs it.
# Running it again updates the agent, token, hub URL and schedule in place.
#
# --web-usage also sends the plan usage bars, for a hub that has no browser
# signed in to claude.ai. It needs uv. A second background job reads this Mac's
# claude.ai session cookie, asks claude.ai for the usage percentages and saves
# them to web_usage.json; the agent pushes that file. The cookie stays here.
#
# The schedule is a LaunchDaemon that runs as your user, not a LaunchAgent:
# macOS local network privacy blocks LaunchAgents from LAN addresses ("No route
# to host") and exempts LaunchDaemons (Apple TN3179). The --web-usage job is the
# opposite: it only talks to the internet, and needs your login session to read
# Chrome's cookie key from the Keychain, so it is a LaunchAgent.
#
# The LaunchDaemon runs in a macOS sandbox that only lets it read Claude Code's
# logs and its own directory, write its state file and module cache, and connect
# to the hub's port. The sandbox is part of the LaunchDaemon, which only root can
# change, so it still holds if something running as you edits the agent. The
# --web-usage job has no sandbox: it needs your browser's cookies.
set -euo pipefail

LABEL="local.claude-usage-agent"
PLIST="/Library/LaunchDaemons/$LABEL.plist"
DIR="$HOME/claude-usage-tracker"
LOG="$DIR/agent.log"
CONFIG="$DIR/agent_config.json"
WEB_LABEL="local.claude-usage-web"
WEB_PLIST="$HOME/Library/LaunchAgents/$WEB_LABEL.plist"
WEB_FILE="$DIR/web_usage.json"
WEB_LOG="$DIR/web_usage.log"
PYTHON="/usr/bin/python3"
INTERVAL=900

die() { echo "ERROR: $*" >&2; exit 1; }

[ "$(uname)" = "Darwin" ] || die "this script is for macOS; see the README for other systems"
[ "$(id -u)" -ne 0 ] || die "run this as yourself, not with sudo"

if [ "${1:-}" = "--uninstall" ]; then
    sudo launchctl bootout "system/$LABEL" 2>/dev/null || true
    sudo rm -f "$PLIST"
    launchctl bootout "gui/$(id -u)/$WEB_LABEL" 2>/dev/null || true
    rm -f "$WEB_PLIST" "$WEB_FILE"
    echo "Background jobs removed. $DIR still holds the agent, its config (with the token) and its state."
    exit 0
fi

WEB_USAGE=false
if [ "${1:-}" = "--web-usage" ]; then WEB_USAGE=true; shift; fi

REPO="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$REPO/agent/sync_agent.py"
[ -f "$SRC" ] || die "$SRC not found; run this script from a checkout of the repository"
"$PYTHON" -c '' 2>/dev/null || die "$PYTHON does not work; run: xcode-select --install"
# $PYTHON is a stub that looks up the developer tools on every start. The job runs the
# interpreter behind it directly, which is faster and needs no access to those tools.
# Versions/Current, so an update of the tools that brings a new Python doesn't break it.
FRAMEWORK="$("$PYTHON" -I -c 'import os, sys; print(os.path.realpath(sys.base_prefix + "/../.."))')"
[ -x "$FRAMEWORK/Versions/Current/bin/python3" ] || die "no python3 in $FRAMEWORK"
if $WEB_USAGE; then
    command -v uv >/dev/null || die "--web-usage needs uv: https://docs.astral.sh/uv/getting-started/installation/"
fi

config_value() {
    "$PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$CONFIG" "$1"
}

# ── Hub, machine name and token ───────────────────────────────────────────────
KEEP_CONFIG=false
CA_CERT=""
if [ $# -eq 0 ] && [ -f "$CONFIG" ]; then
    KEEP_CONFIG=true
    HUB_URL="$(config_value hub_url)"
    MACHINE="$(config_value machine_name)"
    CA_CERT="$(config_value ca_cert)"
    case "$CA_CERT" in
        ""|/*) ;;
        \~/*) CA_CERT="$HOME/${CA_CERT#\~/}" ;;
        *)     CA_CERT="$DIR/$CA_CERT" ;;
    esac
    case "$CA_CERT" in
        ""|"$DIR"/*) ;;
        *) die "the background job can only read $DIR; move $CA_CERT there and change ca_cert in $CONFIG" ;;
    esac
    echo "Using the hub, token and machine name in $CONFIG."
else
    HUB_URL="${1:-}"
    MACHINE="${2:-$(scutil --get ComputerName)}"
fi
HUB_URL="${HUB_URL%/}"

case "$HUB_URL" in
    http://?*|https://?*) ;;
    *) die "usage: $0 [--web-usage] HUB_URL [MACHINE_NAME], e.g. $0 http://hub:5000 macbook" ;;
esac

if $KEEP_CONFIG; then
    TOKEN="$(config_value token)"
elif [ -t 0 ]; then
    read -rsp "REMOTE_TOKEN from the hub (input hidden): " TOKEN; echo
else
    TOKEN="$(cat)"
fi
[ -n "$TOKEN" ] || die "no token received; if you piped it in, check that command's own error"
case "$TOKEN" in *[!A-Za-z0-9._~+/=-]*) die "the token contains unexpected characters" ;; esac

# ── Check the hub and the token before changing anything ──────────────────────
echo "Checking $HUB_URL ..."
# The token goes to curl on stdin so it never shows up in the process list.
hub_post() {  # PATH BODY -> HTTP status
    printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" |
        curl -sS -m 15 -o /dev/null -w '%{http_code}' -K - ${CA_CERT:+--cacert "$CA_CERT"} \
            -H 'Content-Type: application/json' -d "$2" "$HUB_URL$1"
}
# An empty push stores nothing.
CODE="$(hub_post /api/remote/push '{"machine":"setup-check","sessions":[],"turns":[]}')" ||
    die "cannot reach the hub at $HUB_URL"
case "$CODE" in
    200) echo "Hub reached, token accepted." ;;
    401) die "the hub rejected the token (HTTP 401)" ;;
    *)   die "unexpected answer from the hub (HTTP $CODE)" ;;
esac
if $WEB_USAGE; then
    # An empty report is refused as invalid (400) by a hub that takes them.
    CODE="$(hub_post /api/remote/web-usage '{}')" || die "cannot reach the hub at $HUB_URL"
    case "$CODE" in
        400) ;;
        404|405) die "this hub is too old for --web-usage; update the hub first" ;;
        *)   die "unexpected answer from the hub about plan usage (HTTP $CODE)" ;;
    esac
fi

# ── Agent and config ──────────────────────────────────────────────────────────
umask 077
mkdir -p "$DIR"
chmod 700 "$DIR"
cp "$SRC" "$DIR/sync_agent.py"
if ! $KEEP_CONFIG; then
    printf '%s' "$TOKEN" | "$PYTHON" -c '
import json, sys
url, machine, path = sys.argv[1:]
with open(path, "w") as f:
    json.dump({"hub_url": url, "token": sys.stdin.read(), "machine_name": machine}, f, indent=2)
' "$HUB_URL" "$MACHINE" "$CONFIG"
fi
chmod 600 "$CONFIG"
echo "Installed the agent in $DIR as machine \"$MACHINE\"."

TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT

# ── Plan usage job (--web-usage) ──────────────────────────────────────────────
if $WEB_USAGE; then
    echo "Installing the plan usage job ..."
    # Exact versions with hashes, from uv.lock.
    UV_PROJECT_ENVIRONMENT="$DIR/venv" uv sync --quiet --locked --project "$REPO"
    cp "$REPO/hub/scraper.py" "$DIR/web_usage.py"

    echo "Reading plan usage from claude.ai. If macOS asks whether \"security\" may use"
    echo "your browser's Safe Storage key, choose Always Allow, or the background job"
    echo "will ask again every time. Firefox does not need this."
    "$DIR/venv/bin/python" "$DIR/web_usage.py" --write "$WEB_FILE" ||
        die "could not read plan usage (see above); check that a browser on this Mac is signed in to claude.ai"

    "$PYTHON" -c '
import plistlib, sys
label, python, directory, out, log, interval, path = sys.argv[1:]
with open(path, "wb") as f:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": [python, directory + "/web_usage.py", "--write", out],
        "EnvironmentVariables": {"PYTHONUTF8": "1"},
        "RunAtLoad": True,
        "StartInterval": int(interval),
        "ProcessType": "Background",
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }, f)
' "$WEB_LABEL" "$DIR/venv/bin/python" "$DIR" "$WEB_FILE" "$WEB_LOG" "$INTERVAL" "$TMP"
    launchctl bootout "gui/$(id -u)/$WEB_LABEL" 2>/dev/null || true
    mkdir -p "$HOME/Library/LaunchAgents"
    install -m 644 "$TMP" "$WEB_PLIST"
    rm -f "$WEB_LOG"
    for attempt in 1 2 3 4 5; do
        launchctl bootstrap "gui/$(id -u)" "$WEB_PLIST" && break
        [ "$attempt" -lt 5 ] || die "launchd refused $WEB_PLIST"
        sleep 2
    done

    # Terminal could read the cookie; check that the background job can too.
    RESULT=""
    for _ in $(seq 1 60); do
        RESULT="$(grep -m1 -E 'plan usage saved|ERROR|Error' "$WEB_LOG" 2>/dev/null || true)"
        [ -n "$RESULT" ] && break
        sleep 1
    done
    case "$RESULT" in
        *"plan usage saved"*) echo "The plan usage job works." ;;
        *) [ ! -f "$WEB_LOG" ] || cat "$WEB_LOG" >&2
           die "the plan usage job did not work in the background; its log is $WEB_LOG" ;;
    esac
fi

# ── Background job ────────────────────────────────────────────────────────────
# Everything not listed is denied. system.sb is Apple's base set for any process,
# file-read-metadata gives names and sizes but no contents, and mDNSResponder is DNS.
# The sandbox can match a port but not a remote host name or address.
# The paths must cover PROJECTS_DIRS and the files written in agent/sync_agent.py.
SANDBOX='(version 1)
(deny default)
(import "system.sb")
(allow file-read-metadata)
(allow process-exec file-read* (subpath (param "FRAMEWORK")))
(allow file-read*
    (subpath (param "DIR"))
    (subpath (param "LOGS"))
    (subpath (param "XCODE_LOGS"))
    (subpath "/private/etc/ssl"))
(allow file-write*
    (literal (string-append (param "DIR") "/.agent_state.json"))
    (literal (string-append (param "DIR") "/.agent_state.json.tmp"))
    (subpath (string-append (param "DIR") "/pycache")))
(allow network-outbound
    (literal "/private/var/run/mDNSResponder")
    (remote tcp (string-append "*:" (param "HUB_PORT"))))'

"$PYTHON" -c '
import os, plistlib, sys
from urllib.parse import urlsplit
label, framework, directory, log, interval, user, home, hub_url, sandbox, web_file, path = sys.argv[1:]
hub = urlsplit(hub_url)
# The sandbox sees paths with symlinks resolved.
params = {
    "FRAMEWORK": framework,
    "DIR": os.path.realpath(directory),
    "LOGS": os.path.realpath(home + "/.claude/projects"),
    "XCODE_LOGS": os.path.realpath(
        home + "/Library/Developer/Xcode/CodingAssistant/ClaudeAgentConfig/projects"),
    "HUB_PORT": str(hub.port or (443 if hub.scheme == "https" else 80)),
}
with open(path, "wb") as f:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": [
            "/usr/bin/sandbox-exec",
            *(arg for key, value in params.items() for arg in ("-D", key + "=" + value)),
            "-p", sandbox,
            # -I -S: ignore PYTHON* variables and installed packages; the agent needs neither.
            # -u: write the log as it happens, so a run that is slow or stuck shows how far it got.
            # Apple ships Python without compiled modules and caches them where the sandbox
            # can not reach, so without a cache here every run would compile them again.
            framework + "/Versions/Current/bin/python3", "-I", "-S", "-u", "-X", "utf8",
            "-X", "pycache_prefix=" + directory + "/pycache",
            directory + "/sync_agent.py",
        ],
        "UserName": user,
        "EnvironmentVariables": {"HOME": home},
        "RunAtLoad": True,
        "StartInterval": int(interval),
        # Push plan usage as soon as the --web-usage job has saved it.
        "WatchPaths": [web_file],
        "ProcessType": "Background",  # lowest CPU and disk priority
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }, f)
' "$LABEL" "$FRAMEWORK" "$DIR" "$LOG" "$INTERVAL" "$(id -un)" "$HOME" "$HUB_URL" "$SANDBOX" "$WEB_FILE" "$TMP"

echo "Installing the background job (macOS asks for your password) ..."
sudo launchctl bootout "system/$LABEL" 2>/dev/null || true
sudo install -o root -g wheel -m 644 "$TMP" "$PLIST"
rm -f "$LOG"
# bootout finishes in the background, so a bootstrap right after it can fail.
for attempt in 1 2 3 4 5; do
    sudo launchctl bootstrap system "$PLIST" && break
    [ "$attempt" -lt 5 ] || die "launchd refused $PLIST"
    sleep 2
done

# ── Check the background job itself ───────────────────────────────────────────
# A push from Terminal would prove nothing: Terminal may reach the LAN even when
# a background job may not. So wait for the job's own first run.
echo "Waiting for the job's first run ..."
RESULT=""
for _ in $(seq 1 60); do
    RESULT="$(grep -m1 -E '^(✓|✗|ERROR|Nothing new|No JSONL|Traceback)' "$LOG" 2>/dev/null || true)"
    [ -n "$RESULT" ] && break
    sleep 1
done

case "$RESULT" in
    "✓"*)
        echo "First push worked: $RESULT" ;;
    "Nothing new"*|"No JSONL"*)
        echo "The job runs, but had nothing to send, so its connection to the hub is not proven yet:"
        echo "  $RESULT"
        echo "Use Claude Code, wait 15 minutes, then check $LOG for a line starting with ✓." ;;
    *)
        [ ! -f "$LOG" ] || cat "$LOG" >&2
        die "the background job did not push; its log is $LOG" ;;
esac

echo
echo "Done. This Mac syncs every 15 minutes."
echo "  Dashboard: $HUB_URL"
echo "  Log:       $LOG"
if $WEB_USAGE; then echo "  Plan usage log: $WEB_LOG"; fi
