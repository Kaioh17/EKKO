import { useEffect, useState } from "react";
import { getNetwork, recheckNetwork, type NetworkStatus } from "../../api/client";
import type { Section } from "../Sidebar";

/** Home banner: shown only while the last check found IPv6 dead (backend/netcheck.py). */
export default function NetworkTip({ onNavigate }: { onNavigate: (s: Section) => void }) {
  const [n, setN] = useState<NetworkStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [hidden, setHidden] = useState(false);

  useEffect(() => {
    getNetwork().then(setN).catch(() => undefined);
  }, []);

  if (!n?.ipv6_broken || hidden) return null;
  const recheck = async () => {
    setBusy(true);
    try { setN(await recheckNetwork()); } catch { /* keep the banner */ } finally { setBusy(false); }
  };

  return (
    <div className="tip" role="note">
      <b>IPv6 isn’t working on this network</b>
      <span>
        {n.forcing_ipv4
          ? "ekko is using IPv4 for its own connections, so Spotify and AI replies stay quick. Other apps on this computer may still stall; your router or provider is advertising IPv6 that doesn’t connect."
          : "Spotify and AI replies can take 15 to 20 seconds longer. Switch ekko to IPv4 only in Audio settings, or turn IPv6 off on your router."}
      </span>
      <span className="tip__actions">
        <button type="button" className="panel__button" disabled={busy} onClick={() => void recheck()}>{busy ? "Checking…" : "Check again"}</button>
        <button type="button" className="panel__button" onClick={() => onNavigate("Audio")}>Network setting</button>
        <button type="button" className="panel__link" onClick={() => setHidden(true)}>Hide</button>
      </span>
    </div>
  );
}
