# Daily briefing: speed plan

Status: **checkpoints 0 to 5 are built (2026-12-12), checkpoint 6 is open.** Results are in section 9.
Sections 2, 4 and 5 describe the code as it was *before*; sections 6 and 7 are what was built. How it
works now is in the docstring of `scripts/daily_briefing.py`.

**Goal:** the briefing starts almost at once and has no silence between sections, with nothing it does
today lost, and adding a topic (a news topic, or a whole new section such as calendar or weather) adds
only its own audio, never a wait. Custom reads, subjects and tone are a **later** conversation; do not start them.

## 1. Rules

- Never run a git write command (`git add`, `commit`, `push`, ...). Give the user the commands. No
  agent attribution anywhere (`CLAUDE.md`).
- **Ask before any run that makes sound.** Fetching and synthesizing without playing are fine.
- Web searches cost the user credits and model calls use their quota. Keep probes small.
- Tests must never touch the user's real data. `tests/conftest.py` gives a temp data dir, a fixed
  token and a fake OS keyring. Keep the keyring fake: without it a test once deleted a real sign-in.
- Lean code, no speculative abstractions. Mark deliberate shortcuts with `# ponytail:`.
- Python is `pvenv\Scripts\python.exe` (3.13 here; CI is 3.12). Run with `-B`.
- `docs/` is for this plan. `scripts/` ships inside the installer, so keep notes out of it.
- A running ekko keeps old code: ask the user to restart it before a live check.

## 2. How it works today

The user runs the **old narration** (`briefing.legacy_window = true`), mode `llm`, delivery `both`,
3 news topics (2 read aloud), tickers `AMPX`, `GC=F`, `NVDA`, `ANT`, metrics `cpu`, `gpu`, `network`,
Gemini flash-lite, Piper voice. Check current values before relying on them.

```
"daily briefing" -> routing (intents.yaml daily_briefing)
 -> scripts/windows/daily_briefing.ps1            (linux: scripts/linux/daily_briefing.sh)
      collects ALL six metrics, builds the summary "System's fine. Pulling up your briefing now.",
      prints SPEAK:, writes a JSON file, THEN starts daily_briefing.py detached (Open-BriefingWindow)
 -> listener/vad_listener.py speaks the SPEAK line, then waits for a flag file
 -> scripts/daily_briefing.py  main() -> _main_legacy() -> build()
      news fetch and price fetch start together
      news:    _news_section: model call -> push card -> speak_text (blocks) -> open tabs
      stocks:  add_search_news (one search per ticker, in sequence) -> model call -> push card -> speak_text
      push "run" card -> signal_narration_done() writes the flag
 -> listener shows the text and says "anything else?"
```

The fetches are parallel. Everything after them is serial: **stock search and reasoning start only
after the news has finished being read.** `speak_text` starts a new `feedback/speech.py` process per
section, which reloads the voice.

| File | What matters in it |
|---|---|
| `scripts/daily_briefing.py` | `build`, `_main_legacy`, `_news_section`, `_stocks_section`, `add_search_news`, `speak_text`, `fetch_stock`, `signal_narration_done`, `build_chat_briefing`, `preview` |
| `scripts/windows/daily_briefing.ps1`, `lib/system_metrics.ps1` | metrics, spoken summary, `Open-BriefingWindow` |
| `scripts/linux/daily_briefing.sh`, `lib/system_metrics.sh` | same on Linux |
| `feedback/speech.py` | `load_voice`, `speak` (synthesize + play), cross-process `_playback_lock` |
| `listener/vad_listener.py` | `BRIEFING_NARRATION_FLAG_PATH`, `pending_briefing_followup_until`, "Preparing your morning briefing..." |
| `backend/routers/briefing.py` | settings mirror the shell handlers read (`write_mirror`), preview, ticker search |
| `backend/routers/reports.py`, `ekko-ui/src/components/Sandbox.tsx` | cards. A second push of the same kind **replaces** the card |
| `chatbot/chat_listener.py` | chat calls `build_chat_briefing()` directly |
| `tests/test_briefing.py` | 13 tests, passing; they patch `fetch_all_news`, `fetch_all_stocks`, `ask_json`, `_article_text`, `_hn_comments` by name |

## 3. Decisions (agreed)

1. **Preparing the briefing before it is asked for:** decide after checkpoints 1 to 5. Do not build it now.
2. **First words:** say "Pulling up your briefing" at once (the `speak_handoff` setting), then system
   health when it is ready.
