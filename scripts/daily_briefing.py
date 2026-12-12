"""EKKO's daily briefing. One builder, three front ends:

    voice    main(): started hidden by scripts/<os>/daily_briefing, which has
             already said "Pulling up your briefing". Pushes each section to
             ekko-ui as it resolves, speaks it, opens Brave tabs.
    chat     build_chat_briefing(): the same sections as one markdown message.
    preview  preview(): what the UI's Preview button shows (sections + tokens).

Everything editable lives in the "briefing" settings section
(backend/schemas/settings.py BriefingSettings, edited in the UI's Briefing
panel): which sections run and in what order, news topics, tickers, tabs,
the narration mode, the prompts, the spoken phrases. Nothing is hardcoded
here except fetch mechanics.

Every section is prepared at once, one thread each (Run): fetch, then compose
the plain wording, then optionally enrich (search, model) and compose again.
Nothing here waits for another section, so adding one adds its own audio only.

Adding a briefing feature (calendar, weather, ...): one row in SECTIONS plus
its functions, its id in BRIEFING_SECTION_IDS and its settings fields in
BriefingSettings. Order, on/off, delivery, cards, chat and progress follow.
The UI needs its label and a card body (BriefingPanel.tsx, Sandbox.tsx).

Narration mode: "plain" uses no LLM and says nothing: the briefing is on
screen only. "llm" voice (main()) compiles everything first (news with
article text and HN comments, watchlist values plus a silent "why it moved"
per ticker), then makes ONE call under the briefing's own system prompt
(narrate_briefing) and speaks the result as one block; system health is said
meanwhile. The watchlist is spoken as values only; afterwards EKKO asks
whether to explain it, and the reasons ride in the day log so a "yes" is
answered from them. `legacy_window` speaks each section on its own instead,
as soon as it is ready (speak_sections). Chat/preview (build()) keep one short
call per section. Calls go through the app's provider chain
(llm_fallback/brain/summarize, so failover order, models and spend caps apply)
and report their tokens. An LLM failure, or one too slow for its turn,
degrades to the plain wording, never to silence.

Runs under pvenv (yfinance and Piper live there). Every fetch/LLM/TTS step
degrades one section to a note instead of crashing. Timings: LOG_PATH.

Usage:
    python scripts/daily_briefing.py
"""

import html
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed, wait
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, NamedTuple

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SPEECH_SCRIPT = _REPO_ROOT / "feedback" / "speech.py"


