import { backend } from "./backend";

export interface Slot {
  name: string;
  type: string;
  values: string[];
  triggers: string[];
}

export interface Intent {
  key: string;
  examples: string[];
  handler: string;
  slots: Slot[];
}

export interface Domain {
  key: string;
  threshold: number;
  continuity_boost: number;
}

export interface MemoryLine {
  date: string;
  text: string;
}

export interface LongTermMemory {
  sections: Record<string, MemoryLine[]>;
}

// FastAPI error body -> one readable line (422 lists, 409 {message}, plain strings).
function errorDetail(body: unknown): string | null {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail))
    return detail.map((d: { loc?: unknown[]; msg?: string }) => `${d.loc?.[d.loc.length - 1] ?? "?"}: ${d.msg}`).join("; ");
  if (detail && typeof detail === "object" && "message" in detail) return String(detail.message);
  return null;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const { url, token } = await backend();
  const res = await fetch(`${url}${path}`, {
    ...init,
    headers: { ...init?.headers, "X-Ekko-Token": token },
  });
  if (!res.ok) {
    const detail = errorDetail(await res.json().catch(() => null));
    throw new Error(detail ?? `${init?.method ?? "GET"} ${path} -> ${res.status}`);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

export const getLongTermMemory = () => request<LongTermMemory>("/api/memory/long-term");

const JSON_HEADERS = { "Content-Type": "application/json" };

// Long-term lines are addressed by section + index; `expected` is the text the
// UI saw there, so an edit made elsewhere in the meantime is a 409, not a wrong write.
export const addLongTermLine = (section: string, text: string) =>
  request<LongTermMemory>("/api/memory/long-term/lines", {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({ section, text }),
  });
export const editLongTermLine = (section: string, index: number, expected: string, text: string) =>
  request<LongTermMemory>("/api/memory/long-term/lines", {
    method: "PUT",
    headers: JSON_HEADERS,
    body: JSON.stringify({ section, index, expected, text }),
  });
export const deleteLongTermLine = (section: string, index: number, expected: string) =>
  request<LongTermMemory>(
    `/api/memory/long-term/lines?${new URLSearchParams({ section, index: String(index), expected })}`,
    { method: "DELETE" },
  );

export interface DayTurn {
  ts: string;
  source: string;
  kind: string;
  user: string;
  assistant: string;
  cls: TurnClass; // drop | ephemeral | keep: what the exchange is worth in the window
}

export type TurnClass = "drop" | "ephemeral" | "keep";

export interface DayLog {
  turns: DayTurn[];
  window_hours: number;
  token_budget: number;
  tokens_est: number;
  truncated_turns: number;
}

export const getDayLog = () => request<DayLog>("/api/memory/day-log");
export const deleteDayTurn = (ts: string) =>
  request<void>(`/api/memory/day-log/turn?${new URLSearchParams({ ts })}`, { method: "DELETE" });
export interface AiContext {
  sections: { name: string; text: string; tokens: number }[];
  total_tokens: number;
}

export const getContext = () => request<AiContext>("/api/memory/context");

export type ReviewAction = "file" | "memory" | "discard";

export interface ReviewItem {
  id: string; // ts of the newest version
  title: string;
  preview: string;
  filename: string; // suggested
  expires_at: string;
  versions: number;
}

export const getReview = () => request<{ items: ReviewItem[] }>("/api/memory/review");
export const resolveReview = (id: string, action: ReviewAction, filename?: string, folder?: string) =>
  request<{ message: string }>("/api/memory/review/resolve", {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({ id, action, filename, folder }),
  });

export const trimDayLog = () =>
  request<{ removed: number; tokens_freed: number }>("/api/memory/day-log/trim", { method: "POST" });
export const clearDayLog = () => request<void>("/api/memory/day-log", { method: "DELETE" });

// The live conversation window: the newest turns, whole, that every LLM call sees.
export interface ConversationWindow {
  turns: DayTurn[];
  tokens_est: number;
  budget: number;
  evicted_turns: number;
}

export interface TodaySummary {
  date: string;
  summary: string;
  topics: string[];
  covered_until: string;
  updated_at: string;
  pending_turns: number;
}

export const getWindow = () => request<ConversationWindow>("/api/memory/window");
export const getTodaySummary = () => request<TodaySummary | null>("/api/memory/today-summary");
export const refreshTodaySummary = () =>
  request<TodaySummary | null>("/api/memory/today-summary/refresh", { method: "POST" });
export const clearTodaySummary = () => request<void>("/api/memory/today-summary", { method: "DELETE" });

export interface ArchiveEntry {
  key: string;
  date: string;
  summary: string;
  topics: string[];
  turns: number;
  details: string;
}

export interface Archive {
  entries: ArchiveEntry[];
  keys_sent: number;
  key_cap: number;
}

export const getArchive = () => request<Archive>("/api/memory/archive");
export const deleteArchiveEntry = (key: string) =>
  request<void>(`/api/memory/archive?${new URLSearchParams({ key })}`, { method: "DELETE" });

export const getIntents = () => request<Intent[]>("/api/routing/intents");
export const getThreshold = () => request<{ threshold: number }>("/api/routing/threshold");
export const getDomains = () => request<Domain[]>("/api/routing/domains");

// The analytics line under a reply (backend/schemas/chat.py ChatStats).
export interface ChatStats {
  handled_by: "router" | "llm" | "none";
  total_s: number;
  provider: string | null;
  model: string | null;
  llm_s: number | null;
  tokens: { input: number | null; output: number | null; cached: number | null } | null;
  cost_usd: number | null;
  budget: { spent_usd: number; cap_usd: number } | null;
  failover_from: string[];
  web_search: boolean;
  web_research: boolean;
  sources: number;
  recall_hits: number;
  domain: string | null;
  truncated: boolean;
  context_turns: number | null;
  context_tokens: number | null;
  error: string | null;
}

export interface ResearchOffer {
  query: string;
  urls: string[];
}

export interface ChatReply {
  reply: string;
  model: string | null;
  stats: ChatStats | null;
  research_offer?: ResearchOffer | null;
}

// Saved chat transcript (backend/db.py chat_messages). Separate from the memory day log.
export interface ChatDay {
  day: string; // YYYY-MM-DD
  count: number;
}

export interface ChatHistoryMessage {
  id: number;
  ts: string;
  role: "user" | "assistant";
  text: string;
  model: string | null;
  stats: ChatStats | null;
}

export const getChatDays = () => request<ChatDay[]>("/api/chat/days");
export const getChatHistory = (day?: string) =>
  request<ChatHistoryMessage[]>(`/api/chat/history${day ? `?day=${encodeURIComponent(day)}` : ""}`);

// The user said yes: open the offered pages in Brave.
export const acceptResearch = (offer: ResearchOffer) =>
  request<void>("/api/chat/research", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(offer),
  });