3. **Slow model:** read the plain headline instead of waiting.
4. **Improve the old narration**, not the new one. The old one can speak each section as it is ready;
   the new one waits for every section plus article text, then makes one call. Keep the new path
   working; bringing its better style across, and deleting one path, is later work.

## 4. Measured

### Real runs

Seconds after the transcript line (`backend/logs/backend.log`). Cards are pushed just before their
section is spoken.

| Run | handler done | system card | news card | stocks card | finished |
|---|---|---|---|---|---|
| 12-08 21:47 | 4.1 | 5.2 | 6.9 | 25.8 | 37.7 |
| 12-11 21:17 | 6.6 | 8.9 | 15.4 | 42.5 | 57.4 |
| 12-11 22:04 | 6.5 | 8.6 | 11.1 | 38.9 | 53.5 |
| 12-11 22:12 | 5.4 | 7.5 | 18.3 | 44.9 | 61.5 |
| 12-12 11:02 | 4.5 | | | | about 48 |

The handler alone, `exec_ms` in `listener/logs/segments.jsonl`, 17 runs: **median 4.3 s, worst 6.3 s**.
All of it is silence, so the first word comes about 5 s after the transcript.

### Stage costs (silent probes)

| Stage | Today | Available |
|---|---|---|
| PowerShell start | 0.3 to 0.5 s | |
| System metrics | PowerShell, all six: 2.4 to 3.1 s | `scripts/system_metrics.py`: CPU 0.5, GPU 0.06, network 0.04, rest 0; **0.5 s** run together |
| Python start + `import daily_briefing` | 0.65 s | |
| News fetch | 3 topics 0.8 s | 10 topics 1.3 to 1.6 s |
| Prices + headlines, 4 tickers | 0.5 to 0.6 s, no headlines | yfinance 1.8.0: 0.4 to 1.0 s, headlines for all 4 |
| One web search | 0.6 s, four in a row | |
| News model call (n = 11) | median 1.1, p90 4.8, max 7.9 s | |
| Stocks model call (n = 7) | median 0.8, p90 2.9, max 26.5 s | |
| Speech start, per section | about 3 s: process, import 0.6, voice load 1.9 to 2.1, synthesis 0.5 | once, then 0.1 to 0.7 s of synthesis |
| Audio | handoff 1.7, "System's fine." 1.1, news about 12, stocks 14.2 s | wanted |

### Where the voice is loaded matters

Loading Piper blocks every other Python thread in its process. Everything started at once, seconds from
process start:

| Voice loaded | news fetched | stocks fetched | voice ready |
|---|---|---|---|
| in a thread of the briefing process | 3.4 to 4.8 | 4.0 to 5.3 | 2.4 to 3.5 |
| in a child process | **1.5 to 1.7** | **2.0 to 2.6** | 2.6 to 2.7 |

### Replay benchmark

`pvenv\Scripts\python.exe -B tests/bench_briefing.py` runs the real `_main_legacy()` and `build()` with
the edges faked at the costs above. No sound, network, searches or model calls. Run it at every
checkpoint. Times are from the start of `main()`, so the handler (about 5 s) is extra. Baseline:

| Scenario | news starts | gap to stocks | all silence | total | chat reply | searches |
|---|---|---|---|---|---|---|
| today (no Yahoo headlines) | 4.9 | 6.2 | 11.1 | 37.3 | 5.1 | 4 |
| Yahoo headlines fixed | 4.9 | 3.8 | 8.7 | 34.9 | 2.7 | 0 |
| slow news model (7.9 s) | 11.7 | 3.8 | 15.5 | 41.7 | 9.5 | 0 |
| slow stocks model (26.5 s) | 4.9 | **29.5** | 34.4 | 60.6 | 28.4 | 0 |
| slow news fetch (8 s) | 12.1 | 3.8 | 15.9 | 42.1 | 9.9 | 0 |

It patches `fetch_all_news`, `fetch_all_stocks`, `ask_json`, `speak_text`, `open_tabs`,
`signal_narration_done` and `ekko_ui.push_report` by name. When checkpoint 3 replaces `speak_text`, move
the fake to the speaker and keep the costs.

## 5. Findings

1. **Stock news is broken on this machine.** `pvenv` has `yfinance` 1.6.0: headlines raise "YAHOO!
   FINANCE IS CURRENTLY DOWN", and `fetch_stock` swallows it, so every briefing falls back to four web
   searches. Confirmed: 1.8.0 (already in `locks/`) returns headlines for all four tickers.
