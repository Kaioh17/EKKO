"""Daily briefing: settings validation, section order/on-off, plain vs LLM
narration and token accounting. Network and LLM are stubbed."""

import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.schemas.settings import BriefingSettings
from paths import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import daily_briefing as db  # noqa: E402
import system_metrics  # noqa: E402

NEWS = [
    {"id": "1", "title": "Big model ships", "url": "https://a.test/1", "points": 90, "topic": "AI"},
    {"id": "2", "title": "Tiny tool", "url": "https://a.test/2", "points": 10, "topic": "new tools"},
]
STOCKS = [
    {"ticker": "SPY", "price": 500.0, "change_pct": 1.234, "headlines": ["SPY rallies"], "error": None},
    {"ticker": "GC=F", "price": 2000.0, "change_pct": -0.5, "headlines": [], "error": None},
    {"ticker": "DEAD", "price": None, "change_pct": None, "headlines": [], "error": "delisted"},
]


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(db, "fetch_all_news", lambda *a, **k: NEWS)
    monkeypatch.setattr(db, "fetch_all_stocks", lambda *a, **k: STOCKS)


def test_settings_defaults_and_validation():
    cfg = BriefingSettings()
    assert [s.id for s in cfg.sections] == ["system", "news", "stocks"]
    assert BriefingSettings(tickers=[" spy", "SPY", ""]).tickers == ["SPY"]
    only_stocks = BriefingSettings(sections=[{"id": "stocks", "enabled": False}])
    assert [s.id for s in only_stocks.sections] == ["stocks", "system", "news"]  # missing ids appended
    with pytest.raises(ValidationError):
        BriefingSettings(extra_tabs=["javascript:alert(1)"])
    with pytest.raises(ValidationError):
        BriefingSettings(sections=[{"id": "news"}, {"id": "news"}])


def test_plain_mode_orders_sections_and_uses_no_llm(stub, monkeypatch):
    monkeypatch.setattr(db, "ask_json", lambda *a, **k: pytest.fail("plain mode must not call the LLM"))
    cfg = BriefingSettings(
        mode="plain",
        sections=[{"id": "stocks"}, {"id": "news"}, {"id": "system", "enabled": False}],
        ticker_names={"GC=F": "gold"},
    )
    result = db.build(cfg)
    assert [s["id"] for s in result["sections"]] == ["stocks", "news"]
    assert result["usage"] is None
    stocks, news = result["sections"]
    assert stocks["spoken"] == "Here's your stock watchlist: SPY is up 1.2 percent and gold is down 0.5 percent."  # no DEAD
    three = [{"ticker": t, "price": 1.0, "change_pct": 1.0} for t in "ABC"]
    assert db.stocks_spoken(cfg, three).endswith(": A is up 1.0 percent, B is up 1.0 percent, and C is up 1.0 percent.")
    assert db.stocks_spoken(cfg, three[:1]) == "On your watchlist: A is up 1.0 percent."
    assert news["spoken"] == "Here's what's happening: Big model ships Also, Tiny tool"
    assert news["payload"]["read"] == 2


def test_system_section_is_voice_only(stub, monkeypatch):
    monkeypatch.setattr(system_metrics, "briefing_report", lambda cfg: {"metrics": [], "summary": "ok"})
    cfg = BriefingSettings(mode="plain")
    assert [s["id"] for s in db.build(cfg)["sections"]] == ["news", "stocks"]
    with_system = db.build(cfg, system=True)
    assert [s["id"] for s in with_system["sections"]] == ["system", "news", "stocks"]


def test_llm_mode_narrates_counts_tokens_and_falls_back(stub, monkeypatch):
    calls = []

    def fake(prompt, system, label, required, start=None, timeout=None):
        calls.append(label)
        if "news" in label:
            parsed = {"items": [{"id": "1", "summary": "A big model just shipped."}]}
        else:
            parsed = {"items": [{"ticker": "SPY", "commentary": "Steady."}]}
        return parsed, {"provider": "gemini", "model": "m", "usage": {"promptTokenCount": 100, "candidatesTokenCount": 20}}

    monkeypatch.setattr(db, "ask_json", fake)
    cfg = BriefingSettings(mode="llm", audible_news_count=1)
    result = db.build(cfg)
    assert sorted(calls) == ["[briefing news]", "[briefing stocks]"]
    assert result["usage"] == {"calls": 2, "input": 200, "output": 40, "approx": False, "models": ["gemini/m"]}
    news = next(s for s in result["sections"] if s["id"] == "news")
    assert news["spoken"] == "Top story: A big model just shipped."
    assert "~240 tokens" in db.usage_note(result["usage"])

    def boom(*a, **k):
        raise RuntimeError("all providers down")

    monkeypatch.setattr(db, "ask_json", boom)
    degraded = db.build(cfg)
    assert degraded["usage"] is None
    assert next(s for s in degraded["sections"] if s["id"] == "news")["spoken"] == "Top story: Big model ships"