export const sendChat = (message: string, provider?: string) =>
  request<ChatReply>("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message, provider: provider || null }),
  });

// One line of "what ekko is doing now" (routing/progress.py). The same id arrives again as its state changes.
export interface ProgressStep {
  id: string;
  label: string;
  state: "running" | "done" | "warn" | "failed" | "skipped";
  detail: string;
  ms: number | null; // set once the step has finished
}

// POST /api/chat/stream (NDJSON): onText gets the whole answer so far each time it grows;
// onStep gets each progress step as it starts and as it finishes.
export async function streamChat(
  message: string,
  provider: string | undefined,
  onText: (text: string) => void,
  onStep?: (step: ProgressStep) => void,
): Promise<ChatReply> {
  const { url, token } = await backend();
  const res = await fetch(`${url}/api/chat/stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Ekko-Token": token },
    body: JSON.stringify({ message, provider: provider || null }),
  });
  if (!res.ok || !res.body) {
    throw new Error(errorDetail(await res.json().catch(() => null)) ?? `POST /api/chat/stream -> ${res.status}`);
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split("\n");
    buffer = lines.pop() ?? "";
    for (const line of lines.filter(Boolean)) {
      const event = JSON.parse(line) as { text?: string; step?: ProgressStep; done?: ChatReply; error?: string };
      if (event.error) throw new Error(event.error);
      if (event.done) return event.done;
      if (event.step) onStep?.(event.step);
      if (event.text !== undefined) onText(event.text);
    }
  }
  throw new Error("Lost the connection to ekko before it finished replying.");
}

export const sendWake =() => request<{ sent: string }>("/api/wake", { method: "POST" });
export const sendStop = () => request<{ sent: string }>("/api/stop", { method: "POST" });
export const restartListener = () => request<{ started: boolean }>("/api/restart", { method: "POST" });

export const answerApproval = (id: string, approved: boolean) =>
  request<void>(`/api/approvals/${id}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ approved }),
  });

