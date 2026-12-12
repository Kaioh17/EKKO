import "./Avatar.css"; // shared keyframes and the transparent-window rule
import "./Sandbox.css";
import { useEffect, useLayoutEffect, useRef, useState, type MouseEvent } from "react";
import { getCurrentWindow, LogicalSize, PhysicalPosition, primaryMonitor } from "@tauri-apps/api/window";
import { openUrl } from "@tauri-apps/plugin-opener";
import { answerApproval } from "../api/client";
import { subscribe } from "../api/socket";
import { safeUrl } from "../api/safeUrl";
import { useCountdown } from "./useCountdown";
import { useAppTheme } from "./useAppTheme";
import { AVATAR_W, MARGIN, TASKBAR } from "./Avatar";

// Where every on-screen report lands (system checks, battery, daily briefing).
// Replaces the old terminal windows: the report scripts push their data to
// the backend, which relays it here on /ws/status as type "report".

interface Block {
  kind: string;
  title: string;
  payload: Record<string, any>;
}
interface Approval {
  id: string;
  title: string;
  lines: string[];
}
interface Session {
  key: string;
  title: string;
  blocks: Block[];
}

const CLOSE_AFTER_S = 60; // idle time before the sandbox closes itself
const DEFAULT_READ = 2; // news stories shown before "Show more"
const CHROME = 30; // .sb-frame padding (28) + .sb border (2)
const MIN_H = 120;
const MAX_H = 640; // past this the popup scrolls

// Height the card wants: every part at full size, the scrolling body counted by its content.
const naturalHeight = (card: HTMLElement) =>
  [...card.children].reduce((h, c) => h + ((c.classList.contains("sb__body") ? c.firstElementChild : c) as HTMLElement).offsetHeight, CHROME);
const strip = (s: string) => s.replace(/\[\/?[a-z ]+\]/g, "");

function Health({ payload }: { payload: Block["payload"] }) {
  const metrics: { name: string; detail: string; flagged?: boolean }[] = payload.metrics ?? [];
  return (
    <>
      {metrics.map((m, i) => (
        <div className={`sb__row${m.flagged ? " sb__row--flag" : ""}`} key={i}>
          <b>{m.name}</b>
          <span>{m.detail}</span>
        </div>
      ))}
      {payload.summary && <div className="sb__note">{payload.summary}</div>}
    </>
  );
}

function News({ payload }: { payload: Block["payload"] }) {
  const [all, setAll] = useState(false);
  const items: { title: string; points: number; url: string }[] = payload.items ?? [];
  const read: number = payload.read ?? DEFAULT_READ;
  if (!items.length) return <div className="sb__empty">No news fetched.</div>;
  return (
    <>
      {(all ? items : items.slice(0, read)).map((it, i) => (
        <div className="sb__news" key={i}>
          <small>{it.points} points{i < read ? " · ekko is reading" : ""}</small>
          {safeUrl(it.url) ? (
            <a href={it.url} onClick={(e) => { e.preventDefault(); void openUrl(safeUrl(it.url)!); }}>{it.title}</a>
          ) : (
            <span>{it.title}</span>
          )}
        </div>
      ))}
      {items.length > read && (
        <button type="button" className="sb__more" onClick={() => setAll(!all)}>
          {all ? "Show less" : `Show more (${items.length - read})`}
        </button>
      )}
    </>
  );
}

function Stocks({ payload }: { payload: Block["payload"] }) {
  const items: { label: string; price: number | null; change_pct: number | null; error: string | null; take: string }[] = payload.items ?? [];
  if (!items.length) return <div className="sb__empty">No tickers configured.</div>;
  return (
    <>
      {items.map((s, i) => (
        <div className="sb__stock" key={i}>
          <b>{strip(s.label)}</b>
          <span>{s.price == null ? "unavailable" : `$${s.price.toFixed(2)}`}</span>
          <span className={s.change_pct == null ? "" : s.change_pct >= 0 ? "is-up" : "is-down"}>{s.change_pct == null ? "" : `${s.change_pct >= 0 ? "▲" : "▼"} ${Math.abs(s.change_pct).toFixed(1)}%`}</span>
          {(s.take || s.error) && <small>{s.take || s.error}</small>}
        </div>
      ))}
    </>
  );
}

