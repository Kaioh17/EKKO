"""Runs the handler named by a validated IntentBundle. Nothing else.

(One exception to "starts a process": play_media is answered by the backend,
in_process or over its local API, and only falls back to its script.)

This is the only place in EKKO that starts a process, and it is reachable
only through an IntentBundle, never a string. That's the whole security
design: by the time control arrives here, the intent came from the closed
set in intents.yaml, the handler path was checked at config load to be an
existing script under scripts/<os>/ (routing/host.py picks <os> from
the system.os setting), and every slot value is a canonical config value rather than a
span of transcript. There is no user-controlled text left to sanitise,
because none of it survived routing.

Three habits reinforce that rather than relying on it:
  - the handler path is re-resolved and re-checked against scripts/<os>/
    here, at run time, instead of trusting that config validation ran
  - the command is built as an argument list, never a shell string, so
    there is no shell to inject into (shell=False is subprocess's default
    and is left that way deliberately)
  - a non-MATCHED bundle raises instead of quietly doing nothing, since
    "the executor silently ignored that" is a failure mode that hides

Not wired into listener/vad_listener.py. The permission boundary, what
EKKO is allowed to do on this machine at all, is still an open decision
in readme.md, and connecting the mic to this function is the moment that
decision takes effect. Doing it needs to be a deliberate act, not a side
effect of this file existing.

Usage:
    python routing/execute.py "open task manager"
    python routing/execute.py --dry-run "launch vs code"
"""

import argparse
import http.client
import json
import os
import subprocess
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

try:
    from . import host, progress
    from .bundle import IntentBundle, RoutingStatus
    from .config import HANDLER_ROOT, DEFAULT_CONFIG_PATH
    from .matcher import DEFAULT_THRESHOLD
    from .route import Router
except ImportError:
    import host
    import progress
    from bundle import IntentBundle, RoutingStatus
    from config import HANDLER_ROOT, DEFAULT_CONFIG_PATH
    from matcher import DEFAULT_THRESHOLD
    from route import Router

# Handler exit code convention, see scripts/README.md.
EXIT_OK = 0
EXIT_ALREADY_DONE = 3
# Failed, but the handler knows why and says so in a SPEAK: line ("Apple
# Music isn't installed."). Still a failure (response key "error"); the only
# difference from any other non-zero code is that its explanation is spoken
# instead of the generic "Something went wrong". Opt-in per handler.
EXIT_EXPLAINED_FAILURE = 4

# A handler opts into having its own dynamic text spoken, instead of the
# fixed RESPONSES confirmation, by ending its stdout with this prefix on a
# line of its own. See spoken_override() below and
# scripts/system_diagnosis.ps1, the one handler that currently uses it.
SPEAK_PREFIX = "SPEAK: "

# Keys in feedback.speech.RESPONSES. Mapped here rather than in
# feedback/speech.py so that module keeps having no dependencies of its
# own, the existing listener -> feedback direction stays one-way.
RESPONSE_KEYS = {
    RoutingStatus.NO_MATCH: "not_understood",
    RoutingStatus.MISSING_SLOT: "missing_slot",
    # Nothing was said, so there's nothing to answer. The caller should
    # stay quiet rather than speak; that's why this maps to None.
    RoutingStatus.EMPTY_TRANSCRIPT: None,
}


@dataclass(frozen=True)
class ExecutionResult:
    handler: str
    exit_code: int
    stdout: str
    stderr: str
    # Which feedback.speech.RESPONSES key the response layer should speak,
    # or None to stay silent.
    response_key: str | None

    @property
    def succeeded(self) -> bool:
        return self.exit_code in (EXIT_OK, EXIT_ALREADY_DONE)

    def describe(self) -> str:
        message = (self.stdout or self.stderr).strip().splitlines()
        first_line = message[0] if message else "(no output)"
        line = f"exit {self.exit_code}  [{self.response_key}]  {self.handler}: {first_line}"
        if not self.succeeded and self.stderr.strip():
            # The whole of stderr on failure: the first stdout line says
            # what went wrong, stderr is usually why.
            line += "\n    stderr: " + "\n            ".join(self.stderr.strip().splitlines())
        return line


def response_key(bundle: IntentBundle, result: ExecutionResult | None = None) -> str | None:
    """The RESPONSES key for a routing outcome, with or without execution.

    Split out from execute() because the non-matched statuses need an
    answer without anything having run, which is the case that would
    otherwise fall through to silence.
    """
    if bundle.status is not RoutingStatus.MATCHED:
        return RESPONSE_KEYS[bundle.status]
    if result is None:
        return None
    if result.exit_code == EXIT_OK:
        return "command_confirmed"
    if result.exit_code == EXIT_ALREADY_DONE:
        return "already_done"
    return "error"


