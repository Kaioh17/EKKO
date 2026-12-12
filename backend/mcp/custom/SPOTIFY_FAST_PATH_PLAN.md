# Spotify fast path: plan

Status: **built on 2026-12-11; results in 10f.** Written 2026-12-11 after a latency diagnosis.
This file is meant to be read cold by an agent with no prior context.
**The user agreed to both 9f questions on 2026-12-11. Spotify's files now live in `backend/mcp/custom/`;
older paths in sections 2 to 8 are from before the move.**
**Sections 9 and 10 (review and benchmark checkpoints) correct sections 4 and 5. Where they disagree,
section 9 wins, and build in the order given in 9e.**

Read `CLAUDE.md` first. The one rule that matters here: never run `git add`, `git commit`,
`git push` or any other git write. Give the user the commands instead.

## 1. The problem

A Spotify request is far too slow. A chat message, "What song is playing on spotify right now?",
took **40 s** to answer. Even with the network fixed, a simple request still takes **4 to 8.5 s**
and a play request 8 to 12 s. The target is about 0.2 to 0.4 s for plain commands.

## 2. How a Spotify request flows today

```
chat message or voice command
 -> chatbot/chat_listener.py _handle_text_command            (chat: backend/routers/chat.py _turn)
 -> routing/route.py Router.route
      "spotify" is a trigger word on the play_media intent, so ANY text containing it
      matches with score 1.000 and skips the embedding threshold (routing/intents.yaml ~L107-136)
 -> routing/execute.py execute()   handler "play_media", timeout 45 s (SLOW_HANDLERS)
 -> scripts/windows/play_media.ps1                           starts PowerShell
 -> pvenv python scripts/media_player.py "<raw utterance>"   new Python process
      handle(): if Spotify is chosen AND spotify_auth.connected():
          launch("spotify")       (tasklist check, os.startfile("spotify:"), +2 s sleep if it was closed)
          _agent(text)            asyncio.run(wait_for(agent.run(text), AGENT_TIMEOUT_S = 40))
 -> backend/mcp/agent.py run()
      spawns `python -m backend.mcp.spotify_server` over stdio (a NEW process each command)
      Gemini call 1 (picks a tool)  -> MCP tool call -> Gemini call 2 (words the reply)
      model = general llm.gemini_model "gemini-3.1-flash-lite", REST generateContent,
      thinkingLevel "minimal", MAX_STEPS 6
 -> exit 0 + a "SPEAK: <text>" stdout line -> execute.spoken_override -> reply shown/spoken
```

Where the pieces live:

| File | Role |
|---|---|
| `backend/mcp/spotify_server.py` | The MCP server (stdio). Tools: `play(query, kind)`, `pause`, `next_track`, `previous_track`, `set_volume`, `shuffle`, `add_to_queue`, `now_playing`, `list_devices`. Uses blocking `httpx`. `_do()` wakes a device and retries on 404 NO_ACTIVE_DEVICE. 403 means no Premium. |
| `backend/mcp/spotify_auth.py` | OAuth PKCE (no client secret, only the user's Client ID). Token stored in a file or the OS keyring (`config()["store"]`). Scopes: `user-read-playback-state user-modify-playback-state user-read-currently-playing`. Redirect `http://127.0.0.1:8888/callback`. |
| `backend/mcp/agent.py` | The Gemini tool-calling loop. Its docstring still says "test harness, not the voice path"; that is stale. |
| `backend/routers/spotify.py` | `/api/spotify` status, config, connect, disconnect, `/prompt` (Connections page "Try a prompt"). |
| `scripts/media_player.py` | The `play_media` handler: `parse_request`, `launch`, `play` (desktop-app fallback that only opens a search page), `handle`, `_agent`. |
| `routing/progress.py` | `progress.track(id, label)` live step events shown in chat and the voice avatar. New work should keep emitting steps. |
| `routing/execute.py` | Runs handlers. Exit 4 means "failed, but the SPEAK: line explains why". |
| `scripts/<os>/media_control.*` | Existing OS media-key transport (pause/next/previous). Fast, but hits whichever app has media focus and does nothing when Spotify is closed. |
| `tests/test_spotify_mcp.py` | Existing Spotify tests (no network; fakes keyring). |

The Spotify "MCP" is ekko's own server wrapping Spotify's normal Web API; it is not an official
Spotify MCP. The Client ID is Spotify's requirement (every Web API call must come from a
registered app), and the user supplies their own because unapproved Spotify apps work for only a
handful of users. Re-check Spotify's current developer-quota rules before relying on that.

