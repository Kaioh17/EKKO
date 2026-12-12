"""Spotify connection for the Connections page: status, sign-in, where the
token is stored, a prompt box to test the MCP agent, and the command route
behind the play_media intent (backend/mcp/custom/)."""

import json
import queue
import threading

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.mcp import agent
from backend.mcp.custom import spotify_auth, spotify_command, spotify_server
from routing import execute, progress

router = APIRouter(prefix="/api/spotify", tags=["spotify"])


class ConfigIn(BaseModel):
    client_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9]*$")
    store: str | None = None


class PromptIn(BaseModel):
    prompt: str = Field(min_length=1, max_length=500)


def _status() -> dict:
    cfg = spotify_auth.config()
    return {"connected": spotify_auth.connected(), "client_id": cfg["client_id"], "store": cfg["store"],
            "stores": list(spotify_auth.STORES), "redirect_uri": spotify_auth.REDIRECT_URI}


@router.get("")
def status() -> dict:
    return _status()


@router.put("/config")
def set_config(body: ConfigIn) -> dict:
    try:
        spotify_auth.set_config(body.client_id, body.store)
    except (ValueError, ImportError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return _status()


@router.post("/connect")
def connect() -> dict:
    """Returns the URL for the UI to open in the user's browser."""
    try:
        return {"url": spotify_auth.begin()}
    except (RuntimeError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("", status_code=204)
def disconnect() -> None:
    spotify_auth.clear_token()


# In this process play_media is a function call, not a script (routing/execute.py).
execute.in_process["play_media"] = lambda slots: spotify_command.run(slots["request"])
warm = spotify_server.warm


@router.post("/command")
def command(body: PromptIn) -> StreamingResponse:
    """A music request from another ekko process (the voice listener), as NDJSON:
    {"step": <routing/progress.py event>} lines, then {"done": {handled, ok, message}}.
    handled false means the caller should run its own desktop-app script."""
    events: queue.Queue = queue.Queue()

    def work() -> None:
        progress.sink.set(lambda step: events.put({"step": step}))
        done = {"handled": True, "ok": False, "message": "Something went wrong with Spotify."}
        try:
            result = spotify_command.run(body.prompt)
            done = {"handled": False} if result is None else {"handled": True, "ok": result[0], "message": result[1]}
        finally:
            events.put({"done": done})

    threading.Thread(target=work, daemon=True).start()

    def lines():
        while True:
            event = events.get()
            yield json.dumps(event) + "\n"
            if "done" in event:
                return

    return StreamingResponse(lines(), media_type="application/x-ndjson")


@router.post("/prompt")
def prompt(body: PromptIn) -> dict:
    if not spotify_auth.connected():
        raise HTTPException(400, "Spotify is not connected")
    try:
        return agent.run(body.prompt, multi=True)
    except Exception as exc:
        raise HTTPException(502, f"{type(exc).__name__}: {exc}") from exc