def spoken_override(result: ExecutionResult) -> str | None:
    """Text a handler asked to have spoken verbatim, opted into via a
    `SPEAK: ...` stdout line, instead of the fixed RESPONSES confirmation
    response_key() would otherwise pick -- e.g. system_diagnosis.ps1
    reporting live numbers computed at run time, which nothing in
    feedback.speech.RESPONSES can hold.

    Scans from the end of stdout for the LAST line starting with
    SPEAK_PREFIX, rather than requiring it be the literal final line.
    That's deliberate: a handler is free to print more after it (e.g.
    system_diagnosis.ps1's Open-ReportWindow logging "Report window:
    opened" once it's done), and the convention shouldn't be "nothing may
    ever print after SPEAK:" when what it actually needs to guarantee is
    "the last SPEAK: line is the one that gets spoken." Multiple SPEAK:
    lines are legal too; only the last one wins, same as intentionally
    printing a corrected value.

    Only consulted on EXIT_OK and EXIT_EXPLAINED_FAILURE: a handler that
    crashed shouldn't get to put arbitrary text in EKKO's mouth by printing
    a SPEAK line before dying, but one that deliberately exits 4 is saying
    "I failed and here is the sentence explaining it".

    Returns None (falls back to the fixed confirmation) if the handler
    didn't opt in, same bug-tolerant shape as render() falling back to a
    generic key rather than raising.
    """
    if result.exit_code not in (EXIT_OK, EXIT_EXPLAINED_FAILURE):
        return None
    for line in reversed(result.stdout.splitlines()):
        if line.strip().startswith(SPEAK_PREFIX):
            return line.strip()[len(SPEAK_PREFIX):].strip()
    return None


def resolve_handler(bundle: IntentBundle) -> Path:
    """Re-check at run time what config validation already checked at load
    time. Cheap, and it means this function is safe to call with a bundle
    from anywhere, not only one this process routed.
    """
    if bundle.handler is None:
        raise ValueError(f"{bundle.status} bundle has no handler to run")
    path = host.script(bundle.handler)
    if not host.within_handler_roots(path):
        raise ValueError(f"handler {bundle.handler!r} resolves outside {HANDLER_ROOT} and {host.PERSONAL_DIR}")
    if not path.is_file():
        raise ValueError(f"handler {bundle.handler!r} is not an existing script under {HANDLER_ROOT} or {host.PERSONAL_DIR}")
    return path


def build_command(bundle: IntentBundle) -> list[str]:
    """The OS-appropriate invocation as an argument list, via
    routing/host.py's command() -- see that module for the
    windows/-PascalCase vs. linux/--kebab-case slot convention each
    scripts/<os>/ handler expects. Values come from the config's closed
    vocabulary, so both halves of every argument were fixed before anyone
    spoke.
    """
    return host.command(resolve_handler(bundle), dict(bundle.slots))


# Handlers that wait on an LLM (play_media runs backend/mcp/agent.py; Gemini
# flash-lite swings between 0.4 s and 20 s a call). Their minimum timeout, seconds.
SLOW_HANDLERS = {"play_media": 45.0}


# Intents the backend answers itself, which saves the ~2 s a script spends starting
# PowerShell and Python. The backend registers its function in `in_process`; any
# other process (the voice listener) posts to the route. None from either means
# "not mine", and the handler script runs as before.
in_process: dict[str, Callable[[dict], tuple[bool, str] | None]] = {}
BACKEND_ROUTES = {"play_media": "/api/spotify/command"}


def _ask_backend(path: str, text: str, timeout: float) -> tuple[bool, str] | None:
    """None only when the request surely did nothing (no backend, refused). Once
    it is sent, a failure is reported instead: running the script too could skip
    or queue twice."""
    url, token = os.environ.get("EKKO_BACKEND_URL"), os.environ.get("EKKO_API_TOKEN")
    if not url or not token:
        return None
    address = urlsplit(url)
    conn = http.client.HTTPConnection(address.hostname, address.port, timeout=timeout)
    try:
        try:
            conn.connect()
        except OSError:
            return None
        conn.request("POST", path, json.dumps({"prompt": text}), {"Content-Type": "application/json", "X-Ekko-Token": token})
        response = conn.getresponse()
        if 400 <= response.status < 500:  # rejected before anything ran
            return None
        for line in response:
            event = json.loads(line)
            if "step" in event and (on_step := progress.sink.get()):
                on_step(event["step"])
            if done := event.get("done"):
                return (done["ok"], done["message"]) if done["handled"] else None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        print(f"execute: {path}: {type(exc).__name__}: {exc}")
    finally:
        conn.close()
    return False, "That took too long, so I'm not sure it worked."