## 3. Findings (measured 2026-12-08 and 2026-12-11)

### 3a. The 40 s was IPv6, now handled

The user's network advertised IPv6 that never connected. Blocking clients (`httpx.get`,
`urllib`) tried IPv6 first and waited the full connect timeout (15 s here) before using IPv4;
the async client used by the Gemini calls races both and was unaffected. That cost one 15 s
stall on the token refresh and another on the "now playing" request, which is the 40 s in the
log (the stored token's timestamp showed the refresh at 13:36:10, matching the log).
Forcing IPv4 in memory took the same request from 15.27 s to 0.07 s.

**Already built (uncommitted at the time of writing), do not redo:**
`backend/netcheck.py` (detector + `apply()` that makes name lookups IPv4-first), `backend/routers/network.py`
(`GET /api/network`, `POST /api/network/check`), setting `general.ip_version` (`auto` | `ipv4`),
`ekko-ui/src/components/panels/NetworkTip.tsx` (Home banner) and an Audio-settings row,
`tests/test_netcheck.py`. `spotify_server.py` calls `netcheck.apply()` at import. The listener
process does not call it yet (it does not import `backend`), so voice-path LLM fallback can
still stall on such a network.

### 3b. What remains after the network fix (a read-only "now playing" request)

| Stage | Time | Cause |
|---|---|---|
| PowerShell wrapper | 0.3 to 0.5 s | handler is a `.ps1` |
| Python imports in `media_player` | ~1.9 s | pulls routing, `backend.config`, the agent, `mcp`, `httpx` every command |
| `launch("spotify")` | ~0.4 s (+2 s if closed) | `tasklist` plus `os.startfile`, even for a question |
| Spawn MCP server + initialize + list_tools | 1.4 to 1.8 s | a fresh Python process per command |
| Gemini call 1 | 0.6 to 2.6 s | very variable; one of five calls hit a 30 s read timeout |
| Spotify tool call | 1.0 to 1.2 s | new TLS connection each call (~0.55 s vs ~0.1 s reused) + keyring read 0.3 s on first use |
| Gemini call 2 | 0.3 to 2.7 s | only rewords text the tool already returned |

Also: the agent's total budget is 40 s but a play request makes up to three Spotify calls (search,
play, plus a possible token refresh) and each previously could stall 15 s, so it could time out.
The retry loop around the Gemini call in `agent.py` is commented out.

## 4. Design: three lanes

A request takes the cheapest lane that can handle it. The tool functions stay plain Python;
MCP is only the wrapper the LLM uses, so the direct lane calls the functions in-process.

1. **Direct lane, no LLM (target 0.2 to 0.5 s):** rules map the phrase to a tool call.
2. **One-LLM lane (target 1.5 to 3 s):** one Gemini call picks the tool; the tool's own sentence is the reply (no second call).
3. **Multi-step lane:** today's agent loop, for compound requests only.

| Request | Lane | Tool |
|---|---|---|
| pause / resume / stop | Direct | `pause`, `play` with no query |
| skip / next / previous / go back | Direct | `next_track`, `previous_track` |
| volume up/down, set to N, mute | Direct | `set_volume` (up/down = current volume +/-10, needs a read of the current volume) |
| shuffle on/off, repeat off/track/context | Direct | `shuffle`, new `repeat` |
| what's playing / who sings this | Direct | `now_playing`, spoken as-is |
| restart song, go to 1:30 | Direct | new `seek` |
| play *Song* (by *Artist*) | Direct | one search, top track |
| play *Artist* / some *Artist* | Direct | one search, artist context |
| play the album *X* / *X* by *Artist* | Direct | one search, album context |
| play playlist *X* | Direct | one search, playlist context |
| queue *Song* / add to my queue | Direct | `add_to_queue` |
| which devices / play on my laptop | Direct | `list_devices`, new `device` option on `play` |
| my workout playlist, my liked songs | One-LLM (needs decision 1) | new library tools |
| something like *X*, a chill song, that song from *Arcane* | One-LLM | `play` / `add_to_queue` with a model-chosen query |
| queue three songs by *X* then play *Y* | Multi-step | agent loop |