def test_missing_provider_usage_is_estimated(stub, monkeypatch):
    monkeypatch.setattr(db, "ask_json", lambda *a, **k: ({"items": [{"id": "1", "summary": "x"}]}, {"provider": "p", "model": "m", "usage": {}}))
    cfg = BriefingSettings(mode="llm", sections=[{"id": "news"}, {"id": "system", "enabled": False}, {"id": "stocks", "enabled": False}])
    usage = db.build(cfg)["usage"]
    assert usage["approx"] is True and usage["input"] > 0


def test_chat_markdown_is_text_only(stub):
    cfg = BriefingSettings(mode="plain", chat_news_items=1)
    text = db.render_markdown(db.build(cfg), cfg)
    assert "[Big model ships](https://a.test/1)" in text and "Tiny tool" not in text
    assert "| SPY | 500.00 | +1.23% |" in text and "DEAD" not in text
    assert "tokens" not in text


# --- voice: compiled data, streamed narration, watchlist follow-up ---

def test_stocks_spoken_is_values_only_reasons_stay_on_screen(stub, monkeypatch):
    monkeypatch.setattr(db, "ask_json", lambda *a, **k: ({"items": [{"ticker": "SPY", "commentary": "Steady."}]}, {"provider": "p", "model": "m", "usage": {}}))
    sections = {s["id"]: s for s in db.build(BriefingSettings(mode="llm"))["sections"]}
    assert "Steady." not in sections["stocks"]["spoken"]
    takes = {i["ticker"]: i["take"] for i in sections["stocks"]["payload"]["items"]}
    assert takes["SPY"] == "Steady." and takes["GC=F"] == db.NO_REASON and takes["DEAD"] == ""


def test_enrich_news_never_drops_a_story(monkeypatch):
    monkeypatch.setattr(db, "_article_text", lambda url, timeout: "" if url.endswith("/2") else "Full article.")
    monkeypatch.setattr(db, "_hn_comments", lambda sid, timeout: ["Nice."] if sid == "1" else [])
    items = [dict(n) for n in NEWS]
    db.enrich_news(items)
    assert [(i["title"], i["article"], i["comments"]) for i in items] == [
        ("Big model ships", "Full article.", ["Nice."]),
        ("Tiny tool", "", []),
    ]


def test_deep_news_only_enriches_the_spoken_stories(stub, monkeypatch):
    seen = []
    monkeypatch.setattr(db, "enrich_news", lambda items, timeout=8.0: seen.append([i["id"] for i in items]))
    cfg = BriefingSettings(mode="plain", audible_news_count=1)
    db.build(cfg, deep_news=True)
    db.build(cfg)
    assert seen == [["1"]]


def test_narration_is_one_call_for_one_block(stub, monkeypatch):
    calls = []

    def fake(prompt, system, label, required, start=None, timeout=None):
        calls.append((required, prompt))
        parsed = {"narration": "Good morning. Big model ships."} if required == "narration" else {"items": []}
        return parsed, {"provider": "p", "model": "m", "usage": {}}

    monkeypatch.setattr(db, "ask_json", fake)
    cfg = BriefingSettings(mode="llm", audible_news_count=1)
    result = db.build(cfg, narrate_news=False)
    usage = db._Usage()
    assert db.narrate_briefing(cfg, result, usage) == "Good morning. Big model ships."
    assert usage.calls == 1
    assert calls[-1][0] == "narration" and "about 150 words" in calls[-1][1]  # regular is the default length

    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(db, "ask_json", boom)
    assert "Top story: Big model ships" in db.narrate_briefing(cfg, result, db._Usage())  # plain wording, not silence