export interface GeneralSettings {
  vad_threshold: number;
  wake_word: string;
  wake_threshold: number;
  verify_threshold: number | null; // null = auto
  command_verify_threshold: number;
  routing_threshold: number;
  min_silence_ms: number;
  command_min_silence_ms: number;
  active_window_s: number;
  feedback_tail_ms: number;
  preroll_ms: number;
  min_command_ms: number;
  max_no_speech_prob: number;
  min_avg_logprob: number;
  input_device: string | null; // null = system default
  output_device: string | null;
  whisper_model: "auto" | "tiny" | "base" | "small" | "medium" | "large-v3";
  whisper_device: "auto" | "gpu" | "cpu";
  whisper_cpu_threads: number; // 0 = auto
  push_to_talk: boolean;
  push_to_talk_hotkey: string; // in the keyboard package's spelling: "ctrl+alt+space"
  ack_style: "speech" | "chime" | "none";
  ack_phrase: string;
  preferred_music_platform: "auto" | "spotify" | "apple_music";
  ip_version: "auto" | "ipv4";
  stt_engine: "auto" | "whisper" | "parakeet";
  parakeet_model: string; // an id from getSttModels()
  custom_words: string[];
  word_correction_threshold: number; // 0 = off
  no_save: boolean;
  no_verify: boolean;
  no_transcribe: boolean;
  no_execute: boolean;
  no_llm_fallback: boolean;
  no_manual_wake: boolean;
  no_hard_stop: boolean;
}