2. **The spoken stocks line needs neither search nor model.** It is values only. The reasons go to the
   screen card only; the old narration never speaks them or offers to.
3. **Silence is mostly our own ordering and process starts.**
4. **One slow model call stalls everything** (`llm_timeout_s = 45`, and that is per provider in the
   failover chain).
5. **Nothing is spoken until all six metrics are done,** including unselected ones.
6. **A race that gets worse as this gets faster.** For `daily_briefing` the listener clears a "stale"
   flag *after* speaking the handler's line. A briefing that finishes first (likely with delivery
   `sandbox`) has its flag deleted, and the listener waits 300 s for one that never comes.
7. The hidden briefing process has its output discarded on both systems, so `print` is invisible.
8. **Parallel model calls corrupt the spend totals.** `update_usage_summary`
   (`llm_fallback/brain/logging.py`) reads, adds and rewrites `usage_summary.json` with no lock. On temp
   files: two updates at the same moment gave a wrong total 200 times out of 200, and six at once wiped
   the earlier spend 6 to 12 times out of 200, because a half-written file reads as zero. The spend cap
   reads this file. Fix it **before** checkpoint 2 makes parallel calls normal.
9. **Progress steps do not cross threads.** `progress.sink` is a context variable, so a section prepared
   in a pool thread loses its chat steps.
10. **`stock_timeout_s` does nothing.** `fetch_stock` ignores `timeout`, and `fetch_all_stocks` applies it
    only to futures that have already finished. A hung Yahoo request holds up the whole briefing.
11. **A card pushed twice jumps to the end.** `Sandbox.tsx` removes the old card and appends the new one,
    so the late stocks card would move below the others.
12. **A new section needs edits in many places.** `build()` names its two futures and has an `if/elif` per
    section, and so do `narration_payload` and `render_markdown`.

## 6. Design

```
command
 ├─ handler (0.4 s): print "Pulling up your briefing", start daily_briefing.py, exit
 └─ daily_briefing.py
      speaker child, started first: loads the voice once, reads lines, synthesizes the next
      one while the current one plays
      every section at once, each on its own threads:
          fetch ──> plain words ready ──> enrich (search, model) ──> final words + card
      voice loop: sections in the configured order
```

**Threads, not asyncio.** `requests`, yfinance, the providers and the searches all block. Asyncio would
put each of them back on a thread and add a rewrite for no speed.

**One table of sections.** Each row holds the title, card kind and progress label, plus:

| Part | Does | system | news | stocks |
|---|---|---|---|---|
| `fetch(cfg)` | network or local reads | metrics | HN topics | prices + headlines |
| `compose(cfg, data, extra)` | card, spoken words, chat markdown, narrator data; no I/O; `extra` empty = plain wording | yes | yes | yes |
| `enrich(cfg, data, usage)` | search and model, optional | none | sentences | reasons |
| `speak_waits` | are the spoken words worth waiting for `enrich`? | no | yes | no |

The runner loops over the table and names no section. A new section is one row and its functions.
`build()` (chat, preview, new narration) waits for every `enrich`; the voice loop does not.

**When a section is spoken.** Pass it to the speaker as soon as its words are final, normally while the
previous one is still playing. If the previous audio has ended, wait at most 2 s more, then:
- fetched but not enriched: speak the plain wording, and update the card later;
- not fetched: move it to the back of the queue and speak the next ready one. Once only late sections
  remain, wait for each up to its own fetch timeout, then skip it and say so on its card.

**Projected** for a typical run, seconds after the transcript: handoff 1.0 to 2.7, system 3.5 to 4.6, news
from about 4.9, stocks straight after, finished near 32 for the same audio that took about 48 today.

## 7. Checkpoints

Do them in order. At each: add tests, run them and the replay benchmark, record results in section 9, and
continue only if the gate passes. If it fails, fix it or tell the user; do not loosen the gate. "Gap" is
silence between the end of one section's audio and the start of the next.

### 0. Instrument and take a baseline
- Append JSON lines to `paths.data("backend", "logs", "briefing.log")`: wall time for process start,
  each fetch, search and model call (start, end, ok), and each section's audio start and end. Time
  from the `transcript:` line in `listener.log` to these.
- Audio: give `speak()` an optional `on_start` callback and have the `speech.py` command line print its
  start and end. `speak_text` already captures that output.
