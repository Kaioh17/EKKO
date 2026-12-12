"""Spotify as an MCP server (stdio). Run alone with
`python -m backend.mcp.custom.spotify_server`. Inside ekko the same functions
are called in-process: by spotify_command.py for plain commands, and through
`mcp` by backend/mcp/agent.py for the rest.

Needs Spotify Premium and a running Spotify app (any device); sign in via
the Connections page first (see spotify_auth.py)."""

import sys
import time

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from backend import netcheck
from backend.mcp.custom import spotify_auth
from paths import ROOT

netcheck.apply()  # its blocking httpx calls otherwise wait ~15 s on a dead IPv6 route (backend/netcheck.py)

API = "https://api.spotify.com/v1"
NO_DEVICE = "No Spotify device found. Open the Spotify app first."
# A playlist is only a good answer to "play X" when X is a kind of music
# ("hello" otherwise lands on some playlist called "Hell0").
GENRES = {"afrobeats", "amapiano", "blues", "classical", "country", "dancehall", "drill", "edm", "gospel", "hip hop", "hip-hop",
          "house", "indie", "jazz", "k-pop", "lo-fi", "lofi", "metal", "pop", "r&b", "rap", "reggae", "rock", "soul", "techno"}
_volume_before_mute = 50
mcp = MCPServer("spotify")


class Restricted(ToolError):
    """403 "Restriction violated": Spotify won't do it in the current state (pause when paused)."""


def _send(method: str, path: str, **kw) -> httpx.Response:
    client = spotify_auth.http()
    token = spotify_auth.access_token()
    for attempt in (1, 2):
        try:
            r = client.request(method, API + path, headers={"Authorization": f"Bearer {token}"}, **kw)
        except httpx.RemoteProtocolError:  # the server closed an idle connection
            if attempt == 2 or method == "POST":  # never repeat a skip or a queue
                raise
            continue
        if r.status_code != 401 or attempt == 2:
            break
        token = spotify_auth.access_token(rejected=token)
    return r


def _check(r: httpx.Response) -> None:
    """Turn an error response into a sentence that can be spoken as is."""
    code = r.status_code
    if code < 400:
        return
    try:
        error = r.json()["error"]
        detail = f"{error.get('message', '')} {error.get('reason', '')}".lower()
    except (ValueError, KeyError, AttributeError):
        detail = ""
    if code == 403 and "premium" in detail:
        raise ToolError("Spotify refused: playback control needs Premium.")
    if code == 403 and "restriction" in detail:
        raise Restricted("Spotify won't allow that right now.")
    if code == 401:
        raise ToolError(spotify_auth.EXPIRED)
    if code == 429:
        raise ToolError("Spotify is busy. Try again in a moment.")
    if code >= 500:
        raise ToolError("Spotify is having trouble right now.")
    raise ToolError(f"Spotify refused that request (error {code}).")


