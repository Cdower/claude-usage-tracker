#!/bin/bash
# setup_mac_agent.sh — install agent/sync_agent.py on this Mac and run it every 15 minutes.
#
#   <command that prints REMOTE_TOKEN> | scripts/setup_mac_agent.sh HUB_URL [MACHINE_NAME]
#   scripts/setup_mac_agent.sh HUB_URL [MACHINE_NAME]     # asks for the token instead
#   scripts/setup_mac_agent.sh --uninstall
#
# Run it as yourself, not with sudo; it asks for your password when it needs it.
# Running it again updates the agent, token, hub URL and schedule in place.
#
# The schedule is a LaunchDaemon that runs as your user, not a LaunchAgent:
# macOS local network privacy blocks LaunchAgents from LAN addresses ("No route
# to host") and exempts LaunchDaemons (Apple TN3179).
#
# The job runs in a macOS sandbox that only lets it read Claude Code's logs and its
# own directory, write its state file and module cache, and connect to the hub's
# port. The sandbox is part of the LaunchDaemon, which only root can change, so it
# still holds if something running as you edits the agent.
set -euo pipefail

LABEL="local.claude-usage-agent"
PLIST="/Library/LaunchDaemons/$LABEL.plist"
DIR="$HOME/claude-usage-tracker"
LOG="$DIR/agent.log"
PYTHON="/usr/bin/python3"
INTERVAL=900

die() { echo "ERROR: $*" >&2; exit 1; }

[ "$(uname)" = "Darwin" ] || die "this script is for macOS; see the README for other systems"
[ "$(id -u)" -ne 0 ] || die "run this as yourself, not with sudo"

if [ "${1:-}" = "--uninstall" ]; then
    sudo launchctl bootout "system/$LABEL" 2>/dev/null || true
    sudo rm -f "$PLIST"
    echo "Background job removed. $DIR still holds the agent, its config (with the token) and its state."
    exit 0
fi

HUB_URL="${1:-}"
HUB_URL="${HUB_URL%/}"
MACHINE="${2:-$(scutil --get ComputerName)}"
SRC="$(cd "$(dirname "$0")/.." && pwd)/agent/sync_agent.py"

case "$HUB_URL" in
    http://?*|https://?*) ;;
    *) die "usage: $0 HUB_URL [MACHINE_NAME], e.g. $0 http://hub:5000 macbook" ;;
esac
[ -f "$SRC" ] || die "$SRC not found; run this script from a checkout of the repository"
"$PYTHON" -c '' 2>/dev/null || die "$PYTHON does not work; run: xcode-select --install"
# $PYTHON is a stub that looks up the developer tools on every start. The job runs the
# interpreter behind it directly, which is faster and needs no access to those tools.
# Versions/Current, so an update of the tools that brings a new Python doesn't break it.
FRAMEWORK="$("$PYTHON" -I -c 'import os, sys; print(os.path.realpath(sys.base_prefix + "/../.."))')"
[ -x "$FRAMEWORK/Versions/Current/bin/python3" ] || die "no python3 in $FRAMEWORK"

# ── Token ─────────────────────────────────────────────────────────────────────
if [ -t 0 ]; then
    read -rsp "REMOTE_TOKEN from the hub (input hidden): " TOKEN; echo
else
    TOKEN="$(cat)"
fi
[ -n "$TOKEN" ] || die "no token received; if you piped it in, check that command's own error"
case "$TOKEN" in *[!A-Za-z0-9._~+/=-]*) die "the token contains unexpected characters" ;; esac

# ── Check the hub and the token before changing anything ──────────────────────
echo "Checking $HUB_URL ..."
# The token goes to curl on stdin so it never shows up in the process list.
# An empty push stores nothing.
CODE="$(printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" |
    curl -sS -m 15 -o /dev/null -w '%{http_code}' -K - \
        -H 'Content-Type: application/json' \
        -d '{"machine":"setup-check","sessions":[],"turns":[]}' \
        "$HUB_URL/api/remote/push")" || die "cannot reach the hub at $HUB_URL"
case "$CODE" in
    200) echo "Hub reached, token accepted." ;;
    401) die "the hub rejected the token (HTTP 401)" ;;
    *)   die "unexpected answer from the hub (HTTP $CODE)" ;;
esac

# ── Agent and config ──────────────────────────────────────────────────────────
umask 077
mkdir -p "$DIR"
chmod 700 "$DIR"
cp "$SRC" "$DIR/sync_agent.py"
printf '%s' "$TOKEN" | "$PYTHON" -c '
import json, sys
url, machine, path = sys.argv[1:]
with open(path, "w") as f:
    json.dump({"hub_url": url, "token": sys.stdin.read(), "machine_name": machine}, f, indent=2)
' "$HUB_URL" "$MACHINE" "$DIR/agent_config.json"
chmod 600 "$DIR/agent_config.json"
echo "Installed the agent in $DIR as machine \"$MACHINE\"."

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

TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT
"$PYTHON" -c '
import os, plistlib, sys
from urllib.parse import urlsplit
label, framework, directory, log, interval, user, home, hub_url, sandbox, path = sys.argv[1:]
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
            # Apple ships Python without compiled modules and caches them where the sandbox
            # can not reach, so without a cache here every run would compile them again.
            framework + "/Versions/Current/bin/python3", "-I", "-S", "-X", "utf8",
            "-X", "pycache_prefix=" + directory + "/pycache",
            directory + "/sync_agent.py",
        ],
        "UserName": user,
        "EnvironmentVariables": {"HOME": home},
        "RunAtLoad": True,
        "StartInterval": int(interval),
        "ProcessType": "Background",  # lowest CPU and disk priority
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }, f)
' "$LABEL" "$FRAMEWORK" "$DIR" "$LOG" "$INTERVAL" "$(id -un)" "$HOME" "$HUB_URL" "$SANDBOX" "$TMP"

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
