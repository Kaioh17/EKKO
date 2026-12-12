"""Plain music phrases to a tool call, with no LLM and no imports beyond the
stdlib: routing/route.py uses it to decide what is a music command, and
spotify_command.py to run it.

parse() returns None (not a music command), or a Command whose tool is a
function in spotify_server.py, "open" (just open the app) or "llm" (music, but
it needs a model to understand it). It names a direct tool only when the whole
phrase fits: anything else costs a model call instead of doing the wrong thing.

    python -m backend.mcp.custom.spotify_parse "pause spotify"
"""

import re
import sys
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Command:
    tool: str
    args: dict = field(default_factory=dict)
    player: str | None = None  # "spotify" / "apple_music" when the phrase names one
    multi: bool = False  # several actions: the model may need more than one round

    @property
    def starts_music(self) -> bool:
        """Play and queue are music requests whichever player is set up; the rest only mean Spotify if it is."""
        return self.player is not None or self.tool in ("play", "add_to_queue", "llm")


_PLAYER = re.compile(r"\b(?:(?:on|in|with|using|from|via|through)\s+)?(?:(?:the|my)\s+)*(spotify|apple music|itunes)(?:'s)?(?:\s+app)?\b")
_LEAD = re.compile(r"^(?:hey ekko|ekko|okay|ok|please|can you|could you|would you|will you|go ahead and|just)\b\s*")
_TAIL = re.compile(r"\s*\b(?:for me|for us|please|thank you|thanks)$")
_MULTI = re.compile(r"\b(?:then|after that|and (?:then )?(?:play|queue|pause|skip|shuffle|turn|set|add|repeat|mute))\b"
                    r"|\b(?:two|three|four|five|six|ten|a few|a couple of|\d+) (?:more )?(?:songs|tracks)\b")
_FUZZY = re.compile(r"\b(?:something|anything|whatever|like|similar|that|this|these|those|my|mine|our|another|same|more|new|newest|"
                    r"latest|best|popular|top|random|favou?rite|chill|relaxing|upbeat|sad|happy|recommend|from|music (?:for|to))\b")
_GENERIC = {"", "music", "some music", "a song", "something", "anything", "songs", "it", "the music"}

_THING = r"(?: (?:the |this |my )?(?:music|song|track|playback))"
_ONE = r"(?:song|track|one)"
_TRANSPORT = [(re.compile(p), tool, args) for p, tool, args in (
    (rf"(?:pause{_THING}?|pause it|stop{_THING}?|stop playing{_THING}?|turn off the music)", "pause", {}),
    (rf"(?:resume{_THING}?|unpause{_THING}?|resume it|continue{_THING}|keep playing|play)", "play", {}),
    (rf"(?:(?:skip|next)(?: (?:this|the|that))?(?: {_ONE})?|(?:play |go to |skip to )?(?:the )?next {_ONE})", "next_track", {}),
    (rf"(?:previous|(?:play |go to |go back to )?(?:the )?(?:previous|last) {_ONE}|go back (?:a|one) {_ONE})", "previous_track", {}),
    (r"(?:what(?:'s| is) (?:currently )?playing|what (?:song|track|music) is (?:this|that|playing|currently playing)|"
     r"what(?:'s| is) (?:this|that|the) (?:song|track)|who (?:sings|is singing) (?:this|that)(?: song)?|who(?:'s| is) singing(?: this)?|"
     r"who(?:'s| is) this(?: song)? by|what am i (?:listening to|hearing))(?: right now| now)?", "now_playing", {"brief": True}),
    (r"(?:shuffle(?: (?:on|the music|my music|it))?|(?:turn |switch )?shuffle on|turn on shuffle)", "shuffle", {"on": True}),
    (r"(?:(?:turn |switch )?shuffle off|turn off shuffle|stop shuffling|unshuffle)", "shuffle", {"on": False}),
    (rf"(?:repeat (?:this |the )?{_ONE}|repeat one|loop (?:this|the) {_ONE})", "repeat", {"mode": "track"}),
    (r"(?:repeat (?:this |the )?(?:album|playlist)|repeat on|turn on repeat)", "repeat", {"mode": "context"}),
    (r"(?:repeat off|turn off repeat|turn repeat off|stop repeating)", "repeat", {"mode": "off"}),
    (rf"(?:(?:restart|start over) (?:this|the) {_ONE}|start (?:this|the) {_ONE} (?:over|again))", "seek", {"seconds": 0}),
)]
# Volume is the system's unless Spotify is named.
_VOLUME = [(re.compile(p), direction) for p, direction in (
    (r"(?:(?:set|turn|change|put) )?(?:the )?(?:volume )?(?:to |at )?(\d{1,3})(?: percent|%)?", None),
    (r"(?:turn (?:it )?up(?: the volume)?|(?:turn )?(?:the )?volume up|louder|raise the volume)", "up"),
    (r"(?:turn (?:it )?down(?: the volume)?|(?:turn )?(?:the )?volume down|quieter|lower the volume)", "down"),
    (r"mute", "mute"),
    (r"unmute", "unmute"),
)]
_SEEK = re.compile(r"(?:go|skip|jump|seek) to (?:(\d{1,3}):([0-5]\d)|(\d{1,4}) (seconds?|minutes?))")
_DEVICES = re.compile(r"(?:which|what) (?:devices?|speakers?)\b.*|where can (?:i|you) play.*")
_QUEUE = re.compile(r"queue(?: up)? (.+?)(?: to (?:my |the )?queue)?|add (.+?) to (?:my |the )?queue")
_PLAY = re.compile(r"(?:play|put on|throw on|listen to|i (?:want|wanna|would like) (?:to )?(?:listen to|hear)|i'd like (?:to )?(?:listen to|hear))(?: (.+))?")
_OPEN = re.compile(r"(?:open(?: up)?|launch|start(?: up)?|pull up|fire up)")
_ON_DEVICE = re.compile(r"(?:^| )on (?:my |the )?(laptop|computer|pc|desktop|phone|speakers?|tv|television)$")
_PUT_ON = re.compile(r"put (.+) on")  # only with a player named: "put visual studio code on" is not music
_STARTS = re.compile(r"(?:play|queue|skip|shuffle)\b|(?:pause|resume)(?: the)? (?:music|song)|add .*\bqueue\b")