def _call(method: str, path: str, wake: str = "", **kw) -> dict:
    """One Spotify call; every failure is a ToolError (the model sees only those).

    `wake` says what to do when nothing is playing anywhere (404): "" nothing,
    "device" aim at a device Spotify already lists, "launch" (play and queue)
    also open the app here if there is none."""
    try:
        r = _send(method, path, **kw)
        if r.status_code == 404 and path.startswith("/me/player"):
            if not wake:
                raise ToolError("Nothing is playing on Spotify.")
            # A just-started app lists as a device before it accepts playback (transfer
            # returns 204, play still 404s), so target it by id and retry until it's ready.
            kw["params"] = {**kw.get("params", {}), "device_id": _wake_device(launch=wake == "launch")}
            for _ in range(12):
                r = _send(method, path, **kw)
                if r.status_code != 404:
                    break
                time.sleep(0.5)
        _check(r)
        # Writes answer 204, or 200 with a body that isn't JSON.
        return r.json() if method == "GET" and r.content else {}
    except httpx.TimeoutException as exc:
        raise ToolError("Spotify took too long to answer.") from exc
    except httpx.HTTPError as exc:
        print(f"spotify: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise ToolError("I couldn't reach Spotify.") from exc
    except RuntimeError as exc:  # spotify_auth: not connected, sign-in expired
        raise ToolError(str(exc)) from exc


def _devices() -> list[dict]:
    return [d for d in _call("GET", "/me/player/devices").get("devices", []) if d.get("id") and not d.get("is_restricted")]


def _open_app() -> None:
    sys.path.append(str(ROOT / "scripts"))
    import media_player

    media_player.launch("spotify")


def _wake_device(launch: bool = True) -> str:
    """Id of the device to play on (active, else this computer, else any), with playback moved to it."""
    devices = _devices()
    if launch and not any(d["is_active"] or d["type"] == "Computer" for d in devices):
        _open_app()
        for _ in range(12):  # the app may still be starting
            devices = _devices()
            if any(d["type"] == "Computer" for d in devices):
                break
            time.sleep(0.5)
    if not devices:
        raise ToolError(NO_DEVICE)
    best = max(devices, key=lambda d: (d["is_active"], d["type"] == "Computer"))
    _call("PUT", "/me/player", json={"device_ids": [best["id"]]})
    return best["id"]


def _device_id(name: str) -> str:
    """The device the user named: "laptop", "phone", or (part of) its name."""
    want = name.lower().strip()
    kind = {"laptop": "computer", "computer": "computer", "pc": "computer", "desktop": "computer", "phone": "smartphone",
            "speaker": "speaker", "speakers": "speaker", "tv": "tv", "television": "tv"}.get(want)
    devices = _devices()
    if kind == "computer" and not any(d["type"] == "Computer" for d in devices):
        return _wake_device()
    hit = next((d for d in devices if want in d["name"].lower() or d["type"].lower() == kind), None)
    if hit is None:
        raise ToolError(f"I can't see a Spotify device called {name}.")
    return hit["id"]


def _find(query: str, kind: str = "") -> dict:
    """The thing to play: the top hit of `kind`, or Spotify's best match across kinds."""
    params = {"q": query, "type": kind or "track,artist,album,playlist", "limit": 3}
    if not kind:
        params["best_match"] = "true"
    found = _call("GET", "/search", params=params)

    def first(key: str) -> dict | None:
        return next((i for i in (found.get(key) or {}).get("items") or [] if i), None)  # items can be null

    hit = first(f"{kind}s" if kind else "best_match")
    loose = query.lower() in GENRES or query.lower().endswith((" music", " mix", " songs"))
    if not kind and (hit is None or (hit["type"] == "playlist" and not loose)):
        hit = first("tracks") or hit or first("artists") or first("albums") or first("playlists")
    if hit is None:
        raise ToolError(f"Spotify found nothing for {query!r}.")
    return hit


def _by(item: dict) -> str:
    who = item.get("artists") or []
    return f" by {who[0]['name']}" if who else ""


def _is_playing() -> bool:
    return bool(_call("GET", "/me/player").get("is_playing"))


@mcp.tool()
def play(query: str = "", kind: str = "", device: str = "") -> str:
    """Play music. With a query, search and play it; kind is track, artist, album or playlist (leave empty for the best match).
    With no query, resume. device moves playback to "laptop", "phone" or a device name."""
    target = {"params": {"device_id": _device_id(device)}} if device else {}
    if not query:
        if device:
            _call("PUT", "/me/player", json={"device_ids": [target["params"]["device_id"]], "play": True})
            return f"Playing on your {device}."
        try:
            _call("PUT", "/me/player/play", wake="launch")
        except Restricted:
            if not _is_playing():
                raise
            return "Already playing."
        return "Resumed."
    hit = _find(query, kind)
    body = {"uris": [hit["uri"]]} if hit["type"] == "track" else {"context_uri": hit["uri"]}
    _call("PUT", "/me/player/play", wake="launch", json=body, **target)
    who = _by(hit) if hit["type"] in ("track", "album") else ""
    return f"Playing {hit['name']}{who}."


@mcp.tool()
def pause() -> str:
    """Pause playback."""
    try:
        _call("PUT", "/me/player/pause")
    except Restricted:
        if _is_playing():
            raise
        return "Already paused."
    return "Paused."


@mcp.tool()
def next_track() -> str:
    """Skip to the next track."""
    _call("POST", "/me/player/next", wake="device")
    return "Skipped."


@mcp.tool()
def previous_track() -> str:
    """Go back to the previous track."""
    try:
        _call("POST", "/me/player/previous", wake="device")
    except Restricted as exc:
        raise ToolError("There's no previous track to go back to.") from exc
    return "Went back."


@mcp.tool()
def set_volume(percent: int) -> str:
    """Set Spotify's volume, 0 to 100."""
    percent = max(0, min(100, percent))
    _call("PUT", "/me/player/volume", wake="device", params={"volume_percent": percent})
    return f"Spotify volume {percent}%."


@mcp.tool()
def change_volume(direction: str) -> str:
    """Change Spotify's volume: direction is up, down, mute or unmute."""
    global _volume_before_mute
    if direction == "unmute":
        return set_volume(_volume_before_mute)
    now = (_call("GET", "/me/player").get("device") or {}).get("volume_percent")
    if now is None:
        raise ToolError("Nothing is playing on Spotify.")
    if direction == "mute":
        _volume_before_mute = now or _volume_before_mute
        set_volume(0)
        return "Spotify muted."
    return set_volume(now + (10 if direction == "up" else -10))


@mcp.tool()
def shuffle(on: bool) -> str:
    """Turn shuffle on or off."""
    _call("PUT", "/me/player/shuffle", wake="device", params={"state": str(on).lower()})
    return f"Shuffle {'on' if on else 'off'}."


@mcp.tool()
def repeat(mode: str) -> str:
    """Set repeat: track (this song), context (the album or playlist) or off."""
    if mode not in ("track", "context", "off"):
        raise ToolError("Repeat can be track, context or off.")
    _call("PUT", "/me/player/repeat", wake="device", params={"state": mode})
    return {"track": "Repeating this song.", "context": "Repeat on.", "off": "Repeat off."}[mode]


@mcp.tool()
def seek(seconds: int) -> str:
    """Jump to this many seconds into the current track (0 restarts it)."""
    seconds = max(0, seconds)
    _call("PUT", "/me/player/seek", wake="device", params={"position_ms": seconds * 1000})
    return f"Jumped to {seconds // 60}:{seconds % 60:02d}." if seconds else "Starting it again."


@mcp.tool()
def add_to_queue(query: str) -> str:
    """Search for a track and add it to the queue."""
    hit = _find(query, "track")
    _call("POST", "/me/player/queue", wake="launch", params={"uri": hit["uri"]})
    return f"Queued {hit['name']}{_by(hit)}."


@mcp.tool()
def now_playing(brief: bool = False) -> str:
    """What is playing right now, on which device and at what volume (brief leaves those two out)."""
    p = _call("GET", "/me/player", params={"additional_types": "episode"})
    item = p.get("item")
    if not item:
        return "Nothing is playing."
    who = _by(item) or (f" from {item['show']['name']}" if item.get("show") else "")
    said = f"{'Playing' if p.get('is_playing') else 'Paused on'} {item['name']}{who}"
    device = p.get("device")
    return f"{said}." if brief or not device else f"{said} ({device['name']}, volume {device.get('volume_percent')}%)."


@mcp.tool()
def list_devices() -> str:
    """List the devices Spotify can play on."""
    found = _call("GET", "/me/player/devices").get("devices", [])
    names = [f"{d['name']} ({d['type']}{', active' if d['is_active'] else ''})" for d in found]
    return f"Spotify can play on {', '.join(names)}." if names else "No devices. Open the Spotify app."


def warm() -> None:
    """Load the token and open the connection ahead of the first command."""
    if spotify_auth.connected():
        _devices()


if __name__ == "__main__":
    mcp.run()