**Ambiguous "play X".** Spotify search accepts several types in one call
(`type=track,artist,album,playlist`). Words like "album", "playlist", "artist", "by" decide the
kind. Otherwise: an artist whose normalised name equals the query wins; anything else plays the
top track. ("Play Drake" gets the artist, "play Hotline Bling" the song.) Verify the multi-type
search and its `limit` rules against Spotify's current Web API docs before relying on them.

**Unknown phrases fall through to the LLM lane.** A parser miss costs time, never correctness.

## 5. Work, in order

1. **Command parser for the direct lane.** Replace or extend `parse_request` in `scripts/media_player.py`
   (or a new small module both can import) so a phrase returns `(tool, args)` or `None`. Table-driven
   tests in the style of `media_player._self_check()` and `tests/`.
2. **Run Spotify in the backend process.** Direct lane calls the `spotify_server` functions in-process
   (no spawn, no MCP). The LLM lane uses a persistent MCP session started once on first use (a small
   host module in `backend/mcp/`), which later MCP servers can reuse. Do not build a generic
   registry before a second server exists.
3. **Make `play_media` thin.** The handler POSTs the utterance to a new backend route (for example
   `POST /api/spotify/command`) instead of importing the stack itself. Precedent for a handler talking
   to the backend: `scripts/ekko_ui.py` (uses `EKKO_BACKEND_URL` and the `X-Ekko-Token` header /
   `EKKO_API_TOKEN`). Check that a handler subprocess actually inherits those variables on both the
   chat path (`_run` in `routing/execute.py` passes `env=None`, so it inherits) and the voice path.
   If the backend is unreachable, fall back to today's path so CLI use and tests still work.
4. **Do not open the Spotify app for anything but play and queue.** Pause, skip, volume and
   what's-playing must not call `launch()`. For play/queue, open the app only if no device is active.
5. **One shared `httpx.Client` and an in-memory token.** Keep the refresh logic, the 404 device-wake retry,
   the 403 Premium message, and `netcheck.apply()`.
6. **One LLM call, no rewording.** In the LLM lane, return the tool result text as the reply. Keep the
   loop only for multi-step requests. Re-enable a small retry on 429/503 for the Gemini call.
7. **New tools:** `repeat`, `seek`, `resume` (or `play` with no query), `device` option on `play`.
   None needs new Spotify permissions.
8. **Timing in the log.** The chat router logs `received message` and `replied via ...` only. Add
   per-stage milliseconds (the `progress` step events already carry `ms`) so the next slowdown is
   visible without a diagnosis session.
9. **Trigger fix:** a bare "spotify" in the text currently forces `play_media` (score 1.000), so
   "pause spotify" and "what's playing on spotify" go through the heavy path. Once the direct lane
   exists they land there; keep the trigger but route by the parser.
10. **Docs and tests.** Update `routing/README.md` and the stale docstring in `agent.py`; add a
    `CHANGELOG.md` entry in the existing format; extend `tests/test_spotify_mcp.py` or add a test file.

### Expected timings (estimates from the measured stage costs, not measured results)

| Request | Now | After |
|---|---|---|
| skip, pause, volume, what's playing | 4 to 8 s | ~0.2 to 0.4 s |
| play a named song, artist or album | 8 to 12 s | ~0.6 to 1 s |
| fuzzy request | 8 to 12 s | ~2 to 3 s |

## 6. Open decisions for the user

Ask before building the part each one affects.

1. **Library access.** "Play my workout playlist", "my liked songs", "like this song" need extra scopes
   (`playlist-read-private`, `user-library-read`, `user-library-modify`; recently-played needs
   `user-read-recently-played`). Adding scopes means every user reconnects Spotify once. Proposal: ship
   it last. Not decided.
2. **Pause/skip via OS media keys vs the Spotify API.** Proposal: use the API when Spotify is
   connected, media keys otherwise. Not decided.
3. **Plain "play X" default.** Proposal: artist on an exact name match, otherwise the top track.
   Alternative: ask when a name matches both. Not decided.