- Ask the user, then take 3 spoken runs. First-word and handler times already have 17 runs.
- **Gate:** the logged stages explain at least 90% of each run, and the replay's "today" gap is within
  1 s of the real one. If not, correct the replay costs first.

### 1. Stock news
- `pvenv\Scripts\python.exe -m pip install yfinance==1.8.0` (the version in `locks/`). Set
  `yfinance>=1.8.0` in `requirements.txt` so a development install cannot drift back.
- Log the error `fetch_stock` swallows. Search only tickers that still have no news, in parallel.
- Make `stock_timeout_s` real (finding 10): `as_completed(futures, timeout=...)`, turn unfinished tickers
  into error rows, and do not join the stuck threads.
- **Gate:** all 4 tickers have headlines, 0 web searches on a normal run, a hung ticker costs no more
  than `stock_timeout_s`.

### 2. Prepare everything at once
- First, finding 8: a lock around `update_usage_summary`, written to a temp file and swapped in with
  `os.replace`. This covers threads. Two *processes* can still lose an update, as they can today.
- The section table and runner from section 6. Give the pool two threads per section, so an `enrich`
  waiting on its `fetch` can never starve it. `_Usage` is then written from threads: lock it.
- Pass `progress.sink` into the workers by hand. Do **not** copy the whole context: `delta_sink` would
  come along and mix two streamed replies into one chat message.
- Push a card when the plain version is ready and again when enriched. `Sandbox.tsx` must replace it in
  place (finding 11) and order first-time cards as configured. The "run" card stays last (it carries
  tokens and time).
- Chat, preview and the new narration still get complete sections, reasons included.
- **Gate:** replay "slow stocks model" gap equals the typical gap; typical chat reply is 2.2 s or less;
  reasons reach the card; 50 parallel usage updates add up exactly; `tests/test_briefing.py` passes.
- **Gate, more topics:** add two fake sections to the replay (1 s fetch + 1 s model, and an 8 s fetch). No
  other section starts later, and the total grows only by their audio and one normal gap each. Adding
  them touches the table only. Ten news topics fetch in 2 s or less.

### 3. One voice, synthesized ahead
- `feedback/speech.py --lines`: load the voice once, read one JSON line per utterance, synthesize ahead,
  play in order, print each start and end. `daily_briefing.py` starts it **before its heavy imports**.
  Not a thread in the briefing process (see section 4).
- Split `speak()` into synthesize and play, leaving its behaviour unchanged for other callers. Keep
  `_playback_lock`. The OpenAI voice streams; do not pre-synthesize it.
- If the speaker dies, log it and still write the flag.
- **Gate:** gaps between sections median 0.5 s or less, p90 1 s or less; no overlap with listener speech.

### 4. Speak at once
- Handler: print `SPEAK: <speak_handoff>`, start `daily_briefing.py`, exit. No metrics and no JSON file.
- System health becomes a normal section using `scripts/system_metrics.py`, which already does the
  thresholds, wording and settings on both systems. Query only the selected metrics, at the same time.
  The PowerShell metrics stay for `system_diagnosis`. Add `psutil` to `requirements.txt`: it is only
  there today because other packages pull it in.
- Expect small differences on Windows: CPU is a 0.5 s sample, the disk row is labelled "Disk C:\", and
  network is a connection to port 443 instead of a ping.
- The new narration also speaks the system line first, while it compiles. `already_announced` in
  `narration_payload` then stays true.
- Fix finding 6: clear the flag in the listener *before* `_handle_command`, and drop the later unlink.
  Clear it only when `pending_briefing_followup_until` is None: the wake word and hold-to-talk cancel a
  pending wait but the manual-wake hotkey does not, and the flag could then be the file gateway's. The
  gateway itself needs no change.
- Change both Windows and Linux.
- Delivery `sandbox` and plain mode stay silent; `deliver = voice` still speaks system health.
- **Gate:** first word 1.5 s or less after the transcript; handoff to system gap 1 s or less (the voice
  is still loading, so 0.5 s is not reachable here); follow-up prompt appears in all three delivery modes.
- If the first word misses: answer from the backend instead of a script, as `play_media` does
  (`BACKEND_ROUTES` in `routing/execute.py`). Saves about 0.4 s. Do not build it unless needed.

### 5. Deadlines
- The "when a section is spoken" rules in section 6, for late model calls **and** late fetches.
- Write the flag when the audio ends, then wait for leftover work, update its card and push "run". Do not
  let a leftover thread delay the flag file.