def test_narration_payload_and_followup(stub, monkeypatch):
    monkeypatch.setattr(db, "ask_json", lambda *a, **k: ({"items": [{"ticker": "SPY", "commentary": "Rate hopes."}]}, {"provider": "p", "model": "m", "usage": {}}))
    cfg = BriefingSettings(mode="llm", narration_length="long")
    monkeypatch.setattr(system_metrics, "briefing_report", lambda cfg: {"summary": "System's fine.", "metrics": [{"name": "CPU", "detail": "CPU 95%", "flagged": True}]})
    result = db.build(cfg, system=True, narrate_news=False)
    data = db.narration_payload(cfg, result)
    assert list(data) == ["system_health", "tech_news", "watchlist_values"]  # section order
    assert data["system_health"]["flagged"] == ["CPU 95%"] and len(data["tech_news"]) == cfg.audible_news_count
    assert db.watchlist_followup(cfg, result) == cfg.speak_watchlist_followup
    assert db.watchlist_followup(cfg, {**result, "mode": "plain"}) is None


@pytest.mark.parametrize("legacy", [True, False])
def test_a_briefing_is_remembered_without_system_health(stub, monkeypatch, tmp_path, legacy):
    """Both narrations, through main(): saved once, and before the listener is told it can take questions."""
    from memory import day_log

    def fake(prompt, system, label, required, start=None, timeout=None):
        parsed = {"narration": "Good morning."} if required == "narration" else {"items": [{"ticker": "SPY", "commentary": "Rate hopes."}]}
        return parsed, {"provider": "p", "model": "m", "usage": {}}

    speaker = FakeSpeaker()
    speaker.finish = lambda: time.sleep(0.2)
    saved = []
    monkeypatch.setattr(db, "ask_json", fake)
    monkeypatch.setattr(db, "Speaker", lambda proc=None: speaker)
    monkeypatch.setattr(db, "load_config", lambda: BriefingSettings(legacy_window=legacy, open_tabs=False))
    monkeypatch.setattr(system_metrics, "briefing_report", lambda cfg: {"summary": "Heads up, disk space is low.", "metrics": []})
    monkeypatch.setattr(db.ekko_ui, "push_report", lambda *a, **k: None)
    monkeypatch.setattr(db, "signal_narration_done", lambda *a, **k: saved.append(len(list(tmp_path.glob("*.jsonl")))))
    real = day_log.record_turn
    monkeypatch.setattr(day_log, "record_turn", lambda *a, **k: real(*a, **k, directory=tmp_path))
    db.main()
    assert saved == [1]
    (turn,) = day_log.recent_turns(directory=tmp_path)
    text = turn["assistant"]
    assert "[Big model ships](https://a.test/1)" in text and "Tiny tool" in text
    assert "| SPY | 500.00 | +1.23% | Rate hopes. |" in text
    assert "disk space" not in text
    assert ("Good morning." in text) is not legacy


# --- everything at once, spoken in order ---

class FakeSpeaker:
    """Finishes each line the moment it is said; `silence` is what silent_for() reports."""

    def __init__(self, silence=0.0):
        self.said, self.silence = [], silence

    def say(self, text, label):
        self.said.append(label)

    def silent_for(self):
        return self.silence


def _topic(fetch, enrich=None, speak_waits=False):
    """A section the way someone adding one would write it."""
    return db.Section(
        "Extra", "extra", "Checking extra", fetch, lambda run, got, extra: ({"got": got}, f"{got} {extra or 'plain'}"),
        lambda cfg, payload: payload["got"], lambda section: ("extra", section["spoken"]), enrich, speak_waits,
    )


def _cfg(*ids):
    return BriefingSettings().model_copy(update={"sections": [SimpleNamespace(id=i, enabled=True) for i in ids]})


def test_a_new_topic_is_one_row_and_sections_run_at_the_same_time(monkeypatch):
    together = threading.Barrier(3, timeout=5)  # passes only if all three fetches are running at once
    rows = {i: _topic(lambda run, i=i: (together.wait(), i)[1], lambda run, got: "enriched") for i in ("a", "b", "c")}
    monkeypatch.setattr(db, "SECTIONS", rows)
    result = db.build(_cfg("c", "a", "b"))
    assert [s["spoken"] for s in result["sections"]] == ["c enriched", "a enriched", "b enriched"]
    assert db.render_markdown(result, None).endswith("c\n\na\n\nb")
    assert db.narration_payload(None, result) == {"extra": "b enriched"}


