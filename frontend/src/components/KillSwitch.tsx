import { useCallback, useEffect, useState } from "react";
import { get, post } from "../lib/api";

export type KillSwitchStatus = { halted: boolean; reason: string; at: number | null; running: number };

const POLL_MS = 5000;

/** "Stop everything" (with a confirm) and, while halted, a banner with Resume. The backend keeps the
 *  halted flag (POST /kill-switch {action: "halt" | "resume"}, GET /kill-switch), so the banner
 *  survives a reload and shows on every window. */
export function KillSwitch({ pollMs = POLL_MS, variant = "full" }: { pollMs?: number; variant?: "full" | "button" | "banner" }) {
  const [st, setSt] = useState<KillSwitchStatus | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try { setSt(await get<KillSwitchStatus>("/kill-switch")); } catch { /* backend restarting: keep what we know */ }
  }, []);

  useEffect(() => {
    refresh();
    if (!pollMs) return;
    const t = setInterval(refresh, pollMs);
    return () => clearInterval(t);
  }, [refresh, pollMs]);

  const act = async (action: "halt" | "resume") => {
    setBusy(true); setError(null);
    try {
      setSt(await post<KillSwitchStatus>("/kill-switch", { action }));
      setConfirming(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally { setBusy(false); }
  };

  // "banner": only the halted banner (app top); "button": only the button and its confirm (session header).
  if (variant === "banner" && !st?.halted) return null;
  if (variant === "button" && st?.halted) return null;

  if (st?.halted) {
    return (
      <div role="alert" className="flex items-center gap-3 px-3 py-2 text-[13px] rounded"
        style={{ border: "1px solid var(--bad)", background: "color-mix(in srgb, var(--bad) 10%, transparent)" }}>
        <strong className="text-bad">Everything is stopped.</strong>
        <span className="text-muted">{st.reason ? `${st.reason}. ` : ""}Every session, agent and background job was ended, and new turns are refused.</span>
        <button className="btn btn-primary ml-auto" disabled={busy} onClick={() => act("resume")}>Resume</button>
        {error && <span className="text-bad">{error}</span>}
      </div>
    );
  }

  if (confirming) {
    return (
      <div role="alertdialog" aria-label="Confirm stop everything" className="flex items-center gap-2 text-[13px]">
        <span className="text-muted">End every session, subagent, job and process now?</span>
        <button className="btn btn-danger" disabled={busy} onClick={() => act("halt")}>Yes, stop everything</button>
        <button className="btn btn-ghost" disabled={busy} onClick={() => setConfirming(false)}>Cancel</button>
        {error && <span className="text-bad">{error}</span>}
      </div>
    );
  }

  return (
    <button className="btn btn-danger whitespace-nowrap" title="Kill every running session, subagent, job and their processes, and refuse new turns until you resume"
      onClick={() => setConfirming(true)}>Stop everything</button>
  );
}