- **Gate:** with a faked model that hangs, no gap over 2.5 s and the plain headline is spoken. With a
  faked fetch that hangs, the other sections are spoken on time and the flag is still written.

### 6. Report back, then decide on preparing ahead (decision 1)
- Re-run the baseline, compare, and ask the user. It costs model calls on days it isn't asked for.

**Overall target:** total time = audio length + 3 s or less (today 38 to 61 s from the command).

## 8. Also watch

- Old narration with mode `plain` still speaks news and stocks, although the settings describe plain as
  screen only. It makes no model call. **The user decided (2026-12-12) to leave it alone for now.**
- Nothing can stop a briefing midway; the wake word cancels the follow-up, not the audio. Out of scope.
- Chat waits for the whole briefing. Checkpoint 2 makes it as slow as its slowest section instead of the
  sum. Streaming it is a separate, later change.
- Each section with an `enrich` adds one model call per briefing. Several at once can hit a free tier's
  per-minute limit, and failover then moves to the next provider.
- A new section id is switched **on** for existing users (`BriefingSettings._sections` adds missing ids
  as enabled). Add one that needs an account or costs credits as off.
- Outside the table, a new section still needs its id and settings in `backend/schemas/settings.py` and
  its UI parts: `client.ts`, `BriefingPanel.tsx`, `BriefingAdvanced.tsx`, and a card body in `Sandbox.tsx`.
- Ticker `ANT` resolves to Anthropic, PBC.
- If dependencies change: edit `requirements.txt`, run `python locks/compile.py` (needs `uv`), and
  run CI's three steps: `ruff check .`, `pytest`, `pip-audit` on the platform lock.

## 9. Results

Three spoken runs before and three after, same settings, 2026-12-12. Seconds from the start of the
handler, so routing (0.02 to 0.4 s) is extra. The "before" runs were corrected for a test fault: card
pushes had no backend and each waited out a 1.5 s timeout.

| | Before | After | Gate |
|---|---|---|---|
| Handler | 2.6 to 3.4 (4.3 median in the app) | 0.4 to 0.6 | |
| First word | 2.8 to 3.6 | 0.5 to 0.8 | 1.5 or less: pass |
| Gap, opening line to health | same sentence | 0.6, 0.9, 1.0 | 1 or less: pass |
| Gap, health to news | 2.3 to 3.0 | 0.0, 0.0, 0.6 | median 0.5, p90 1: pass |
| Gap, news to stocks | 5.8 to 7.1 | 0.0, 0.0, 0.0 | median 0.5, p90 1: pass |
| Finished | about 41 to 43 | 30.3, 30.4, 32.0 | audio + 3 or less: pass |
| Web searches | 4 | 0 | 0: pass |
| Yahoo headlines | 0 | 12 | all 4 tickers: pass |

Replay (`tests/bench_briefing.py`), new design, from the start of `main()`:

| Scenario | all silence | total | chat reply | searches | gaps |
|---|---|---|---|---|---|
| typical | 2.5 | 29.8 | 1.9 | 0 | 0, 0 |
| no Yahoo headlines | 2.5 | 29.8 | 1.9 | 4 | 0, 0 |
| slow news model (7.9 s) | 5.0 | 32.3 | 8.7 | 0 | 2.5, 0 |
| slow stocks model (26.5 s) | 2.5 | 29.8 | 27.0 | 0 | 0, 0 |
| news model hangs (45 s) | 5.0 | 32.3 | 45.8 | 0 | 2.5, 0 |
| slow news fetch (8 s) | 5.0 | 32.3 | 9.1 | 0 | 2.5, 0 (stocks go first) |
| two more topics | 2.5 | 39.8 | 8.0 | 0 | 0, 0, 0, 0 |

Differences from the plan:
- With the system section switched off, health is no longer mentioned at all. It used to be said anyway.
- News tabs open when the news is handed to the speaker, about 3 s in, not after it has been read.
- Card pushes have their own thread, so a slow backend cannot hold up the voice.
- A section that never arrives is skipped and logged. It gets no card.

**Live run by the user,** through the listener, 12-12 12:30: handler 0.8 s, finished 31.9 s after the
transcript, gaps 0.5 s (health to news) and 0.0 s (news to stocks), 12 headlines, follow-up asked at once.

**Not checked yet:** Linux, beyond a syntax check of its scripts.