def _start_speech() -> subprocess.Popen | None:
    try:
        return subprocess.Popen(
            [sys.executable, str(_SPEECH_SCRIPT), "--lines"],
            cwd=_REPO_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    except OSError:
        return None


# Loading the voice takes ~2.6 s, so it starts before the imports below. Its own
# process, not a thread: the load holds the GIL and would stall every fetch.
# ponytail: also started when nothing will be spoken; main() kills it then.
_early_speech = _start_speech() if __name__ == "__main__" else None

import ekko_ui
import requests
import yaml

# Resolve repo packages regardless of cwd (this is launched as
# `python scripts\daily_briefing.py`, which puts scripts/ on sys.path).
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from backend.schemas.chat import tokens_from_usage  # noqa: E402
from backend.schemas.settings import NARRATION_WORDS  # noqa: E402
from llm_fallback.brain.summarize import ask_json  # noqa: E402
from paths import data  # noqa: E402
from routing import host, progress  # noqa: E402

BRIEFING_TABS_SCRIPT = host.script("open_briefing_tabs")

# Cross-process signal to listener/vad_listener.py (its BRIEFING_NARRATION_FLAG_PATH
# must stay identical): written once the briefing is done being spoken so the
# listener re-arms its "anything else?" follow-up instead of racing the narration.
NARRATION_FLAG_PATH = Path(tempfile.gettempdir()) / "ekko_briefing_narration_done.flag"

# How long one utterance may take before the speech process counts as hung:
# ~2.6 words/s of playback plus a slab for loading and synthesis.
_TTS_WORDS_PER_SECOND = 2.6
_TTS_FIXED_OVERHEAD_SECONDS = 25.0

# Silence allowed once a section's turn has come, before its plain wording (or
# the next ready section) is spoken instead.
LATE_AFTER_S = 2.0
# ponytail: one limit for every section's fetch. Per section if one ever needs longer.
GIVE_UP_AFTER_S = 15.0


# ---------------------------------------------------------------- timing log

# The briefing runs hidden with its output discarded, so this file is the only
# record of what it did: one JSON line per event, `run` is the process id.
LOG_PATH = data("backend", "logs", "briefing.log")
_log_lock = threading.Lock()


def log(event: str, **fields) -> None:
    line = json.dumps({"run": os.getpid(), "t": round(time.time(), 3), "event": event, **fields})
    try:
        with _log_lock:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with LOG_PATH.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError:
        pass  # timings must never break the briefing


@contextmanager
def timed(stage: str):
    """Logs how long a stage took and whether it raised."""
    began, error = time.time(), None
    try:
        yield
    except BaseException as exc:
        error = f"{type(exc).__name__}: {exc}"[:300]
        raise
    finally:
        log("stage", stage=stage, start=round(began, 3), s=round(time.time() - began, 3), error=error)


# ---------------------------------------------------------------- config

def _migrate_yaml() -> None:
    """One-time: a personal/daily_briefing.yaml (the old, hand-edited config)
    moves into the settings DB, then is renamed so it can't override a later
    "Restore defaults". The shipped defaults now live in BriefingSettings."""
    from backend import db
    from backend.schemas.settings import BriefingSettings

    old = host.PERSONAL_DIR / "daily_briefing.yaml"
    if not old.is_file() or db.get_section("briefing"):
        return
    try:
        loaded = yaml.safe_load(old.read_text(encoding="utf-8")) or {}
        values = {k: v for k, v in loaded.items() if k in BriefingSettings.model_fields and v is not None}
        BriefingSettings(**values)  # validate before writing anything
        db.put_section("briefing", values)
        old.replace(old.with_suffix(".yaml.migrated"))
        print("[daily_briefing] moved personal/daily_briefing.yaml into the Briefing settings")
    except Exception as exc:  # noqa: BLE001 -- leave the file alone, defaults apply
        print(f"[daily_briefing] could not migrate {old.name}: {exc}")


def load_config():
    """The current BriefingSettings (DB first, code defaults for the rest)."""
    from backend.config import get

    _migrate_yaml()
    return get("briefing")


def display_name(ticker: str, names: dict | None = None) -> str:
    """Friendly name for `ticker` ("GC=F" -> "gold", else the raw symbol), so
    TTS never says "G C equals F"."""
    return (names or {}).get(ticker) or ticker


# ---------------------------------------------------------------- fetching

def _plain(html_text: str) -> str:
    """HN comment/story bodies are HTML fragments; the narrator wants words."""
    return " ".join(re.sub(r"<[^>]+>", " ", html.unescape(html_text or "")).split())


def fetch_news_for_topic(topic: str, timeout: float = 8.0, window_hours: int = 24) -> list[dict]:
    """One HN Algolia query for `topic`, newest stories within the window
    (search_by_date, not relevance: relevance returned the same all-time
    high-point stories every run). [] on any failure: one topic failing
    must not take the others down."""
    try:
        resp = requests.get(
            "https://hn.algolia.com/api/v1/search_by_date",
            params={
                "query": topic,
                "tags": "story",
                "numericFilters": f"created_at_i>{int(time.time()) - window_hours * 3600}",
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        hits = resp.json().get("hits", [])
    except Exception:  # noqa: BLE001 -- degrade this topic only
        return []

    items = []
    for hit in hits:
        title = hit.get("title")
        if not title:
            continue
        items.append(
            {
                "id": hit.get("objectID"),
                "title": title,
                "url": hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID')}",
                "points": hit.get("points") or 0,
                "topic": topic,
                "text": _plain(hit.get("story_text") or ""),  # Ask/Show HN posts carry their own body
            }
        )
    return items


def fetch_all_news(topics: list[str], max_items: int, timeout: float = 8.0, window_hours: int = 24) -> list[dict]:
    """One thread per topic, merged, de-duplicated by HN id (a story often
    matches several topics), sorted by points, capped. Fewer than max_items
    on a quiet day is a real answer, not a shortfall to pad."""
    if not topics:
        return []
    merged: dict[str, dict] = {}
    with timed("fetch news"), ThreadPoolExecutor(max_workers=len(topics)) as pool:
        futures = [pool.submit(fetch_news_for_topic, t, timeout, window_hours) for t in topics]
        for future in as_completed(futures):
            for item in future.result():
                merged.setdefault(item["id"], item)
    return sorted(merged.values(), key=lambda item: item["points"], reverse=True)[:max_items]


def fetch_stock(ticker: str, timeout: float = 10.0, include_news: bool = True, headlines: int = 3) -> dict:
    """Price, % change and up to `headlines` recent headlines for one ticker.
    fast_info, not .info (a much heavier request). Degrades to an error row:
    a delisted ticker must not take the report down. `include_news=False`
    skips the extra news request (watchlist_report.py runs inside the voice
    handler timeout and only wants price/change)."""
    try:
        import yfinance as yf

        t = yf.Ticker(ticker)
        info = t.fast_info
        price = info.get("lastPrice")
        prev_close = info.get("previousClose")
        change_pct = None
        if price is not None and prev_close:
            change_pct = round(((price - prev_close) / prev_close) * 100, 2)

        found, news = [], []
        if include_news and headlines > 0:
            try:
                for item in (t.news or [])[:headlines]:
                    # yfinance's news shape shifted across versions (nested
                    # under "content" or flat): try both.
                    content = item.get("content", item)
                    title = content.get("title")
                    if title:
                        found.append(title)
                        news.append({"title": title, "summary": _plain(content.get("summary") or content.get("description") or "")[:400]})
            except Exception as exc:  # noqa: BLE001 -- price/change still stand without headlines
                log("headlines_failed", ticker=ticker, error=f"{type(exc).__name__}: {exc}"[:300])
        return {"ticker": ticker, "price": price, "change_pct": change_pct, "headlines": found, "news": news, "error": None}
    except Exception as exc:  # noqa: BLE001 -- degrade this ticker only
        return {"ticker": ticker, "price": None, "change_pct": None, "headlines": [], "news": [], "error": str(exc)}


def fetch_all_stocks(
    tickers: list[str], timeout: float = 10.0, include_news: bool = True, headlines: int = 3
) -> list[dict]:
    if not tickers:
        return []
    began = time.time()
    pool = ThreadPoolExecutor(max_workers=len(tickers))
    futures = [pool.submit(fetch_stock, t, timeout, include_news, headlines) for t in tickers]
    done, _ = wait(futures, timeout=timeout)
    pool.shutdown(wait=False)  # a hung ticker becomes an error row, it doesn't hold up the rest
    results = [
        f.result() if f in done
        else {"ticker": t, "price": None, "change_pct": None, "headlines": [], "news": [], "error": f"no answer in {timeout:g}s"}
        for t, f in zip(tickers, futures, strict=True)
    ]
    log("stage", stage="fetch stocks", start=round(began, 3), s=round(time.time() - began, 3), headlines=sum(len(x["headlines"]) for x in results))
    return results


# Deeper news, all free: the story's own page (via the research pipeline's
# fetcher/extractor, absent in public checkouts) plus the top HN comments.
# Either half missing just means less to narrate, never a dropped story.
_ARTICLE_CHARS = 1800
_COMMENTS_PER_STORY = 3
_COMMENT_CHARS = 300


def _article_text(url: str, timeout: float) -> str:
    try:
        from control_center.hands_on.research.extract import extract
        from control_center.hands_on.research.fetch import Fetcher

        with Fetcher(timeout=timeout) as fetcher:
            final_url, body = fetcher.get(url)
        page = extract(body, final_url, max_chars=_ARTICLE_CHARS)
        return page.text or page.description
    except Exception:  # noqa: BLE001 -- ImportError (no pipeline), blocked, paywalled, slow: all "no article"
        return ""


def _hn_comments(story_id: str, timeout: float) -> list[str]:
    try:
        resp = requests.get(f"https://hn.algolia.com/api/v1/items/{story_id}", timeout=timeout)
        resp.raise_for_status()
        comments = [_plain(c.get("text") or "")[:_COMMENT_CHARS] for c in resp.json().get("children", [])]
        return [c for c in comments if c][:_COMMENTS_PER_STORY]
    except Exception:  # noqa: BLE001
        return []


def enrich_news(items: list[dict], timeout: float = 8.0) -> None:
    """Adds "article" and "comments" to each item, in place, one thread per story."""
    if not items:
        return

    def one(item: dict) -> None:
        item["article"] = item.get("text") or _article_text(item["url"], timeout)
        item["comments"] = _hn_comments(item["id"], timeout)

    with ThreadPoolExecutor(max_workers=len(items)) as pool:
        list(pool.map(one, items))


def add_search_news(cfg, stocks: list[dict]) -> None:
    """reasons_use_search: a web search (credits!) for each priced ticker Yahoo
    had no news for, so "why did it move" still has something to read."""
    if not cfg.reasons_use_search:
        return
    try:
        import web_scraping

        if not web_scraping.available():
            return
        missing = [s for s in stocks if not s.get("news") and s.get("price") is not None]
        if not missing:
            return

        def one(s: dict) -> None:
            up = (s.get("change_pct") or 0) >= 0
            with timed("search"):
                report = web_scraping.search(f"why is {display_name(s['ticker'], cfg.ticker_names)} {'up' if up else 'down'} today", count=3, freshness="pd")
            s["news"] = [{"title": h.title, "summary": (h.snippet or "")[:400]} for h in report.hits[:3]]
            s["headlines"] = [h.title for h in report.hits[:3]]

        with ThreadPoolExecutor(max_workers=len(missing)) as pool:
            list(pool.map(one, missing))
    except Exception as exc:  # noqa: BLE001 -- reasons degrade to "No clear reason found."
        print(f"[daily_briefing] reason search: {exc}")


# ---------------------------------------------------------------- narration

class _Usage:
    """Tokens spent on the briefing's LLM calls. Provider-reported when the
    provider reports it, else a rough chars/4 estimate (`approx`)."""

    def __init__(self) -> None:
        self.calls = 0
        self.input = 0
        self.output = 0
        self.approx = False
        self.models: list[str] = []
        self._lock = threading.Lock()  # sections add to it from their own threads

    def add(self, meta: dict, prompt_chars: int, parsed: dict) -> None:
        tokens = tokens_from_usage(meta.get("usage") or {})
        label = f"{meta.get('provider')}/{meta.get('model')}"
        with self._lock:
            if tokens and (tokens.input is not None or tokens.output is not None):
                self.input += tokens.input or 0
                self.output += tokens.output or 0
            else:
                self.input += prompt_chars // 4
                self.output += len(json.dumps(parsed)) // 4
                self.approx = True
            self.calls += 1
            if label not in self.models:
                self.models.append(label)

    def as_dict(self) -> dict | None:
        if not self.calls:
            return None
        return {"calls": self.calls, "input": self.input, "output": self.output, "approx": self.approx, "models": self.models}


def _narrate(cfg, instruction: str, payload: list[dict], id_key: str, text_key: str, label: str, usage: _Usage) -> dict[str, str]:
    """One LLM call turning `payload` (a list of items keyed by `id_key`) into
    {id: sentence}. The instruction is the user's editable prompt; the JSON
    reply contract is appended here so editing the prompt can't break parsing.
    {} on any failure: callers fall back to the plain wording."""
    system = (
        f"{instruction}\n\nRespond with ONLY a JSON object, no prose, no markdown fence: "
        f'{{"items": [{{"{id_key}": "<{id_key}>", "{text_key}": "<text>"}}, ...]}}'
    )
    prompt = json.dumps(payload)
    try:
        with timed(f"model {label}"):
            parsed, meta = ask_json(prompt, system, label, "items", start=cfg.llm_provider, timeout=cfg.llm_timeout_s)
    except Exception as exc:  # noqa: BLE001 -- degrade to plain wording, never crash the briefing
        print(f"[daily_briefing] {label}: {exc}")
        return {}
    usage.add(meta, len(system) + len(prompt), parsed)
    items = parsed.get("items")
    if not isinstance(items, list):
        return {}
    return {str(i[id_key]): i[text_key] for i in items if isinstance(i, dict) and i.get(id_key) and i.get(text_key)}


def news_spoken(cfg, news: list[dict], narration: dict[str, str], count: int) -> str | None:
    """The top `count` stories as one paragraph: the narration sentence when
    there is one, else the bare title (never silently dropped)."""
    lines = [narration.get(item["id"]) or item["title"] for item in news[:count]]
    if not lines:
        return None
    if len(lines) == 1:
        return f"{cfg.speak_news_single} {lines[0]}"
    return f"{cfg.speak_news_intro} " + f" {cfg.speak_joiner} ".join(lines)


def stocks_spoken(cfg, stocks: list[dict]) -> str | None:
    """Every priced ticker's move as one flowing sentence: "A is up 1.2 percent,
    B is down 0.4 percent, and C is up 2.0 percent." An unavailable ticker still
    shows in the table but isn't read out."""
    moves = []
    for s in stocks:
        if s.get("price") is None:
            continue
        change = s.get("change_pct")
        move = f"{'up' if change >= 0 else 'down'} {abs(change):.1f} percent" if change is not None else f"at {s['price']:.2f}"
        moves.append(f"{display_name(s['ticker'], cfg.ticker_names)} is {move}")
    if not moves:
        return None
    if len(moves) == 1:
        return f"{cfg.speak_stocks_single} {moves[0]}."
    *first, last = moves
    return f"{cfg.speak_stocks_intro} {', '.join(first)}{',' if len(first) > 1 else ''} and {last}."


# ---------------------------------------------------------------- sections
# fetch, compose and enrich all take the Run they belong to (run.cfg is the settings).

class Section(NamedTuple):
    title: str
    kind: str   # the card ekko-ui draws (Sandbox.tsx BODY)
    label: str  # progress step
    # Network or local reads. Returns whatever compose wants.
    fetch: Callable
    # (run, data, extra) -> (payload, spoken): what ekko-ui renders and what TTS
    # says. No I/O. `extra` is None for the plain wording, then enrich's answer.
    compose: Callable
    markdown: Callable  # (cfg, payload) -> the chat version, also what's remembered; None for neither
    narrator: Callable  # (section) -> (key, data) for narrate_briefing, or None
    # The slow, optional part (search, model). Returns None when there's nothing to add.
    enrich: Callable | None = None
    speak_waits: bool = False  # is the spoken line worth waiting for enrich?


def _fetch_system(run) -> dict:
    import system_metrics  # lazy: only the voice briefing has this section

    return system_metrics.briefing_report(run.cfg)


def _compose_system(run, report: dict, extra) -> tuple[dict, str | None]:
    return report, report["summary"]


def _narrator_system(section: dict) -> tuple[str, dict]:
    payload = section["payload"]
    return "system_health", {
        "already_announced": payload.get("summary"),
        "flagged": [m["detail"] for m in payload.get("metrics", []) if m.get("flagged")],
    }


def _fetch_news(run) -> list[dict]:
    cfg = run.cfg
    return fetch_all_news(cfg.news_topics, cfg.max_news_items, cfg.news_timeout_s, cfg.news_window_hours)


def _enrich_news(run, news: list[dict]) -> dict | None:
    top = [dict(n) for n in news[: run.cfg.audible_news_count]]  # copies: the plain card may be on its way out
    if not top:
        return None
    if run.deep_news:
        enrich_news(top, run.cfg.news_timeout_s)
    narration = {}
    if run.llm and run.narrate_news:
        titles = [{"id": n["id"], "title": n["title"]} for n in top]
        narration = _narrate(run.cfg, run.cfg.news_prompt, titles, "id", "summary", "[briefing news]", run.usage)
    return {"top": top, "narration": narration} if run.deep_news or narration else None


def _compose_news(run, news: list[dict], extra: dict | None) -> tuple[dict, str | None]:
    count = run.cfg.audible_news_count
    items = [*extra["top"], *news[count:]] if extra else news
    narration = extra["narration"] if extra else {}
    return {"items": items, "read": count, "narration": narration}, news_spoken(run.cfg, items, narration, count)


def _markdown_news(cfg, payload: dict) -> str | None:
    lines = []
    for n in payload["items"][: cfg.chat_news_items]:
        gloss = f" — {payload['narration'][n['id']]}" if n["id"] in payload["narration"] else ""
        lines.append(f"- [{n['title']}]({n['url']}){gloss}")
    return "### Tech news\n" + "\n".join(lines) if lines else None


def _narrator_news(section: dict) -> tuple[str, list] | None:
    payload = section["payload"]
    if not payload["items"]:
        return None
    return "tech_news", [
        {"title": n["title"], "points": n["points"], "article": n.get("article", ""), "hacker_news_comments": n.get("comments", [])}
        for n in payload["items"][: payload["read"]]
    ]


NO_REASON = "No clear reason found."


def _fetch_stocks(run) -> list[dict]:
    cfg = run.cfg
    return fetch_all_stocks(cfg.tickers, cfg.stock_timeout_s, run.llm and cfg.stock_headlines > 0, cfg.stock_headlines)


def _enrich_stocks(run, stocks: list[dict]) -> dict | None:
    if not run.llm:
        return None
    add_search_news(run.cfg, stocks)
    payload = [
        {
            "ticker": s["ticker"],
            "move": f"{'up' if (s.get('change_pct') or 0) >= 0 else 'down'} {abs(s.get('change_pct') or 0):.1f} percent",
            "news": s.get("news") or [{"title": h} for h in s["headlines"]],
        }
        for s in stocks
        if s.get("price") is not None and (s.get("news") or s.get("headlines"))
    ]
    return _narrate(run.cfg, run.cfg.stocks_prompt, payload, "ticker", "commentary", "[briefing stocks]", run.usage) if payload else {}


def _compose_stocks(run, stocks: list[dict], reasons: dict | None) -> tuple[dict, str | None]:
    """Spoken: the values only. The LLM's per-ticker "why it moved" goes on
    screen (`take`) and into the follow-up, never into the spoken line."""
    items = []
    for s in stocks:
        label = display_name(s["ticker"], run.cfg.ticker_names)
        if label != s["ticker"]:
            label = f"{label} ({s['ticker']})"
        unavailable = s.get("error") and s.get("price") is None
        items.append(
            {
                "ticker": s["ticker"],
                "label": label,
                "price": None if unavailable else s.get("price"),
                "change_pct": None if unavailable else s.get("change_pct"),
                "error": s["error"] if unavailable else None,
                "take": "" if reasons is None else reasons.get(s["ticker"]) or ("" if unavailable else NO_REASON),
            }
        )
    return {"items": items}, stocks_spoken(run.cfg, stocks)


def _markdown_stocks(cfg, payload: dict) -> str | None:
    rows = []
    for s in payload["items"]:
        if s["price"] is None:
            continue
        move = "n/a" if s["change_pct"] is None else f"{s['change_pct']:+.2f}%"
        rows.append(f"| {s['label']} | {s['price']:,.2f} | {move} | {s['take']} |")
    return "### Watchlist\n| Ticker | Price | Change | Take |\n|---|---|---|---|\n" + "\n".join(rows) if rows else None


def _narrator_stocks(section: dict) -> tuple[str, str] | None:
    return ("watchlist_values", section["spoken"]) if section["spoken"] else None


SECTIONS: dict[str, Section] = {
    "system": Section("System", "metrics", "Checking system health", _fetch_system, _compose_system, lambda cfg, payload: None, _narrator_system),
    "news": Section("Tech News", "news", "Reading the news", _fetch_news, _compose_news, _markdown_news, _narrator_news, _enrich_news, speak_waits=True),
    "stocks": Section("Stocks", "stocks", "Checking your stocks", _fetch_stocks, _compose_stocks, _markdown_stocks, _narrator_stocks, _enrich_stocks),
}


class Run:
    """One briefing: every enabled section being prepared from the moment this
    is created, one thread each. `plain[id]` resolves once the section is
    fetched, `full[id]` once it is also enriched. Both raise if the fetch did.

    `system` adds the system section (voice only; chat and preview leave it
    out). `narrate_news=False` skips the news LLM call (nothing to say it to).
    `deep_news` adds article text and HN comments to the spoken stories (the
    voice narrator's input). `on_card(section)` gets each version as it lands,
    on that section's thread."""

    def __init__(self, cfg, system: bool = False, narrate_news: bool = True, deep_news: bool = False, usage: _Usage | None = None, on_card=None) -> None:
        self.cfg, self.narrate_news, self.deep_news, self.on_card = cfg, narrate_news, deep_news, on_card
        self.llm = cfg.mode == "llm"
        self.usage = usage or _Usage()
        self.started = time.perf_counter()
        self.order = [s.id for s in cfg.sections if s.enabled and (s.id != "system" or system)]
        # Only the progress sink crosses into the threads, not the whole context:
        # delta_sink would mix two sections' streamed replies into one chat message.
        self._sink = progress.sink.get()
        self.plain: dict[str, Future] = {sid: Future() for sid in self.order}
        pool = ThreadPoolExecutor(max_workers=len(self.order) or 1)
        self.full: dict[str, Future] = {sid: pool.submit(self._prepare, sid) for sid in self.order}
        pool.shutdown(wait=False)  # no more work is coming; what was submitted still runs

    def _compose(self, sid: str, fetched, extra) -> dict:
        row = SECTIONS[sid]
        payload, spoken = row.compose(self, fetched, extra)
        section = {"id": sid, "kind": row.kind, "title": f"EKKO — Daily Briefing: {row.title}", "payload": payload, "spoken": spoken}
        if self.on_card:
            self.on_card(section)
        return section

    def _prepare(self, sid: str) -> dict:
        progress.sink.set(self._sink)
        row = SECTIONS[sid]
        try:
            with progress.track(f"briefing.{sid}", row.label), timed(f"prepare {sid}"):
                fetched = row.fetch(self)
                section = self._compose(sid, fetched, None)
                self.plain[sid].set_result(section)
                if row.enrich:
                    try:
                        extra = row.enrich(self, fetched)
                    except Exception as exc:  # noqa: BLE001 -- the plain section still stands
                        log("enrich_failed", section=sid, error=f"{type(exc).__name__}: {exc}"[:300])
                        extra = None
                    if extra is not None:
                        section = self._compose(sid, fetched, extra)
                return section
        except Exception as exc:
            if not self.plain[sid].done():
                self.plain[sid].set_exception(exc)
            raise

    def so_far(self) -> list[dict]:
        """Each section as far as it has got, without waiting. Unfetched and failed ones are left out."""
        got = ((self.full[sid], self.plain[sid]) for sid in self.order)
        best = (next((f for f in pair if f.done() and not f.exception()), None) for pair in got)
        return [f.result() for f in best if f]

    def result(self) -> dict:
        """Waits for every section, reasons included. One that failed is left out (and in the log)."""
        wait(self.full.values())
        sections = [f.result() for f in self.full.values() if not f.exception()]
        return {"mode": self.cfg.mode, "sections": sections, "usage": self.usage.as_dict(), "seconds": round(time.perf_counter() - self.started, 2)}


def build(cfg, **options) -> dict:
    """The finished briefing, as slow as its slowest section. Options: see Run."""
    return Run(cfg, **options).result()


def usage_note(usage: dict | None) -> str:
    if not usage:
        return "Plain: no AI used."
    total = usage["input"] + usage["output"]
    return f"~{total:,} tokens ({usage['input']:,} in, {usage['output']:,} out) via {', '.join(usage['models'])}"


# ---------------------------------------------------------------- front ends

def preview(mode: str | None = None) -> dict:
    """What the UI's Preview button shows: no TTS, no tabs, no system section."""
    cfg = load_config()
    if mode:
        cfg = cfg.model_copy(update={"mode": mode})
    return build(cfg)


def _markdown_parts(cfg, sections: list[dict]) -> list[str]:
    return [text for s in sections if (text := SECTIONS[s["id"]].markdown(cfg, s["payload"]))]


def render_markdown(result: dict, cfg) -> str:
    """The briefing as one markdown message for the chat panel."""
    parts = ["## Your briefing", *_markdown_parts(cfg, result["sections"])]
    if len(parts) == 1:
        parts.append("Nothing to report: no sections are on, nothing is configured, or the fetches failed.")
    elif result["usage"]:
        parts.append(f"_{usage_note(result['usage'])}_")
    return "\n\n".join(parts)


def build_chat_briefing() -> str:
    """Chat is text-only: no system health, TTS, tabs or flag file."""
    cfg = load_config()
    return render_markdown(build(cfg), cfg)


# ---------------------------------------------------------------- voice

class Speaker:
    """One `feedback/speech.py --lines` process for the whole briefing: the
    voice is loaded once and the next section is synthesized while the current
    one plays. Never raises: without a voice the briefing is still on screen."""

    def __init__(self, proc: subprocess.Popen | None = None) -> None:
        self._proc = proc or _start_speech()
        self._waiting: list[str] = []  # labels handed over and not finished
        self._free_since: float | None = None  # None while loading or talking
        self._hung_at = time.monotonic() + _TTS_FIXED_OVERHEAD_SECONDS
        self._lock = threading.Lock()
        self._reader = threading.Thread(target=self._read, daemon=True)
        if self._proc:
            self._reader.start()
        else:
            self._free_since = time.monotonic()

    def _read(self) -> None:
        for line in self._proc.stdout:
            word, _, rest = line.strip().partition(" ")
            if word not in ("READY", "AUDIO"):
                log("speech", text=line.strip()[:300])  # a missing voice or key says so here
                continue
            with self._lock:
                label = self._waiting.pop(0) if word == "AUDIO" and self._waiting else None
                if not self._waiting:
                    self._free_since = time.monotonic()
            log("audio", section=label, **json.loads(rest)) if word == "AUDIO" else log("voice_ready")
        with self._lock:  # it exited: nothing more will be said
            self._waiting.clear()
            self._free_since = self._free_since or time.monotonic()

    def say(self, text: str, label: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._hung_at = max(self._hung_at, now) + len(text.split()) / _TTS_WORDS_PER_SECOND + _TTS_FIXED_OVERHEAD_SECONDS
            self._waiting.append(label)
            self._free_since = None
        try:
            if self._proc.poll() is not None:
                raise OSError("the speech process has exited")
            self._proc.stdin.write(json.dumps(text) + "\n")
            self._proc.stdin.flush()
        except (OSError, ValueError, AttributeError) as exc:
            log("speech", text=f"could not say {label}: {exc}")
            with self._lock:
                self._waiting.clear()
                self._free_since = now

    def silent_for(self) -> float:
        """Seconds since it last had something to say; 0 while loading or talking."""
        if self._free_since is None and time.monotonic() > self._hung_at:
            log("speech", text="hung, stopped")
            self.kill()
            with self._lock:
                self._waiting.clear()
                self._free_since = time.monotonic()
        return 0.0 if (since := self._free_since) is None else time.monotonic() - since

    def finish(self) -> None:
        """Returns when everything handed over has been heard."""
        while self._waiting:
            self.silent_for()  # notices a hang
            time.sleep(0.02)
        try:
            self._proc.stdin.close()  # it exits by itself; killing it could clip the last word
        except (OSError, AttributeError):
            pass

    def kill(self) -> None:
        if self._proc:
            self._proc.kill()


def speak_sections(run: Run, speaker: Speaker, on_turn=None) -> list[str]:
    """Speaks every section in the configured order, each as soon as its words
    are final, normally while the one before is still playing. When a turn comes
    and goes (LATE_AFTER_S of silence) the plain wording will do, and a section
    that isn't even fetched lets the next ready one go first. `on_turn(section)`
    fires as each is handed over. Returns the texts, in spoken order."""

    def ready(sid: str, late: bool) -> dict | None:
        """The section if it can be spoken now."""
        waits = SECTIONS[sid].speak_waits and not late
        for future in (run.full[sid],) if waits else (run.full[sid], run.plain[sid]):
            if future.done() and not future.exception():
                return future.result()
        return None

    queue, spoken = list(run.order), []
    while queue:
        if failed := [sid for sid in queue if run.full[sid].done() and run.full[sid].exception()]:
            queue = [sid for sid in queue if sid not in failed]
            continue
        late = speaker.silent_for() >= LATE_AFTER_S
        section = next((s for sid in (queue if late else queue[:1]) if (s := ready(sid, late))), None)
        if section is None:
            if speaker.silent_for() >= GIVE_UP_AFTER_S:
                log("gave_up", sections=queue)
                break
            time.sleep(0.02)
            continue
        queue.remove(section["id"])
        log("turn", section=section["id"], late=late)
        # Plain mode stays as it was: the old narration reads news and stocks, not health.
        if section["spoken"] and not (section["id"] == "system" and not run.llm):
            speaker.say(section["spoken"], section["id"])
            spoken.append(section["spoken"])
        if on_turn:
            on_turn(section)
    return spoken


def open_tabs(urls: list[str]) -> None:
    """Opens `urls` as Brave tabs via scripts/<os>/open_briefing_tabs (which
    re-validates each as absolute http/https). Fire-and-forget: a failure
    only costs a missing tab."""
    if not urls:
        return
    if not BRIEFING_TABS_SCRIPT.is_file():
        print(f"[daily_briefing] tabs skipped ({BRIEFING_TABS_SCRIPT.name} not found)")
        return
    try:
        subprocess.Popen(
            host.command(BRIEFING_TABS_SCRIPT, {"urls": "|".join(urls)}),
            cwd=_REPO_ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[daily_briefing] failed to open tabs: {exc}")


def signal_narration_done(summary_text: str | None = None, speak: str | None = None) -> None:
    """Touches NARRATION_FLAG_PATH exactly once, at the very end (even with
    nothing narrated: vad_listener.py is waiting on it either way). JSON
    {"ts", "summary", "speak"}; the listener shows `summary` in its response
    panel (generic line if missing) and says `speak`, when set, instead of
    "anything else?" and opens a follow-up session on it. Best-effort."""
    log("done")
    try:
        NARRATION_FLAG_PATH.write_text(json.dumps({"ts": time.time(), "summary": summary_text, "speak": speak}), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"[daily_briefing] failed to signal narration done: {exc}")


# ---------------------------------------------------------------- voice narration

def narration_payload(cfg, result: dict) -> dict:
    """What the narrator is given: one block per enabled section, in order."""
    return dict(d for s in result["sections"] if (d := SECTIONS[s["id"]].narrator(s)))


def narrate_briefing(cfg, result: dict, usage: _Usage) -> str | None:
    """One LLM call writes the whole narration (the briefing's own system
    prompt, length from narration_length), to be spoken as one block. An LLM
    failure gives the sections' plain wording instead. None: nothing to say."""
    data = narration_payload(cfg, result)
    if not data:
        return None
    system = (
        f"{cfg.briefing_system_prompt}\n\nRespond with ONLY a JSON object, no prose, no markdown fence: "
        '{"narration": "<the spoken briefing>"}'
    )
    prompt = f"Length: {NARRATION_WORDS[cfg.narration_length]}.\n\n{json.dumps(data)}"
    try:
        with timed("model [briefing narration]"):
            parsed, meta = ask_json(prompt, system, "[briefing narration]", "narration", start=cfg.llm_provider, timeout=cfg.llm_timeout_s)
        usage.add(meta, len(system) + len(prompt), parsed)
        text = str(parsed["narration"]).strip()
    except Exception as exc:  # noqa: BLE001 -- degrade to the plain wording, never silence
        print(f"[daily_briefing] narration: {exc}")
        text = " ".join(s["spoken"] for s in result["sections"] if s["id"] != "system" and s["spoken"])
    return text or None


def remember(cfg, sections: list[dict], said: str = "") -> None:
    """Saves the briefing to the day log so it can be talked about afterwards:
    the headlines with links, the stock moves and their reasons (the chat
    version, so no system health). Roughly 400 tokens on each later question
    until it scrolls out of the 24h window. Chat briefings are saved by the
    chat itself."""
    parts = _markdown_parts(cfg, sections)
    if not parts:
        return
    try:
        from memory.day_log import record_turn

        note = "The daily briefing, as shown on screen (the reasons under Take were not said aloud):"
        record_turn("daily briefing", "\n\n".join([*([said] if said else []), note, *parts]))
    except Exception as exc:  # noqa: BLE001 -- the briefing was still given, it just can't be discussed
        log("remember_failed", error=f"{type(exc).__name__}: {exc}"[:300])


def watchlist_followup(cfg, result: dict) -> str | None:
    """The question to ask, only when the watchlist was read out (and so has
    reasons to offer). A "yes" is answered from what remember() saved."""
    stocks = next((s for s in result["sections"] if s["id"] == "stocks" and s["spoken"]), None)
    if stocks is None or result["mode"] != "llm":
        return None
    return cfg.speak_watchlist_followup


def main() -> None:
    log("start")
    cfg = load_config()
    legacy = cfg.legacy_window
    # Plain mode = screen only: no LLM, no voice, whatever `deliver` says. (The
    # old narration predates that and still speaks.)
    speak = cfg.deliver in ("both", "voice") and (legacy or cfg.mode == "llm")
    show = cfg.deliver in ("both", "sandbox") or (cfg.mode == "plain" and not legacy)
    # Every card carries how many there will be (the sections plus the closing
    # "run" card) and its place, since they arrive in whatever order they finish.
    place = {s.id: i for i, s in enumerate(s for s in cfg.sections if s.enabled)}
    total = len(place) + 1
    # One thread of its own: a slow or missing backend must not hold up the voice.
    cards = ThreadPoolExecutor(max_workers=1)

    def push(section: dict) -> None:
        if show:
            cards.submit(ekko_ui.push_report, section["kind"], section["title"], {**section["payload"], "total": total, "order": place[section["id"]]})

    speaker = Speaker(_early_speech) if speak else None
    if not speak and _early_speech:
        _early_speech.kill()
    tabs_opened = False

    def tabs(section: dict | None) -> None:
        """Once per briefing, as the news' turn comes; without news, just the fixed pages."""
        nonlocal tabs_opened
        if cfg.open_tabs and not tabs_opened and (section is None or section["id"] == "news"):
            tabs_opened = True
            open_tabs(([n["url"] for n in section["payload"]["items"][: cfg.tab_news_count]] if section else []) + cfg.extra_tabs)

    usage = _Usage()
    run = Run(cfg, system=True, narrate_news=legacy and speak, deep_news=speak and not legacy, usage=usage, on_card=push)
    summary = question = None
    if legacy and speak:
        summary = " ".join(speak_sections(run, speaker, tabs)) or None
        speaker.finish()
        remember(cfg, run.so_far())  # before the flag: the next question may come at once
        # vad_listener's response panel shows this: the text actually said. Written
        # before the slow leftovers below, so the follow-up isn't kept waiting.
        signal_narration_done(summary)
        result = run.result()
    else:
        if speak and "system" in run.plain:  # fills the wait for the narration
            try:
                speaker.say(run.plain["system"].result(timeout=GIVE_UP_AFTER_S)["spoken"], "system")
            except Exception as exc:  # noqa: BLE001 -- health is in the log, the rest goes on
                log("system_failed", error=f"{type(exc).__name__}: {exc}"[:300])
        result = run.result()
        for section in result["sections"]:
            tabs(section)
        if speak:
            summary = narrate_briefing(cfg, result, usage)
            result["usage"] = usage.as_dict()
            if summary:
                speaker.say(summary, "narration")
            speaker.finish()
            question = watchlist_followup(cfg, result) if summary else None
        remember(cfg, result["sections"], " ".join(filter(None, (summary, question))))
        signal_narration_done(summary, speak=question)
    tabs(None)
    if show:  # its total is what really came, so a skipped section can't leave the panel waiting
        cards.submit(
            ekko_ui.push_report,
            "run",
            "EKKO — Daily Briefing: Run",
            {"mode": result["mode"], "usage": result["usage"], "seconds": result["seconds"], "note": usage_note(result["usage"]), "total": len(result["sections"]) + 1, "order": total},
        )
    cards.shutdown()


if __name__ == "__main__":
    main()
