"""The Spotify fast path, no network: what parses, what is claimed from the
router, how failures sound, and that a command never runs twice."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from backend.mcp import agent
from backend.mcp.custom import spotify_auth as sa
from backend.mcp.custom import spotify_command, spotify_server
from backend.mcp.custom.spotify_parse import parse
from routing import execute, progress
from routing.bundle import IntentBundle
from tests.conftest import AUTH


@pytest.fixture(autouse=True)
def _data(tmp_path, monkeypatch):
    monkeypatch.setattr(sa, "_CONFIG", tmp_path / "spotify.json")
    monkeypatch.setattr(sa, "_TOKEN_FILE", tmp_path / "tok.json")
    sa.forget()


DIRECT = {
    "pause": ("pause", {}),
    "Pause the music, please": ("pause", {}),
    "hey ekko pause spotify": ("pause", {}),
    "stop the music": ("pause", {}),
    "resume": ("play", {}),
    "skip": ("next_track", {}),
    "skip this song": ("next_track", {}),
    "next song": ("next_track", {}),
    "previous song": ("previous_track", {}),
    "go back a song": ("previous_track", {}),
    "what's playing?": ("now_playing", {"brief": True}),
    "what song is playing right now": ("now_playing", {"brief": True}),
    "who sings this": ("now_playing", {"brief": True}),
    "shuffle on": ("shuffle", {"on": True}),
    "turn off shuffle": ("shuffle", {"on": False}),
    "repeat this song": ("repeat", {"mode": "track"}),
    "restart the song": ("seek", {"seconds": 0}),
    "go to 1:30": ("seek", {"seconds": 90}),
    "set spotify volume to 40": ("set_volume", {"percent": 40}),
    "turn spotify up": ("change_volume", {"direction": "up"}),
    "mute spotify": ("change_volume", {"direction": "mute"}),
    "which devices can spotify play on": ("list_devices", {}),
    "play hotline bling": ("play", {"query": "hotline bling"}),
    "can you play drake on spotify": ("play", {"query": "drake"}),
    "play the album views by drake": ("play", {"query": "views drake", "kind": "album"}),
    "play songs by billie eilish": ("play", {"query": "billie eilish", "kind": "artist"}),
    "play some jazz": ("play", {"query": "jazz"}),
    "put on some music": ("play", {}),
    "play on my laptop": ("play", {"device": "laptop"}),
    "queue hotline bling": ("add_to_queue", {"query": "hotline bling"}),
    "add asake to my queue": ("add_to_queue", {"query": "asake"}),
    "open spotify": ("open", {}),
    "put apple music on": ("play", {}),
}
NEEDS_A_MODEL = ["play something like drake", "play that song from arcane", "play my liked songs", "play the new album by rema",
                 "play a chill song", "add this to my queue", "queue three songs by drake then play hello", "play drake and shuffle"]
NOT_MUSIC = ["how do i play chess", "how do i cancel my spotify subscription", "is spotify down", "set the volume to 40", "mute",
             "turn it down", "put visual studio code on", "pause the timer and set an alarm", "open chrome", "stop listening", "add a meeting to my calendar", "what time is it", "restart"]


@pytest.mark.parametrize("text,expected", DIRECT.items())
def test_direct_commands(text, expected):
    got = parse(text)
    assert got and (got.tool, got.args) == expected


@pytest.mark.parametrize("text", NEEDS_A_MODEL)
def test_fuzzy_and_compound_requests_are_never_a_direct_command(text):
    assert parse(text).tool == "llm"


@pytest.mark.parametrize("text", NOT_MUSIC)
def test_other_requests_are_left_alone(text):
    assert parse(text) is None


def test_transport_is_only_claimed_when_it_reaches_spotify(monkeypatch):
    monkeypatch.setattr(spotify_command, "_wants_spotify", lambda player: True)
    assert spotify_command.claims("play drake") and not spotify_command.claims("pause")
    assert spotify_command.run("play drake") is None  # signed out: the desktop script takes it
    monkeypatch.setattr(sa, "connected", lambda: True)
    assert spotify_command.claims("pause")


def _spotify(monkeypatch, status, body=None, playing=False):
    def send(method, path, **kw):
        if method == "GET":
            return httpx.Response(200, json={"is_playing": playing})
        return httpx.Response(status, json=body or {})

    monkeypatch.setattr(spotify_server, "_send", send)


@pytest.mark.parametrize("status,body,said", [
    (403, {"error": {"message": "Player command failed: Premium required", "reason": "PREMIUM_REQUIRED"}}, "needs Premium"),
    (403, {"error": {"message": "Player command failed: Restriction violated", "reason": "UNKNOWN"}}, "won't skip"),
    (429, None, "busy"),
    (502, None, "having trouble"),
    (400, None, "error 400"),
])
def test_errors_are_sentences_without_urls(monkeypatch, status, body, said):
    _spotify(monkeypatch, status, body)
    with pytest.raises(spotify_server.ToolError) as exc:
        spotify_server.next_track()
    assert "http" not in str(exc.value)
    assert said in str(exc.value) or (status == 403 and "won't" in str(exc.value))


def test_pausing_when_paused_is_not_an_error_or_a_premium_problem(monkeypatch):
    restricted = {"error": {"message": "Player command failed: Restriction violated"}}
    _spotify(monkeypatch, 403, restricted, playing=False)
    assert spotify_server.pause() == "Already paused."
    _spotify(monkeypatch, 403, restricted, playing=True)
    with pytest.raises(spotify_server.ToolError):
        spotify_server.pause()


def test_pause_with_no_device_does_not_wake_one(monkeypatch):
    _spotify(monkeypatch, 404)
    monkeypatch.setattr(spotify_server, "_wake_device", lambda **kw: pytest.fail("woke a device to pause it"))
    with pytest.raises(spotify_server.ToolError, match="Nothing is playing"):
        spotify_server.pause()


def test_best_match_playlist_only_for_genres(monkeypatch):
    playlist, track = {"type": "playlist", "name": "Hell0"}, {"type": "track", "name": "Hello"}
    monkeypatch.setattr(spotify_server, "_call", lambda *a, **kw: {"best_match": {"items": [playlist]}, "tracks": {"items": [None, track]}})
    assert spotify_server._find("hello") == track
    assert spotify_server._find("jazz") == playlist


def test_one_refresh_for_concurrent_callers(monkeypatch):
    sa.save_token({"access_token": "old", "expires_at": 0, "refresh_token": "r"})
    made = []

    def request(**form):
        made.append(form)
        time.sleep(0.05)
        return {"access_token": "new", "expires_at": 9e12, "refresh_token": "r2"}

    monkeypatch.setattr(sa, "_token_request", request)
    threads = [threading.Thread(target=sa.access_token) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(made) == 1 and sa.access_token() == "new"


def test_an_expired_sign_in_disconnects(monkeypatch):
    sa.save_token({"access_token": "old", "expires_at": 0, "refresh_token": "r"})

    def request(**form):
        response = httpx.Response(400, json={"error": "invalid_grant"}, request=httpx.Request("POST", sa.TOKEN_URL))
        response.raise_for_status()

    monkeypatch.setattr(sa, "_token_request", request)
    with pytest.raises(RuntimeError, match="Reconnect"):
        sa.access_token()
    assert not sa.connected()


def _model(monkeypatch, *replies):
    seen = iter(replies)
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr(agent, "_generate", lambda *a: {"parts": next(seen)})
    monkeypatch.setattr(agent, "_use", lambda name, args: (True, f"did {name}."))


def test_an_action_takes_one_model_call(monkeypatch):
    _model(monkeypatch, [{"functionCall": {"name": "play", "args": {}}}])
    assert agent.run("play something calm")["reply"] == "did play."


def test_a_question_or_compound_request_goes_round_again(monkeypatch):
    call = [{"functionCall": {"name": "now_playing", "args": {}}}]
    _model(monkeypatch, call, [{"text": "Yes, that's Drake."}])
    assert agent.run("is this drake")["reply"] == "Yes, that's Drake."
    _model(monkeypatch, [{"functionCall": {"name": "play", "args": {}}}], [{"text": "All done."}])
    assert agent.run("queue then play", multi=True)["reply"] == "All done."


def test_tools_run_through_the_mcp_server_and_report_errors(monkeypatch):
    def send(method, path, **kw):
        return httpx.Response(429)

    monkeypatch.setattr(spotify_server, "_send", send)
    assert agent._use("next_track", {}) == (False, "Spotify is busy. Try again in a moment.")
    assert {d["name"] for d in agent._declarations()} >= {"play", "seek", "repeat"}


def test_a_busy_model_is_asked_again(monkeypatch):
    answers = iter([503, 200])

    class Client:
        def post(self, url, **kw):
            return httpx.Response(next(answers), json={"candidates": [{"content": {"parts": []}}]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(sa, "http", lambda: Client())
    waited: list = []
    monkeypatch.setattr(agent.time, "sleep", waited.append)
    assert agent._generate("m", "k", []) == {"parts": []}
    assert waited == [agent.BACKOFF_S]


def test_a_stalled_model_call_is_overtaken(monkeypatch):
    delays = iter([2.0, 0.0])

    class Client:
        def post(self, url, **kw):
            delay = next(delays)
            time.sleep(delay)
            content = {"parts": [{"text": "slow" if delay else "quick"}]}
            return httpx.Response(200, json={"candidates": [{"content": content}]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(sa, "http", lambda: Client())
    monkeypatch.setattr(agent, "HEDGE_S", 0.05)
    assert agent._generate("m", "k", [])["parts"][0]["text"] == "quick"


def _bundle(text="pause"):
    return IntentBundle.matched(transcript=text, intent="play_media", score=1.0, matched_example="", handler="play_media",
                                slots={"request": text})


@pytest.fixture
def no_script(monkeypatch):
    ran = []
    monkeypatch.setattr(execute, "_run", lambda *a: ran.append(a) or (0, "script ran\n", ""))
    monkeypatch.setattr(execute, "in_process", {})
    return ran


def test_execute_calls_the_function_in_the_backend(no_script):
    execute.in_process["play_media"] = lambda slots: (False, "Nothing is playing on Spotify.")
    result = execute.execute(_bundle())
    assert not no_script and result.exit_code == 4 and execute.spoken_override(result) == "Nothing is playing on Spotify."
    execute.in_process["play_media"] = lambda slots: None  # not Spotify's: the script runs
    assert execute.execute(_bundle()).stdout == "script ran\n"


def _backend(monkeypatch, status, lines):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.end_headers()
            self.wfile.write("".join(json.dumps(x) + "\n" for x in lines).encode())

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("EKKO_BACKEND_URL", f"http://127.0.0.1:{server.server_port}")
    return server


def test_the_listener_asks_the_backend_and_relays_steps(monkeypatch, no_script):
    server = _backend(monkeypatch, 200, [{"step": {"id": "s"}}, {"done": {"handled": True, "ok": True, "message": "Paused."}}])
    steps: list = []
    token = progress.sink.set(steps.append)
    try:
        result = execute.execute(_bundle())
    finally:
        progress.sink.reset(token)
        server.shutdown()
    assert not no_script and execute.spoken_override(result) == "Paused." and {"id": "s"} in steps


@pytest.mark.parametrize("status,lines,script_runs", [
    (422, [], True),  # rejected before running: safe to fall back
    (500, [], False),
    (200, [{"step": {"id": "s"}}], False),  # cut off midway: the skip may have happened
])
def test_a_sent_command_is_never_run_again_by_the_script(monkeypatch, no_script, status, lines, script_runs):
    server = _backend(monkeypatch, status, lines)
    try:
        execute.execute(_bundle("skip"))
    finally:
        server.shutdown()
    assert bool(no_script) == script_runs


def test_no_backend_falls_back_to_the_script(monkeypatch, no_script):
    monkeypatch.setenv("EKKO_BACKEND_URL", "http://127.0.0.1:1")
    execute.execute(_bundle())
    assert no_script


def test_command_route(client, monkeypatch):
    monkeypatch.setattr(spotify_command, "run", lambda text: (True, "Paused."))
    lines = client.post("/api/spotify/command", json={"prompt": "pause"}, headers=AUTH).text.splitlines()
    assert json.loads(lines[-1])["done"] == {"handled": True, "ok": True, "message": "Paused."}
    assert client.post("/api/spotify/command", json={"prompt": ""}, headers=AUTH).status_code == 422
    assert client.post("/api/spotify/command", json={"prompt": "x"}).status_code == 403
