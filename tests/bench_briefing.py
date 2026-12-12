"""Replays the daily briefing with measured stage costs and prints the silences.

Runs the real main() and build() from scripts/daily_briefing.py. Only the edges
are faked (fetches, search, model, cards, the speech process), each one sleeping
for what it cost on 2026-12-12. Silent, free and offline, and not a pytest file:

    pvenv/Scripts/python.exe -B tests/bench_briefing.py

Times start at main(), about 1 s after the handler began. See docs/BRIEFING_SPEED_PLAN.md.
"""

import contextlib
import io
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ["EKKO_DATA_DIR"] = tempfile.mkdtemp(prefix="ekko-bench-")  # never the real settings or logs
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import daily_briefing as db
import system_metrics
import web_scraping
from backend.schemas.settings import BriefingSettings

SPEED = 5  # the replay runs this many times faster than real life
TICKERS = ["AMPX", "GC=F", "NVDA", "ANT"]

# Seconds. `voice` is when the speech process is ready, `synthesis` what each section then needs.
TYPICAL = {
    "system": 0.5, "news": 0.8, "prices": 0.5, "search": 0.6, "model_news": 1.1, "model_stocks": 0.8,
    "voice": 2.0, "synthesis": 0.5, "headlines": True, "extra": {},
}
SCENARIOS = {
    "typical": {},
    "no Yahoo headlines": {"headlines": False},
    "slow news model (7.9 s)": {"model_news": 7.9},
    "slow stocks model (26.5 s)": {"model_stocks": 26.5},
    "news model hangs (45 s)": {"model_news": 45.0},
    "slow news fetch (8 s)": {"news": 8.0},
    "two more topics": {"extra": {"weather": (1.0, 1.0), "calendar": (8.0, 0.0)}},  # fetch, model
}
AUDIO = {"system": 1.1, "news": 12.0, "stocks": 14.2, "weather": 5.0, "calendar": 5.0}


def replay(overrides: dict) -> dict:
    cost = {**TYPICAL, **overrides}
    began = time.perf_counter()
    now = lambda: (time.perf_counter() - began) * SPEED  # noqa: E731
    sleep = lambda seconds: time.sleep(max(0.0, seconds) / SPEED)  # noqa: E731
    audio, searches, out = {}, [], {}

    def news(*a, **k):
        sleep(cost["news"])
        return [{"id": str(i), "title": f"Story {i}", "url": f"https://a.test/{i}", "points": 9 - i, "topic": "AI"} for i in range(5)]

    def stocks(*a, **k):
        sleep(cost["prices"])
        found = [{"title": "Why it moved", "summary": ""}] if cost["headlines"] else []
        return [{"ticker": t, "price": 10.0, "change_pct": 1.0, "headlines": [n["title"] for n in found], "news": list(found), "error": None} for t in TICKERS]

    def search(*a, **k):
        searches.append(1)
        sleep(cost["search"])
        return SimpleNamespace(hits=[SimpleNamespace(title="Why it moved", snippet="")])

    def model(prompt, system, label, required, start=None, timeout=None):
        sleep(cost["model_news" if "news" in label else "model_stocks"])
        rows = [{"id": str(i), "summary": "s"} for i in range(5)] + [{"ticker": t, "commentary": "c"} for t in TICKERS]
        return {"items": rows}, {"provider": "p", "model": "m", "usage": {"promptTokenCount": 1, "candidatesTokenCount": 1}}

    def health(cfg):
        sleep(cost["system"])
        return {"summary": "System's fine.", "metrics": []}

    class Speaker:
        """Synthesizes each section as it is handed over, plays it when the one before ends."""

        def __init__(self, proc=None):
            self.made, self.free = cost["voice"], cost["voice"]

        def say(self, text, label):
            self.made = max(self.made, now()) + cost["synthesis"]
            start = max(self.made, self.free)
            self.free = start + AUDIO[label]
            audio[label] = (start, self.free)

        def silent_for(self):  # in real seconds, which is what LATE_AFTER_S is scaled to
            return max(0.0, now() - self.free) / SPEED

        def finish(self):
            sleep(self.free - now())

    def extra(name):
        fetch, think = cost["extra"][name]
        return db.Section(
            name, name, name, lambda run: sleep(fetch) or name, lambda run, got, more: ({}, got), lambda cfg, payload: None,
            lambda section: None, (lambda run, got: sleep(think) or {}) if think else None, speak_waits=True,
        )

    cfg = BriefingSettings(legacy_window=True, tickers=TICKERS, reasons_use_search=True, max_news_items=5)
    order = ["system", *cost["extra"], "news", "stocks"]  # the new ones in front, where a wait would show
    cfg = cfg.model_copy(update={"sections": [SimpleNamespace(id=i, enabled=True) for i in order]})
    with (
        patch.object(db, "load_config", lambda: cfg),
        patch.object(db, "SECTIONS", {**db.SECTIONS, **{name: extra(name) for name in cost["extra"]}}),
        patch.object(db, "Speaker", Speaker),
        patch.object(db, "LATE_AFTER_S", db.LATE_AFTER_S / SPEED),
        patch.object(db, "GIVE_UP_AFTER_S", db.GIVE_UP_AFTER_S / SPEED),
        patch.object(db, "fetch_all_news", news),
        patch.object(db, "fetch_all_stocks", stocks),
        patch.object(db, "ask_json", model),
        patch.object(db, "open_tabs", lambda urls: None),
        patch.object(db, "signal_narration_done", lambda *a, **k: out.update(flag=now())),
        patch.object(db.ekko_ui, "push_report", lambda *a, **k: None),
        patch.object(system_metrics, "briefing_report", health),
        patch.object(web_scraping, "available", lambda: True),
        patch.object(web_scraping, "search", search),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        db.main()
        out["searches"] = len(searches)
        chat_from = now()
        db.build(cfg)
        out["chat"] = now() - chat_from
    heard = sorted(audio.items(), key=lambda kv: kv[1])
    out["order"] = " ".join(name for name, _ in heard)
    out["gaps"] = [round(b[1][0] - a[1][1], 1) for a, b in zip(heard, heard[1:], strict=False)]
    out["silence"] = out["flag"] - sum(AUDIO[name] for name in audio)
    return out


if __name__ == "__main__":
    print(f"{'seconds':28}{'all silence':>11}{'total':>7}{'chat reply':>12}{'searches':>10}  gaps, in spoken order")
    for name, overrides in SCENARIOS.items():
        r = replay(overrides)
        print(f"{name:28}{r['silence']:11.1f}{r['flag']:7.1f}{r['chat']:12.1f}{r['searches']:10}  {r['gaps']} {r['order']}")
