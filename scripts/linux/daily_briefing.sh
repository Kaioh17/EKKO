#!/usr/bin/env bash
# "What's happening today" -- says so at once, then starts the briefing.
# Linux counterpart to scripts/windows/daily_briefing.ps1; see that file's
# header for why this does nothing else: routing/execute.py waits on THIS
# script, so every second spent here is silence after the command.
#
# EXIT CODES
#   0 - the briefing was started
#   1 - python/venv not found
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"   # scripts/linux
. "$SCRIPT_DIR/lib/system_metrics.sh"                         # defines REPO_ROOT, PYTHON_BIN

if [ -z "$PYTHON_BIN" ]; then
    echo "daily_briefing: no venv/bin/python or python3 found" >&2
    exit 1
fi

open_briefing_window

# Wording and delivery come from the Briefing settings, mirrored by
# backend/routers/briefing.py. "sandbox" = on-screen only, no spoken line.
"$PYTHON_BIN" - "${EKKO_DATA_DIR:-$REPO_ROOT}/backend/briefing_mirror.json" <<'PY'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        mirror = json.load(f)
except (OSError, ValueError):
    mirror = {}
if mirror.get("deliver") != "sandbox":
    print("SPEAK: " + (mirror.get("speak_handoff") or "Pulling up your briefing now."))
PY
exit 0