// Every settings section (backend/routers/settings.py SECTIONS) shares these routes.
export const getSettings = <T,>(section: string) => request<T>(`/api/settings/${section}`);
export const patchSettings = <T,>(section: string, changes: Partial<T>) =>
  request<T>(`/api/settings/${section}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(changes),
  });
export interface AudioState {
  available: boolean; // false = PyAudio missing / no audio hardware
  input: { name: string; index: number }[];
  output: { name: string; index: number }[];
  default_input: string | null;
  default_output: string | null;
  volume: { level: number; muted: boolean } | null; // null = volume control unsupported
}
export const getAudio = () => request<AudioState>("/api/audio");
export const setVolume = (v: { level?: number; muted?: boolean }) =>
  request<{ level: number; muted: boolean }>("/api/audio/volume", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(v),
  });
export interface SttHardware {
  gpu: boolean;
  cores: number;
  auto_threads: number;
}
export const getSttHardware = () => request<SttHardware>("/api/stt/hardware");
export interface SttCalibration {
  model: string;
  threads: number;
  timings_ms: Record<string, number>;
}
// Slow: times the CPU model at several thread counts (one model load each).
export const calibrateStt = () => request<SttCalibration>("/api/stt/calibrate", { method: "POST" });
export interface SttModel {
  id: string;
  label: string;
  size_mb: number;
  downloaded: boolean;
  state: "idle" | "running" | "done" | "error";
  progress: number; // 0-1
  error: string | null;
}
export const getSttModels = () => request<SttModel[]>("/api/stt/models");
export const downloadSttModel = (id: string) => request<{ state: string }>(`/api/stt/models/${id}/download`, { method: "POST" });
export interface SttEngineInfo {
  engine: "whisper" | "parakeet";
  model: string;
  device: "cpu" | "cuda";
  threads: number | null;
  requested: string;
  fallback_reason: string | null;
}
export interface SttRecent {
  n_segments: number; // requests in the window (the last 50)
  accepted: number;
  rejected: Record<string, number>; // reason -> count
  stt_p50_ms: number | null;
  stt_p90_ms: number | null;
  overflows: number;
}
// engine is null until the listener has started and loaded one.
export const getSttStatus = () => request<{ engine: SttEngineInfo | null; recent: SttRecent }>("/api/stt/status");
export const resetSettings =<T,>(section: string) =>
  request<T>(`/api/settings/${section}/reset`, { method: "POST" });

export interface LlmUsage {
  provider: string;
  calls: number;
  avg_latency_s: number | null;
  tokens: number;
  cached_tokens: number;
  cost_usd: number | null;
}

export interface GeneralOverview {
  llm_total: LlmUsage;
  llm_providers: LlmUsage[];
  routing: {
    recent_scores: number[];
    match_rate: number | null;
    threshold: number;
    last_status: "matched" | "missing_slot" | "no_match" | null;
    last_intent: string | null;
  };
  memory: { accepted: number; rejected: number; in_window: number };
  hotkeys: { name: string; chord: string; enabled: boolean }[];
  ekko_os: string | null;
}

// Provider names come from GET /api/llm/providers (llm_fallback/catalog.py); the UI keeps no list of them.
export type Provider = string;

export interface ProviderInfo {
  name: Provider;
  label: string;
  kind: string;
  detail: string;
  key_env: KeyName | null;
  paid: boolean;
  model_setting: "gemini_model" | "groq_model" | "openai_model" | "claude_api_model" | null;
  models: { id: string; label: string; note: string }[];
  model: string | null;
}

export const getProviders = () => request<ProviderInfo[]>("/api/llm/providers");

export interface LlmSettings {
  provider: Provider;
  failover_enabled: boolean;
  failover_order: Provider[];
  failover_cooldown_s: number;
  research_enabled: boolean;
  gemini_model: string;
  groq_model: string;
  openai_model: string;
  claude_api_model: string;
  budget_usd: Record<Provider, number>;
}

export type SearchProvider = "brave" | "tavily";

export interface SearchSettings {
  provider: SearchProvider;
  max_results: number;
}

export interface SearchProviderInfo {
  name: SearchProvider;
  label: string;
  kind: string;
  detail: string;
  key_env: KeyName;
  key_url: string;
  dashboard_url: string;
  cost: string;
  pros: string;
  cons: string;
  steps: string[];
  live_usage: boolean;
}

export interface SearchUsage {
  searches_this_month: number;
  last_ms: number | null;
  last_at: number | null;
  last_error: string | null;
  remaining: number | null; // provider-reported quota left, when its headers say so
  live: { used: number | null; limit: number | null; plan: string | null } | null;
}

export const getSearchProviders = () => request<SearchProviderInfo[]>("/api/search/providers");
export const getSearchUsage = () => request<Record<SearchProvider, SearchUsage>>("/api/search/usage");
export const testSearchProvider = (name: SearchProvider) =>
  request<{ elapsed_ms: number; results: number }>(`/api/search/test/${name}`, { method: "POST" });

export interface SystemSettings {
  os: "auto" | "windows" | "linux" | "mac";
}

export interface VoiceSettings {
  tts_engine: "piper" | "openai" | "kokoro" | "chattts";
  tts_streaming: boolean;
  openai_tts_model: string;
  openai_tts_voice: string;
  openai_tts_instructions: string;
  kokoro_voice: string;
  chattts_seed: number;
}

export type KeyName = string; // an env var name; GET /api/keys lists the valid ones
export type KeyStatus = Record<KeyName, { set: boolean; last4: string | null }>;

export const getKeys = () => request<KeyStatus>("/api/keys");
export const setKey = (name: KeyName, value: string) =>
  request<void>(`/api/keys/${name}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ value }),
  });
export const deleteKey = (name: KeyName) => request<void>(`/api/keys/${name}`, { method: "DELETE" });

export const getGeneralOverview = () => request<GeneralOverview>("/api/overview/general");

export interface ModelsStatus {
  phase: "idle" | "downloading" | "ready" | "failed";
  current: string | null;
  error: string | null;
  missing: string[];
}

export const getModels = () => request<ModelsStatus>("/api/models");