def _without_script(bundle: IntentBundle, timeout: float) -> tuple[bool, str] | None:
    if bundle.handler in in_process:
        return in_process[bundle.handler](dict(bundle.slots))
    if bundle.handler in BACKEND_ROUTES:
        return _ask_backend(BACKEND_ROUTES[bundle.handler], bundle.slots["request"], timeout)
    return None


def _run(command: list[str], timeout: float, on_step) -> tuple[int, str, str]:
    """subprocess.run, but stdout is read as it arrives. With an `on_step`, the
    handler is asked for progress and its `STEP: {json}` lines (routing/progress.py)
    go there and are dropped from the returned stdout, so describe() and
    spoken_override() see exactly what they always did. Without one, nothing is
    asked for and stdout is returned untouched."""
    proc = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        errors="replace",  # a byte the console codepage lacks killed the reader thread
        env={**os.environ, progress.ENV_FLAG: "1"} if on_step else None,
    )
    out: list[str] = []
    err: list[str] = []

    def read_stdout() -> None:
        for line in proc.stdout:
            event = on_step and progress.parse_line(line)
            on_step(event) if event else out.append(line)

    readers = [threading.Thread(target=read_stdout, daemon=True), threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)]
    for t in readers:
        t.start()
    try:
        proc.wait(timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise
    finally:
        for t in readers:
            t.join(2)  # a killed handler's child can keep the pipe open; don't wait on it
    return proc.returncode, "".join(out), "".join(err)


def execute(bundle: IntentBundle, timeout: float = 15.0) -> ExecutionResult:
    """Run a MATCHED bundle's handler. Raises on any other status.

    timeout is a guard against a handler that hangs, not a promise about
    how long the app takes to appear: these scripts call Start-Process and
    return immediately rather than waiting on the program they launched.
    """
    if bundle.status is not RoutingStatus.MATCHED:
        raise ValueError(
            f"execute() takes MATCHED bundles only, got {bundle.status}. "
            "Use response_key() to answer the other statuses."
        )

    command = build_command(bundle)
    timeout = max(timeout, SLOW_HANDLERS.get(bundle.handler, 0))
    # Every handler gets a "Running <intent>" step for free; one that also prints
    # its own STEP: lines (routing/progress.py) shows those under it.
    # track() closes the step as failed if launching raises, so it can't stay "running".
    with progress.track(f"exec.{bundle.handler}", f"Running {bundle.intent.replace('_', ' ')}") as step:
        try:
            if (answer := _without_script(bundle, timeout)) is not None:
                ok, message = answer
                exit_code, stdout, stderr = EXIT_OK if ok else EXIT_EXPLAINED_FAILURE, f"{message}\n{SPEAK_PREFIX}{message}\n", ""
            else:
                exit_code, stdout, stderr = _run(command, timeout, progress.sink.get())
        except subprocess.TimeoutExpired:
            # -1 is not a code any handler returns, so it can't collide with
            # the documented convention; it maps to "error" like any other
            # unexpected code.
            exit_code = -1
            stdout, stderr = "", f"handler did not finish within {timeout}s"
        ok = exit_code in (EXIT_OK, EXIT_ALREADY_DONE)
        step.finish(ok, "" if ok else f"exit {exit_code}")

    result = ExecutionResult(
        handler=bundle.handler,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        response_key=None,
    )
    return replace(result, response_key=response_key(bundle, result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("transcript", help="The transcribed command to route and run")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Route and print the command that would run, without running it.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_THRESHOLD,
        help=f"Cosine similarity below which a transcript is a no-match (default: {DEFAULT_THRESHOLD}).",
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"Path to the intent config (default: {DEFAULT_CONFIG_PATH}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="Seconds to wait for a handler before giving up (default: 15.0).",
    )
    args = parser.parse_args()

    router = Router.load(config_path=args.config, threshold=args.threshold)
    routed = router.route(args.transcript)
    print(f"Transcript: {args.transcript!r}")
    print(routed.describe())

    if routed.status is not RoutingStatus.MATCHED:
        print(f"Response:   {response_key(routed)}")
        print("Nothing to run.")
        raise SystemExit(0)

    print(f"Command:    {build_command(routed)}")
    if args.dry_run:
        print("--dry-run, not executing.")
        raise SystemExit(0)

    execution = execute(routed, timeout=args.timeout)
    print(execution.describe())
    raise SystemExit(0 if execution.succeeded else 1)
