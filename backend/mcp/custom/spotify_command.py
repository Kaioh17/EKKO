"""One spoken or typed music request against Spotify: plain commands go
straight to spotify_server's functions, everything else to the agent.

Imports stay light until a command runs: routing/route.py asks claims() in
processes that never talk to Spotify."""

import logging
import sys
import time

from backend.config import get
from backend.mcp.custom import spotify_auth, spotify_parse
from paths import ROOT
from routing import host, progress  # noqa: F401 -- importing host loads .env (GEMINI_API_KEY)

logger = logging.getLogger(__name__)


def _media_player():
    sys.path.append(str(ROOT / "scripts"))
    import media_player

    return media_player


def _wants_spotify(player: str | None) -> bool:
    if player is None:
        chosen = get("general").preferred_music_platform
        player = None if chosen == "auto" else chosen
    if player is not None:
        return player == "spotify"
    desktop = _media_player()  # "auto": Spotify first, unless only Apple Music is installed
    return desktop.is_installed("spotify") or not desktop.is_installed("apple_music")


def claims(text: str) -> bool:
    """Should the router send this straight to play_media? Play and queue always;
    pause, skip and the like only when they would reach Spotify."""
    cmd = spotify_parse.parse(text)
    if cmd is None:
        return False
    return cmd.starts_music or (spotify_auth.connected() and _wants_spotify(cmd.player))


def run(text: str) -> tuple[bool, str] | None:
    """(ok, sentence to say), or None when this isn't Spotify's to handle (not
    signed in, or Apple Music is meant): the desktop-app script takes it then."""
    cmd = spotify_parse.parse(text)
    player = cmd.player if cmd else spotify_parse.clean(text)[1]
    if not spotify_auth.connected() or not _wants_spotify(player):
        return None
    from mcp.server.mcpserver.exceptions import ToolError

    from backend.mcp.custom import spotify_server

    lane = cmd.tool if cmd else "llm"
    start = time.perf_counter()
    try:
        if lane == "llm":
            from backend.mcp import agent

            out = agent.run(text, multi=bool(cmd and cmd.multi))
            ok, said = not any(c["error"] for c in out["calls"]), out["reply"] or "Done."
        elif lane == "open":
            ok, said = _media_player().launch("spotify")
        else:
            query = cmd.args.get("query")
            with progress.track(f"spotify.{lane}", f"Spotify: {lane.replace('_', ' ')}" + (f" {query!r}" if query else "")):
                ok, said = True, getattr(spotify_server, lane)(**cmd.args)
    except ToolError as exc:
        ok, said = False, str(exc)
    except Exception as exc:  # noqa: BLE001 - no key, network, timeout: say so rather than crash the turn
        logger.exception("spotify command failed")
        status = getattr(getattr(exc, "response", None), "status_code", None)  # only the model call raises these
        ok, said = False, ("The AI model is busy. Try again in a moment, or just name what to play." if status in (429, 503)
                           else "I couldn't reach Spotify's controls. The details are in the log.")
    logger.info("spotify %s: %s in %d ms", lane, "ok" if ok else "failed", (time.perf_counter() - start) * 1000)
    return ok, " ".join(said.split())