Playback control needs Spotify Premium; that is Spotify's rule and cannot be worked around.

## 7. How to measure (so results can be compared with section 3b)

Use the existing step events rather than guessing. A throwaway script (write it in the scratchpad,
not the repo) can set `routing.progress.sink` to collect events, call
`backend.mcp.agent.run("What song is playing on spotify right now?")` three times and print each
step's `ms`. To time a single Spotify request, time `httpx` against `https://api.spotify.com/v1/me/player`
with a new client per request versus one reused client. Check IPv6 with `python -m backend.netcheck`.
Run Python with `-B` and the repo's `pvenv\Scripts\python.exe`.

Run tests with `pvenv\Scripts\python.exe -B -m pytest tests/test_spotify_mcp.py tests/test_netcheck.py -q`.
`tests/conftest.py` gives every test a throwaway data dir and a fixed API token (`AUTH` header, `client`
fixture); never touch the user's real Spotify token or keyring in tests (see the fixture in
`tests/test_spotify_mcp.py`).

## 8. Constraints and conventions

- Windows 11, PowerShell/Bash, repo venv at `pvenv`. Handlers live under `scripts/<os>/`.
- Follow the repo's lean style: no speculative abstractions; mark deliberate shortcuts with a
  `# ponytail:` comment naming the ceiling and the upgrade path.
- Security rule from `routing/execute.py` and `scripts/media_player.py`: user text never reaches a
  shell line; it goes only into argument lists, percent-encoded URIs or API parameters. Keep it that way
  in the new command route (validate its body length like `PromptIn` in `backend/routers/spotify.py`).
- `backend/` routers are registered in `backend/main.py`; settings live in
  `backend/schemas/settings.py` and the UI mirror in `ekko-ui/src/api/client.ts`.
- Never run git write commands (see `CLAUDE.md`). Never add an agent as author or co-author in any artifact.

## 9. Review (2026-12-11): holes and corrections

Checked against the code, read-only timing probes, and Spotify's current docs. **Measured** = run on
this machine for this review. **Read** = seen in the code or docs. Nothing was played and the stored
Spotify token was not used.

### 9a. Blockers: the plan misses its target without these

**B1. Most plain commands never reach `play_media`.** Section 5 step 9 only considers text containing
"spotify". Measured with `routing/route.py --batch` at the live threshold (0.58), 34 music phrases
modelled on the section 4 table:

| Result | Count | Examples |
|---|---|---|
| `play_media` | 5 | pause spotify, play my liked songs, add this to my queue |
| no match, so a general LLM call runs first | 22 | pause, skip, next song, what's playing, play drake, play hotline bling |
| `volume_control` (system volume) | 4 | set the volume to 40, mute |
| `volume_control`, missing slot | 3 | pause the music, stop the music, restart the song |

A perfect direct lane would speed up 5 of 34.
*Fix:* call the parser inside `Router.route`, before the embedding match, in the same place and for the
same reason as `_trigger_match`. A parse gives a MATCHED `play_media` bundle. This covers chat and voice.

**B2. The handler process alone exceeds the target.** Measured: an empty PowerShell takes 0.31 s, and
PowerShell plus Python importing only `urllib` takes 0.55 s, before any work. A thin `.ps1` handler
(step 3) cannot reach 0.2 to 0.4 s.
*Fix:* in `routing/execute.py`, `execute()` POSTs `play_media` to `/api/spotify/command` itself and
starts the script only as the fallback. Both chat and voice already go through `execute()`. Update its
docstring, which says handlers are the only thing it runs.

**B3. The fallback can run a command twice.** "If the backend is unreachable, fall back" is safe only
when the connection is refused. After a timeout the backend may already have skipped or queued, so
falling back would do it again.
*Fix:* fall back on connection refused only. On a timeout, say so. Never auto-retry `next`, `previous`
or `queue` after the request was sent.

**B4. "A parser miss costs time, never correctness" is only half true.** A parser that returns `None` is
safe. One that matches wrongly does the wrong thing: "play something like drake", "play my liked songs",
"queue three songs by drake then play hello" and "play that song from arcane" all fit a naive `play X`
or `queue X` rule.
*Fix:* the parser must reject on fuzzy or compound markers (like, something, that song, my, then, a
number before "songs"), and checkpoint 2 gates on zero wrong matches.