export interface Autostart {
  supported: boolean;
  enabled: boolean;
}

export const getAutostart = () => request<Autostart>("/api/autostart");
export const setAutostart = (enabled: boolean) =>
  request<Autostart>("/api/autostart", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  });

export interface NetworkStatus {
  checked: boolean;
  ipv6_broken?: boolean;
  v6_s?: number | null;
  v4_s?: number | null;
  ip_version: "auto" | "ipv4";
  forcing_ipv4: boolean;
}
export const getNetwork = () => request<NetworkStatus>("/api/network");
export const recheckNetwork = () => request<NetworkStatus>("/api/network/check", { method: "POST" });

export interface SpotifyStatus {
  connected: boolean;
  client_id: string;
  store: "file" | "keyring";
  stores: string[];
  redirect_uri: string;
}
export interface SpotifyRun {
  reply: string;
  calls: { tool: string; args: Record<string, unknown>; result: string; error: boolean }[];
}

export const getSpotify = () => request<SpotifyStatus>("/api/spotify");
export const setSpotifyConfig = (cfg: { client_id?: string; store?: string }) =>
  request<SpotifyStatus>("/api/spotify/config", { method: "PUT", headers: JSON_HEADERS, body: JSON.stringify(cfg) });
export const connectSpotify = () => request<{ url: string }>("/api/spotify/connect", { method: "POST" });
export const disconnectSpotify = () => request<void>("/api/spotify", { method: "DELETE" });
export const spotifyPrompt = (prompt: string) =>
  request<SpotifyRun>("/api/spotify/prompt", { method: "POST", headers: JSON_HEADERS, body: JSON.stringify({ prompt }) });

// The daily briefing (backend/schemas/settings.py BriefingSettings; scripts/daily_briefing.py).
export type BriefingSectionId = "system" | "news" | "stocks";
export type BriefingMetric = "cpu" | "ram" | "disk" | "battery" | "gpu" | "network";

export interface BriefingSettings {
  mode: "plain" | "llm";
  narration_length: "short" | "regular" | "long";
  legacy_window: boolean;
  reasons_use_search: boolean;
  briefing_system_prompt: string;
  speak_watchlist_followup: string;
  deliver: "both" | "sandbox" | "voice";
  sections: { id: BriefingSectionId; enabled: boolean }[];
  system_metrics: BriefingMetric[];
  cpu_high_percent: number;
  ram_high_percent: number;
  disk_free_low_percent: number;
  battery_low_percent: number;
  news_topics: string[];
  news_window_hours: number;
  max_news_items: number;
  audible_news_count: number;
  chat_news_items: number;
  news_timeout_s: number;
  open_tabs: boolean;
  tab_news_count: number;
  extra_tabs: string[];
  tickers: string[];
  ticker_names: Record<string, string>;
  stock_headlines: number;
  stock_timeout_s: number;
  llm_provider: Provider | null;
  llm_timeout_s: number;
  news_prompt: string;
  stocks_prompt: string;
  speak_system_ok: string;
  speak_system_alert: string;
  speak_handoff: string;
  speak_news_single: string;
  speak_news_intro: string;
  speak_stocks_single: string;
  speak_stocks_intro: string;
  speak_joiner: string;
}

export interface BriefingUsage {
  calls: number;
  input: number;
  output: number;
  approx: boolean; // true when the provider reported nothing and this is a chars/4 estimate
  models: string[];
}

export interface BriefingPreview {
  mode: "plain" | "llm";
  seconds: number;
  usage: BriefingUsage | null;
  sections: { id: BriefingSectionId; kind: string; title: string; payload: Record<string, unknown>; spoken: string | null }[];
}

export interface TickerMatch { symbol: string; name: string; exchange: string; type: string }
export const searchTickers = (q: string) => request<TickerMatch[]>(`/api/briefing/tickers?q=${encodeURIComponent(q)}`);

// Runs the briefing now with the saved settings (no speech, tabs or system health).
export const previewBriefing = (mode?: "plain" | "llm") =>
  request<BriefingPreview>("/api/briefing/preview", {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify({ mode: mode ?? null }),
  });
