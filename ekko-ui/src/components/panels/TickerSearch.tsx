import { useEffect, useId, useState, type KeyboardEvent } from "react";
import { X } from "lucide-react";
import { searchTickers, type TickerMatch } from "../../api/client";

const DEBOUNCE_MS = 250;

/** The watchlist: picked tickers as tags, and a search box whose dropdown adds more. */
export function TickerSearch({ tickers, onChange }: { tickers: string[]; onChange: (t: string[]) => void }) {
  const [query, setQuery] = useState("");
  const [matches, setMatches] = useState<TickerMatch[] | null>(null); // null = nothing to show yet
  const [error, setError] = useState("");
  const [active, setActive] = useState(0);
  const listId = useId();

  useEffect(() => {
    setMatches(null);
    setError("");
    setActive(0);
    const q = query.trim();
    if (!q) return;
    let stale = false; // a newer keystroke wins over a slower earlier answer
    const t = setTimeout(() => {
      searchTickers(q)
        .then((m) => !stale && setMatches(m))
        .catch(() => !stale && setError("Search is unavailable. Check your connection."));
    }, DEBOUNCE_MS);
    return () => {
      stale = true;
      clearTimeout(t);
    };
  }, [query]);

  const pick = (m: TickerMatch) => {
    const symbol = m.symbol.toUpperCase();
    if (!tickers.includes(symbol)) onChange([...tickers, symbol]);
    setQuery("");
  };

  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key === "Escape") return setQuery("");
    if (!matches?.length) return;
    if (e.key === "Enter") return pick(matches[active]);
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      setActive((active + (e.key === "ArrowDown" ? 1 : matches.length - 1)) % matches.length);
    }
  };

  const open = query.trim() !== "" && (matches !== null || error !== "");

  return (
    <div className="bf-tags">
      {tickers.map((t) => (
        <span className="bf-tag" key={t}>
          {t}
          <button type="button" aria-label={`Remove ${t}`} onClick={() => onChange(tickers.filter((x) => x !== t))}>
            <X size={13} />
          </button>
        </span>
      ))}
      <div className="bf-search">
        <input
          className="bf-tags__input"
          role="combobox"
          aria-label="Search for a company or ticker"
          aria-expanded={open}
          aria-controls={listId}
          aria-activedescendant={matches?.length ? `${listId}-${active}` : undefined}
          placeholder="Search company or ticker"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={onKeyDown}
          onBlur={() => setQuery("")}
        />
        {open && (
          // preventDefault keeps focus in the box, so a click lands before blur closes the list.
          <ul className="bf-search__list" id={listId} role="listbox" onMouseDown={(e) => e.preventDefault()}>
            {matches?.map((m, i) => (
              <li key={m.symbol} id={`${listId}-${i}`} role="option" aria-selected={i === active} onMouseEnter={() => setActive(i)} onClick={() => pick(m)}>
                <b>{m.symbol}</b>
                <span>{m.name}</span>
                <small>{tickers.includes(m.symbol.toUpperCase()) ? "Added" : [m.type, m.exchange].filter(Boolean).join(" · ")}</small>
              </li>
            ))}
            {(error || matches?.length === 0) && <li className="bf-search__empty">{error || "No matches."}</li>}
          </ul>
        )}
      </div>
    </div>
  );
}