def test_a_slow_model_gives_the_plain_wording_and_a_slow_fetch_goes_last(monkeypatch):
    release = threading.Event()
    rows = {
        "slow_fetch": _topic(lambda run: release.wait(5) and "late"),
        "slow_model": _topic(lambda run: "story", lambda run, got: release.wait(5) and "enriched", speak_waits=True),
        "broken": _topic(lambda run: 1 / 0),
        "quick": _topic(lambda run: "quick"),
    }
    monkeypatch.setattr(db, "SECTIONS", rows)
    cards = []
    run = db.Run(_cfg(*rows), on_card=lambda s: cards.append(s["spoken"]))
    speaker = FakeSpeaker(silence=db.LATE_AFTER_S)
    said = db.speak_sections(run, speaker, lambda s: s["id"] == "quick" and release.set())
    assert said == ["story plain", "quick plain", "late plain"]
    assert [s["id"] for s in run.result()["sections"]] == ["slow_fetch", "slow_model", "quick"]
    assert "story enriched" in cards  # the card still gets the model's sentence


def test_order_holds_while_nothing_is_late(monkeypatch):
    release = threading.Event()
    rows = {"first": _topic(lambda run: "first", lambda run, got: release.wait(5) and "enriched", speak_waits=True), "second": _topic(lambda run: "second")}
    monkeypatch.setattr(db, "SECTIONS", rows)
    threading.Timer(0.2, release.set).start()
    assert db.speak_sections(db.Run(_cfg(*rows)), FakeSpeaker()) == ["first enriched", "second plain"]