def clean(text: str) -> tuple[str, str | None]:
    """'Hey ekko, pause Spotify please!' -> ('pause', 'spotify')."""
    t = text.lower().replace("’", "'")
    t = re.sub(r"(?<!\d):|:(?!\d)", " ", re.sub(r"[^\w\s'&%:-]", " ", t))
    t = " ".join(t.split())
    player = None
    if m := _PLAYER.search(t):
        player = "spotify" if m.group(1) == "spotify" else "apple_music"
        t = " ".join(_PLAYER.sub(" ", t).split())
    previous = None
    while previous != t:
        previous = t
        t = _TAIL.sub("", _LEAD.sub("", t)).strip()
    return t, player


def _request(query: str) -> tuple[str, dict]:
    """What to play: ("play", args) when the words are a name, else ("llm", {})."""
    args = {}
    if m := _ON_DEVICE.search(query):
        query, args = query[: m.start()].strip(), {"device": m.group(1)}
    if query in _GENERIC:
        return "play", args
    kind = ""
    if m := re.fullmatch(r"(?:a song|songs|some songs|music|some music|tracks|something) by (.+)", query):
        query, kind = m.group(1), "artist"
    elif m := re.fullmatch(r"(?:the )?(album|playlist|artist) (.+)", query):
        kind, query = m.group(1), m.group(2)
    elif m := re.fullmatch(r"(?:the )?(.+) (album|playlist)", query):
        query, kind = m.group(1), m.group(2)
    query = re.sub(r"^(?:some|the song|the track) ", "", query)
    if _FUZZY.search(query) or query in _GENERIC:
        return "llm", {}
    return "play", {**args, "query": query.replace(" by ", " "), **({"kind": kind} if kind else {})}


def parse(text: str) -> Command | None:
    t, player = clean(text)

    def command(tool: str, args: dict | None = None, multi: bool = False) -> Command:
        return Command(tool, args or {}, player, multi)

    if _MULTI.search(t):
        return command("llm", multi=True) if _STARTS.match(t) else None
    bare = re.sub(r" (?:right )?now$", "", t)
    for pattern, tool, args in _TRANSPORT:
        if pattern.fullmatch(t) or pattern.fullmatch(bare):
            return command(tool, args)
    if player == "spotify":
        for pattern, direction in _VOLUME:
            if m := pattern.fullmatch(bare):
                return command("change_volume", {"direction": direction}) if direction else command("set_volume", {"percent": int(m.group(1))})
    if m := _SEEK.fullmatch(t):
        minutes, seconds, amount, unit = m.groups()
        total = int(minutes) * 60 + int(seconds) if minutes else int(amount) * (60 if unit.startswith("minute") else 1)
        return command("seek", {"seconds": total})
    if _DEVICES.fullmatch(t) and (player == "spotify" or "play" in t):
        return command("list_devices")
    if player and (t == "" or _OPEN.fullmatch(t)):
        return command("open")
    if m := _QUEUE.fullmatch(t):
        query = m.group(1) or m.group(2)
        if _FUZZY.search(query) or query in _GENERIC:
            return command("llm")
        return command("add_to_queue", {"query": query.replace(" by ", " ")})
    if m := _PLAY.fullmatch(t) or (player and _PUT_ON.fullmatch(t)):
        return command(*_request((m.group(1) or "").strip()))
    return None


if __name__ == "__main__":
    print(parse(" ".join(sys.argv[1:])))