### 9b. Correctness holes

- **C1. Every 403 is reported as "needs Premium".** Spotify also returns 403 "Restriction violated" to
  Premium users, for example for unsupported volume control (developer forum reports, not documented).
  Today the LLM can soften that; the direct lane would speak it. Read the error body and give the
  Premium message only when it says so.
- **C2. Other errors would be spoken raw.** `raise_for_status()` text contains a URL. Add short sentences
  for 401, 429, 5xx and timeouts.
- **C3. Waking a device is wrong for pause and skip.** `_do` wakes `devices[0]` for any 404 under
  `/me/player`. With Spotify closed, "pause" would poll for 6 s or more, or move playback to another
  device such as a speaker. Wake only for play and queue, and prefer this computer.
- **C4. Refresh tokens now expire 180 days after sign-in**, and refreshing does not extend that (Spotify,
  June 2026). `connected()` only checks that a token exists, so the UI would say connected while every
  command fails. On `invalid_grant`, clear the token and say "reconnect Spotify".
- **C5. The in-memory token needs rules.** Put a lock around refresh, since a returned refresh token
  replaces the old one, and two concurrent refreshes can invalidate each other. Drop the cached token in
  `save_token`, `clear_token` and `set_config`.
- **C6. Step events disappear.** `progress.sink` is a context variable, so steps emitted in the new route
  do not reach the chat turn or the voice avatar. Stream them as NDJSON like `/api/chat/stream`, and have
  `execute()` pass them to its own sink.
- **C7. `now_playing` breaks on podcasts** (episodes have no `artists`), and its device and volume suffix
  reads badly aloud once no LLM rewords it.
- **C8. `_find` can crash** if Spotify returns a null search item (forum-reported for playlists). Skip nulls.
- **C9. The trigger still grabs questions.** "How do I cancel my spotify subscription" and "is spotify
  down" score 1.000 on `play_media`. When the parser returns `None` and there is no play or queue word,
  let them go to the general LLM.
- **C10. Volume is ambiguous.** "Set the volume to 40" is system volume today. See decision 4.

### 9c. Simplifications: build less

- **S1. No persistent MCP session (drop that half of step 2).** Measured: in the backend process,
  `mcp.list_tools()` takes 0.5 ms, the decorated tools are still plain functions, and `mcp.call_tool()`
  runs them on a worker thread, so it does not block the event loop. `agent.run` can use the server
  object directly. Note that `call_tool` raises `ToolError` in-process, with the prefix "Error executing
  tool X: ", instead of returning `is_error`.
- **S2. The slow Spotify calls are mostly client creation, not TLS.** Measured: `httpx.Client()` takes 0.45
  to 0.66 s to construct, and `httpx.get()` builds one per call. A request on a new connection takes 0.12
  to 0.20 s, on a reused one about 0.05 s. One shared client is therefore the biggest single win, and it
  must also serve `spotify_auth`. `httpx` drops idle connections after 5 s by default; raising
  `keepalive_expiry` gains about 0.07 s more (a connection idle for 150 s still worked).
- **S3. Spotify can settle "play X".** `GET /search` gained `best_match=true` in December 2026: one best
  hit across all requested types. Try it before writing the exact-name rule in section 4; it may settle
  decision 3. Search `limit` is now at most 10, and artist/track `popularity` is gone, so popularity
  cannot break ties.
- **S4. Installed app.** There, `sys.executable -m backend.mcp.spotify_server` runs `ekko-backend.exe`,
  whose entry point ignores `-m` and would start a second backend (read in `packaging/entry.py`, not
  run). `play_media.ps1` also needs a Python the installed app does not ship. B2 and S1 remove both problems.
- **S5. Warm up.** Importing `spotify_server` takes 2.5 s. Do it in the existing `chat-warmup` thread, or
  the first command pays for it.

### 9d. Facts to update

- Section 2: Spotify's Development Mode is now the Personal tier: the owner (who needs Premium) plus up to
  five other users.
- Decision 1: library writes moved to `/me/library`, and playlist `/tracks` became `/items`. Build against those.
- The base is uncommitted. Commit the IPv6 work first so each checkpoint has a clean diff.