// The closing card of a briefing: plain, or the tokens the AI narration used.
function Run({ payload }: { payload: Block["payload"] }) {
  return <div className="sb__note">{payload.note}</div>;
}

const LABEL: Record<string, string> = { metrics: "Computer health", news: "Tech news", stocks: "Watchlist", run: "Narration" };
const BODY: Record<string, (p: { payload: Block["payload"] }) => React.ReactElement> = { metrics: Health, news: News, stocks: Stocks, run: Run };

export default function Sandbox() {
  useAppTheme();
  const [session, setSession] = useState<Session | null>(null);
  const [wide, setWide] = useState(false);
  const [approval, setApproval] = useState<Approval | null>(null);
  const nextId = useRef(0);

  useEffect(() => {
    document.documentElement.classList.add("avatar-win");
    return subscribe((data) => {
      const m = data as { type?: string; kind?: string; title?: string; payload?: Block["payload"]; id?: string; lines?: string[] };
      // A permission request from ekko (backend/routers/approvals.py).
      if (m.type === "approval" && m.id) console.info("[sandbox] approval received", m.id, m.title);
      if (m.type === "approval" && m.id) return setApproval({ id: m.id, title: m.title ?? "ekko needs your approval", lines: m.lines ?? [] });
      if (m.type === "approval_done") return setApproval((cur) => (cur?.id === m.id ? null : cur));
      if (m.type !== "report" || !m.kind) return;
      const block: Block = { kind: m.kind, title: m.title ?? "", payload: m.payload ?? {} };
      const briefing = block.title.includes("Daily Briefing");
      const key = briefing ? "briefing" : String(nextId.current++);
      setSession((cur) => {
        if (briefing && cur?.key === "briefing") {
          // Cards arrive as they finish, and again when the reasons land: each keeps its place.
          const blocks = [...cur.blocks.filter((b) => b.kind !== block.kind), block];
          return { ...cur, blocks: blocks.sort((a, b) => (a.payload.order ?? 0) - (b.payload.order ?? 0)) };
        }
        return { key, title: briefing ? "Daily briefing" : block.title.replace(/^EKKO\s*—\s*/, ""), blocks: [block] };
      });
    });
  }, []);

  const open = session !== null || approval !== null;
  const shown = useRef(false);
  const [until, setUntil] = useState<number | null>(null);
  const [hover, setHover] = useState(false);

  // Close by itself a while after the last report/interaction; paused while the
  // pointer is over it, and not started while a briefing is still writing.
  // Every briefing card carries the run's card count (enabled sections + the closing "run" card).
  const expected: number = [...(session?.blocks ?? [])].reverse().find((b) => typeof b.payload.total === "number")?.payload.total ?? 3;
  const writing = session !== null && session.key === "briefing" && session.blocks.length < expected;
  useEffect(() => {
    if (!open || writing || hover || approval) return void setUntil(null);
    const deadline = Date.now() + CLOSE_AFTER_S * 1000;
    setUntil(deadline);
    const id = window.setTimeout(() => setSession(null), CLOSE_AFTER_S * 1000);
    return () => window.clearTimeout(id);
  }, [open, writing, hover, session, approval]);
  const left = useCountdown(until);

  // The window is as tall as its content, up to MAX_H or the screen; past that the body scrolls.
  const card = useRef<HTMLDivElement>(null);
  const [height, setHeight] = useState(0);
  useLayoutEffect(() => {
    const el = card.current;
    if (!el) return;
    const measure = () => setHeight(naturalHeight(el));
    measure();
    const watch = new ResizeObserver(measure); // "Show more", wide/narrow reflow
    const content = el.querySelector(".sb__content");
    if (content) watch.observe(content);
    return () => watch.disconnect();
  });

  // One window change at a time: briefing cards arrive faster than the calls finish.
  const queue = useRef(Promise.resolve());
  useEffect(() => {
    const win = getCurrentWindow();
    queue.current = queue.current.then(async () => {
      if (!open) {
        shown.current = false;
        return win.hide();
      }
      if (!height) return;
      const mon = await primaryMonitor();
      const f = mon?.scaleFactor ?? (await win.scaleFactor());
      // Beside the voice box, never above it, so it can't be covered however tall either gets.
      const reserved = AVATAR_W + MARGIN;
      const w = Math.min(wide ? 740 : 460, mon ? mon.size.width / f - reserved - MARGIN : Infinity);
      const h = Math.max(MIN_H, Math.min(height, MAX_H, mon ? mon.size.height / f - TASKBAR - 2 * MARGIN : height));
      // Resizing keeps the bottom-right corner put (it may have been dragged); first show parks it.
      let corner: { x: number; y: number } | null = null;
      if (shown.current) {
        const [pos, size] = await Promise.all([win.outerPosition(), win.outerSize()]);
        corner = { x: pos.x + size.width, y: pos.y + size.height };
      } else if (mon) {
        corner = {
          x: mon.position.x + mon.size.width - Math.round(reserved * f),
          y: mon.position.y + mon.size.height - Math.round((MARGIN + TASKBAR) * f),
        };
      }
      await win.setSize(new LogicalSize(w, h));
      if (corner) {
        const top = mon?.position.y ?? -Infinity;
        await win.setPosition(new PhysicalPosition(corner.x - Math.round(w * f), Math.max(top, corner.y - Math.round(h * f))));
      }
      if (shown.current) return;
      await win.show();
      await win.setAlwaysOnTop(true);
      shown.current = true;
    }).catch((e) => console.error("[sandbox] window update failed", e));
  }, [open, wide, height]);

  function drag(e: MouseEvent) {
    if ((e.target as HTMLElement).closest("button")) return;
    void getCurrentWindow().startDragging();
  }

  function answer(approved: boolean) {
    if (!approval) return;
    const { id } = approval;
    setApproval(null);
    void answerApproval(id, approved).catch(() => {}); // already timed out: the popup is gone either way
  }

  if (approval) {
    return (
      <div className="sb-frame">
        <div className="sb sb--ask" ref={card}>
          <div className="sb__head" onMouseDown={drag}>
            <div className="sb__titles"><span className="sb__title">{approval.title}</span></div>
          </div>
          <div className="sb__body">
            <div>{approval.lines.map((l, i) => <div className="sb__note sb__mono" key={i}>{l}</div>)}</div>
          </div>
          <div className="sb__actions">
            <button type="button" className="sb__more" onClick={() => answer(true)}>Approve</button>
            <button type="button" className="sb__deny" onClick={() => answer(false)}>Deny</button>
          </div>
        </div>
      </div>
    );
  }

  if (!session) return null;
  const status = writing ? `Writing ${session.blocks.length} of ${expected}…` : hover ? "Paused while hovering" : left === null ? "Up to date" : `Closes in ${left}s`;
  const blocks = session.blocks;

  return (
    <div className={`sb-frame`}>
      <div ref={card} className={`sb${wide ? " sb--wide" : ""}`} onMouseEnter={() => setHover(true)} onMouseLeave={() => setHover(false)}>
        <div className="sb__head" onMouseDown={drag}>
          <div className="sb__titles">
            <span className="sb__title">{session.title}</span>
            <span className={`sb__status${writing ? " is-writing" : ""}`}><i />{status}</span>
          </div>
          <button type="button" className="sb__icon" title={wide ? "Make narrow" : "Make wide"} onClick={() => setWide(!wide)}>{wide ? "⇲" : "⤢"}</button>
          <button type="button" className="sb__icon" title="Close" onClick={() => setSession(null)}>✕</button>
        </div>
        {writing && <div className="sb__progress" style={{ width: `${(blocks.length / expected) * 100}%` }} />}
        <div className="sb__body">
          <div className="sb__content">
          {blocks.map((b) => {
            const Body = BODY[b.kind];
            return (
              <div className={`sb__block${b.kind === "news" ? " sb__block--span" : ""}`} key={b.kind + session.key}>
                <div className="sb__label">{LABEL[b.kind] ?? b.kind}</div>
                {Body ? <Body payload={b.payload} /> : <div className="sb__empty">Nothing to show.</div>}
              </div>
            );
          })}
          </div>
        </div>
        {/* grayed out: follow-up questions about a report have no backend yet */}
        <div className="sb__foot"><input disabled placeholder="Ask about this…" /></div>
      </div>
    </div>
  );
}