def test_a_fetch_that_never_returns_does_not_stop_the_briefing(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(db, "SECTIONS", {"hung": _topic(lambda run: release.wait(5)), "quick": _topic(lambda run: "quick")})
    assert db.speak_sections(db.Run(_cfg("hung", "quick")), FakeSpeaker(silence=db.GIVE_UP_AFTER_S)) == ["quick plain"]
    release.set()


def test_steps_reach_the_chat_but_streamed_replies_do_not_mix(monkeypatch):
    from llm_fallback.brain.transport import delta_sink
    from routing import progress

    inside = []
    monkeypatch.setattr(db, "SECTIONS", {"a": _topic(lambda run: inside.append(delta_sink.get()) or "a")})
    steps = []
    tokens = progress.sink.set(steps.append), delta_sink.set(lambda d: None)
    try:
        db.build(_cfg("a"))
    finally:
        progress.sink.reset(tokens[0])
        delta_sink.reset(tokens[1])
    assert [s["state"] for s in steps] == ["running", "done"] and inside == [None]


def test_a_hung_ticker_costs_the_timeout_and_an_error_row(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(db, "fetch_stock", lambda t, *a: release.wait(5) if t == "HUNG" else {"ticker": t, "headlines": [], "price": 1.0})
    began = time.perf_counter()
    rows = db.fetch_all_stocks(["HUNG", "SPY"], timeout=0.2)
    assert time.perf_counter() - began < 2
    assert [(r["ticker"], r["price"]) for r in rows] == [("HUNG", None), ("SPY", 1.0)] and "no answer" in rows[0]["error"]
    release.set()


def test_search_runs_only_for_tickers_without_news(monkeypatch):
    import web_scraping

    asked = []
    monkeypatch.setattr(web_scraping, "available", lambda: True)
    monkeypatch.setattr(web_scraping, "search", lambda q, **k: asked.append(q) or SimpleNamespace(hits=[]))
    stocks = [{"ticker": t, "price": p, "change_pct": 1, "news": n} for t, p, n in (("A", 1, ["x"]), ("B", 1, []), ("C", None, []))]
    db.add_search_news(BriefingSettings(reasons_use_search=True), stocks)
    assert asked == ["why is B up today"]


def test_system_report_reads_only_the_chosen_metrics(monkeypatch):
    got = {"cpu": {"load": 80, "detail": "CPU load: 80%"}, "network": {"connected": True, "detail": "Network: connected"}}
    monkeypatch.setattr(system_metrics, "_GETTERS", {k: lambda k=k: got[k] for k in got})
    cfg = BriefingSettings(system_metrics=["network", "cpu"], cpu_high_percent=75)
    report = system_metrics.briefing_report(cfg)
    assert report["summary"] == "Heads up, CPU is under heavy load, 80 percent."
    assert [(m["name"], m["flagged"]) for m in report["metrics"]] == [("CPU", True), ("Network", False)]
    assert system_metrics.briefing_report(BriefingSettings(system_metrics=[])) == {"summary": "System's fine.", "metrics": []}


def test_parallel_model_calls_keep_the_spend_total(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from llm_fallback.brain.logging import load_usage_summary, update_usage_summary

    path = tmp_path / "usage_summary.json"
    with ThreadPoolExecutor(10) as pool:
        list(pool.map(lambda _: update_usage_summary({"in": 2}, {"cost_usd": 1}, 0.1, "t", path), range(50)))
    total = load_usage_summary(path)
    assert (total["total_calls"], total["usage_totals"]["in"], total["extras_totals"]["cost_usd"]) == (50, 100, 50)


# --- the speech process ---

def _speaker(code):
    return db.Speaker(subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True))


def test_speaker_waits_for_every_line_and_survives_a_dead_process():
    speaker = _speaker(
        "import sys, time\nprint('READY', flush=True)\n"
        "for line in sys.stdin:\n  time.sleep(.2)\n  print('AUDIO {\"start\": 1, \"end\": 2}', flush=True)"
    )
    speaker.say("one", "a")
    speaker.say("two", "b")
    began = time.perf_counter()
    speaker.finish()
    assert time.perf_counter() - began > 0.3 and not speaker._waiting

    dead = _speaker("print('voice model not found')")
    dead._proc.wait(10)
    dead.say("one", "a")
    dead.finish()  # returns
    assert dead.silent_for() >= 0


def test_speak_lines_synthesizes_the_next_line_while_one_plays(monkeypatch, capsys):
    from feedback import speech

    second_made, played = threading.Event(), []

    def synthesize(voice, text):
        if text == "bad":
            raise ValueError("boom")
        if text == "two":
            second_made.set()
        return text, 1

    def play(audio, rate, on_start=None):
        on_start()
        if audio == "one":
            assert second_made.wait(5)
        played.append(audio)

    monkeypatch.setattr(speech, "synthesize", synthesize)
    monkeypatch.setattr(speech, "play", play)
    speech.speak_lines(object(), [json.dumps(t) for t in ("one", "two", "bad", "three")])
    out = [line for line in capsys.readouterr().out.splitlines() if not line.startswith("[speech]")]
    assert played == ["one", "two", "three"]
    assert out[0] == "READY" and [json.loads(line[6:])["start"] is None for line in out[1:]] == [False, False, True, False]


# --- API: settings route, the handler mirror, the preview button ---

def test_briefing_settings_api_and_mirror(client):
    from conftest import AUTH, DATA_DIR

    body = client.get("/api/settings/briefing", headers=AUTH).json()
    assert body["mode"] == "llm" and [s["id"] for s in body["sections"]] == ["system", "news", "stocks"]

    r = client.patch(
        "/api/settings/briefing",
        headers=AUTH,
        json={"cpu_high_percent": 75, "system_metrics": ["cpu", "disk"], "deliver": "sandbox", "speak_handoff": "Here we go."},
    )
    assert r.status_code == 200, r.text
    mirror = json.loads((DATA_DIR / "backend" / "briefing_mirror.json").read_text(encoding="utf-8"))
    assert (mirror["cpu_high"], mirror["deliver"], mirror["speak_handoff"]) == (75, "sandbox", "Here we go.")

    assert client.patch("/api/settings/briefing", headers=AUTH, json={"extra_tabs": ["ftp://x"]}).status_code == 422
    assert client.patch("/api/settings/briefing", headers=AUTH, json={"audible_news_count": 99}).status_code == 422
    client.patch("/api/settings/briefing", headers=AUTH, json={"mode": "plain", "deliver": "both"})
    assert json.loads((DATA_DIR / "backend" / "briefing_mirror.json").read_text(encoding="utf-8"))["deliver"] == "sandbox"  # plain = silent
    client.post("/api/settings/briefing/reset", headers=AUTH)
    assert json.loads((DATA_DIR / "backend" / "briefing_mirror.json").read_text(encoding="utf-8"))["cpu_high"] == 90


def test_preview_endpoint_applies_mode_override(client, stub, monkeypatch):
    from conftest import AUTH

    monkeypatch.setattr(db, "ask_json", lambda *a, **k: pytest.fail("plain preview must not call the LLM"))
    r = client.post("/api/briefing/preview", headers=AUTH, json={"mode": "plain"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "plain" and body["usage"] is None
    assert [s["id"] for s in body["sections"]] == ["news", "stocks"]