### 9e. Corrected order

0. Timing (old step 8) and the baseline.
1. Shared client, token cache and error messages (step 5, C1 to C5, C7, C8).
2. Parser and routing (steps 1 and 9, B1, B4, C9).
3. In-process route called from `execute()` (steps 2 to 4, B2, B3, C6, S1, S5).
4. `play X` resolution (S3).
5. One-call LLM lane (step 6).
6. `repeat`, `seek`, `device` (step 7), docs and changelog (step 10).

### 9f. Decisions needed

Decisions 1 to 3 in section 6 still stand. Recommendations: 1, ship last. 2, yes, API when connected,
media keys otherwise. 3, use `best_match`. New:

4. **"Volume" with no app named.** Recommended: keep it as system volume, and change Spotify's only when
   "spotify" is said. *Affects checkpoint 2.*
5. **"Play X" with no app named** would skip the embedding match and go straight to music, so "play chess"
   searches Spotify. Recommended: accept that. *Affects checkpoint 2.*

## 10. Benchmark checkpoints

Stop at each checkpoint, record the numbers in 10c, and continue only if its gate passes. If a gate
fails, fix it or tell the user; do not loosen it silently.

### 10a. Method

- **Timed span:** command text received to reply text ready. Speech recognition and TTS are excluded.
  Measure chat with `POST /api/chat` (`stats.total_s`) and voice with `route_ms` + `exec_ms` in the segment log.
- **Runs:** 20 per phrase on the direct lane, 10 on LLM lanes. Report median and p90, plus the first run
  after a backend start separately. Include 5 runs spaced 60 s apart, since real commands arrive on idle
  connections.
- **Conditions:** backend warm, Spotify open on this computer, `python -m backend.netcheck` recorded.
  Compare numbers only from the same network.
- **Phrase sets**, in one file used by every checkpoint:
  - **R** read-only: what's playing; which devices can spotify play on
  - **T** transport: pause; resume; skip; previous song; set spotify volume to 40; shuffle on
  - **P** play: play hotline bling; play drake; play the album views by drake; queue hotline bling
  - **F** fuzzy: play something like drake; play that song from arcane
  - **M** multi-step: queue three songs by drake then play hello
  - **N** must not be a direct command: all of F and M, play my liked songs, how do i play chess, how do i
    cancel my spotify subscription, is spotify down
- **Correctness:** for T, P and F, read `/me/player` (or the queue) afterwards. A fast wrong answer is a failure.
- **Consent:** only R is silent. T, P, F and M change what is playing, and F and M use Gemini quota.
  **Ask the user before each run of those sets.**
- The benchmark script stays in the scratchpad. Parser cases go in `tests/`.

### 10b. Checkpoints and gates

| # | After | Measure | Gate |
|---|---|---|---|
| 0 | Timing in the log, no behaviour change | Baseline for all sets; reach = share of R, T, P phrases that get to `play_media` | Stage times add up to within 10% of the total. Existing tests pass. |
| 1 | Shared client, token cache, errors | One authenticated `GET /me/player`, warm; mocked 401, 403 (both kinds), 404, 429, 5xx, `invalid_grant`, null item, episode | Median 0.15 s or less, p90 0.3 s or less. Each error gives its own sentence with no URL. Two concurrent refreshes make one token request. Pause with no device fails within 1 s. |
| 2 | Parser and routing | Parser table test; `route.py --batch` on all sets; `routing/calibrate.py` before and after | **0 wrong matches on N.** 100% of R, T, P reach the direct lane. Parser under 1 ms. No other intent's calibration gets worse. |
| 3 | In-process route via `execute()` | R and T, chat and voice; process count; backend stopped; backend made to time out | Median 0.4 s or less, p90 0.8 s or less, first run 1 s or less. 0 new processes. Backend stopped: the script still works. Timeout: the command runs at most once. Steps show in chat and avatar. |
| 4 | `play X` resolution | P, plus 20 names the user picks (songs, artists, albums) | Median 1.0 s or less, p90 1.5 s or less with Spotify open. At least 18 of 20 play what the user meant. |
| 5 | One-call LLM lane | F and M | F: median 3 s or less, p90 6 s or less, exactly 1 Gemini call. M: all actions done, in order. A mocked 503 recovers after one retry. |
| 6 | New tools, docs | Everything again, plus the full test suite | All earlier gates still pass. The installed build runs one R and one T command without starting a second backend. |

