<#
.SYNOPSIS
    "What's happening today" -- says so at once, then starts the briefing.

.DESCRIPTION
    Handler script for EKKO's intent routing layer (see scripts/README.md).

    routing/execute.py waits on THIS script and the listener speaks only
    once it exits, so every second spent here is silence after the command.
    It does two things: print the opening line and start
    scripts/daily_briefing.py detached. Everything else (system health,
    news, stocks, speech) happens in that process, all at the same time.

.EXIT CODES
    0 - the briefing was started
    1 - it could not be started

.OUTPUT CONTRACT
    A final "SPEAK: <text>" line, which routing/execute.py's
    spoken_override() picks up and listener/vad_listener.py speaks.
#>

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'lib\system_metrics.ps1')

Open-BriefingWindow

# Wording and delivery come from the Briefing settings (mirror file).
# Delivery "sandbox" = on-screen only, so no spoken line (execute.py then
# falls back to its generic confirmation).
if (-not $BriefingMirror -or $BriefingMirror.deliver -ne 'sandbox') {
    $handoff = if ($BriefingMirror -and $BriefingMirror.speak_handoff) { $BriefingMirror.speak_handoff } else { 'Pulling up your briefing now.' }
    Write-Output "SPEAK: $handoff"
}
exit 0