Gates 3 to 5 come from the estimates in section 4, not from results. If checkpoint 0 or 1 shows Spotify
itself is slower than assumed, revise them once, with the user, and write down why.

### 10c. Results

Reference points from section 3b (2026-12-08 and 2026-12-11): what's playing 4 to 8.5 s, play 8 to 12 s.
Routing reach from the 9a probe: 5 of 34.

| # | Date | Reach | R median / p90 | T median / p90 | P median / p90 | F median / p90 | Gate | Notes |
|---|---|---|---|---|---|---|---|---|
| 0 | | | | | | | | |
| 1 | | n/a | | | | | | |
| 2 | | | | | | | | |
| 3 | | | | | | | | |
| 4 | | | | | | | | |
| 5 | | | | | | | | |
| 6 | | | | | | | | |

### 10d. Sources

- Search reference: https://developer.spotify.com/documentation/web-api/reference/search
- February 2026 changes: https://developer.spotify.com/documentation/web-api/references/changes/february-2026
- December 2026 changes: https://developer.spotify.com/documentation/web-api/references/changes/december-2026
- Refresh tokens: https://developer.spotify.com/documentation/web-api/tutorials/refreshing-tokens
- 403 "Restriction violated" reports: https://community.spotify.com/t5/Spotify-for-Developers/Player-command-failed-Restriction-violated/td-p/5987728

### 10e. Record before the build (2026-12-11) and the goal

Measured by calling `routing.execute.execute()` on a `play_media` bundle, the path chat and voice both
take, with Spotify open and IPv6 fine (27 live commands).

| Set | Runs | Median | Range | Worked |
|---|---|---|---|---|
| R read-only | 6 | 13.5 s | 11.0 to 22.0 s | 6/6 |
| T transport | 13 | 15.2 s | 10.2 to 38.0 s | **1/13** |
| P play, queue | 7 | 14.0 s | 11.5 to 21.1 s | 6/7 |
| F fuzzy | 1 | 13.6 s | | 1/1 |

Also seen: 403s spoken as "needs Premium" although play works (C1), and `execute()` crashing while
decoding handler stderr (`UnicodeDecodeError`, cp1252).

| Lane | Gate (10b) | Stretch goal |
|---|---|---|
| Direct command | median 0.4 s | median 0.15 s |
| Play a named thing | median 1.0 s | median 0.6 s |
| Fuzzy (one LLM call) | median 3 s | median 2 s |

Success rate is part of the goal: every command that today's path can do must still work.

### 10f. Results after the build (2026-12-11)

Router plus `execute()`, live, same machine and network as 10e. Chat = the in-process call; voice =
over HTTP to the running backend. Player state was read back after each command. `POST /api/chat` and
spoken commands were not timed.

| Set | Before | Chat median / p90 | Voice median | Gate | Stretch |
|---|---|---|---|---|---|
| R read-only | 13.5 s | 0.12 / 0.21 s | 0.13 s | met | met |
| T transport | 15.2 s, 1/13 worked | 0.20 / 0.23 s | 0.21 s | met | **missed (0.15 s)** |
| P play, queue | 14.0 s | 0.63 / 0.85 s | 0.73 s | met | about met (0.6 s) |
| F fuzzy | 13.6 s | 1.0 to 5.7 s over 4 runs | not run | median about met | **not met (2 s)** |

- T is one Spotify round trip; the stretch goal was below what the API allows from here.
- The only T "failures" were "previous" after playing a single song, where there is none.
- F is set by the model: usually 0.5 s, with stalls, 503s and 429 rate limits.
- Reach: 32 of 34 probe phrases (from 5); the other two are system volume by choice.
- Calibration phrases: one change, a gain ("play kendrick lamar").

Not done: the installed (frozen) build, a live multi-song queue, the 20-name "play X" accuracy set
(checkpoint 4), and a live `invalid_grant` or Premium error (tests only).

Known, unchanged from before: a single song plays on its own, so "skip" and "previous" after it have
nowhere to go. Playing it inside its album would fix that but keeps playing the album afterwards.

