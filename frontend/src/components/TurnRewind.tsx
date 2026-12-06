import { History, RotateCcw } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { get, post } from "../lib/api";

export type TurnSnapshot = { id: string; ts: number; reason?: string | null; turn_id?: string | null; files: number; skipped?: number; large_not_restorable?: number };
type Change = { path: string; change: "added" | "modified" | "deleted"; restorable?: boolean; note?: string };
type Row = { key: string; label: string; ts: number; snap: TurnSnapshot; note?: string };

/** One entry per snapshot, but a turn's "turn start" and "turn end" snapshots (same turn_id) become
 *  "Before turn N" / "After turn N" with N counted oldest first. Other snapshots (rewinds, etc.) stay single. */
export function rowsFor(snaps: TurnSnapshot[]): Row[] {
  const asc = [...snaps].sort((a, b) => a.ts - b.ts);
  const num = new Map<string, number>();
  let n = 0;
  const rows: Row[] = asc.map((s) => {
    const isStart = s.reason === "turn start", isEnd = s.reason === "turn end";
    if ((isStart || isEnd) && s.turn_id) {
      if (!num.has(s.turn_id)) num.set(s.turn_id, ++n);
      return { key: s.id, snap: s, ts: s.ts, label: `${isEnd ? "After" : "Before"} turn ${num.get(s.turn_id)}` };
    }
    if (isStart || isEnd) return { key: s.id, snap: s, ts: s.ts, label: isEnd ? "After turn" : "Before turn" };
    return { key: s.id, snap: s, ts: s.ts, label: s.reason ? s.reason[0].toUpperCase() + s.reason.slice(1) : "Snapshot" };
  });
  return rows.reverse();
}

const WORD: Record<Change["change"], string> = { added: "created since", modified: "changed since", deleted: "deleted since" };
const fmtTime = (ts: number) => new Date(ts * 1000).toLocaleString();

/** Whole-project snapshots taken before each agent turn (backend features/turn_snapshots.py).
 *  Pick one, read what changed since (diff first), confirm, rewind. The current state is saved
 *  first, so the rewind itself shows up in the list and can be rewound. */
export function TurnRewind({ sessionId, running = false }: { sessionId: string; running?: boolean }) {
  const base = `/sessions/${sessionId}/turn-snapshots`;
  const [snaps, setSnaps] = useState<TurnSnapshot[] | null>(null);
  const [picked, setPicked] = useState<string | null>(null);
  const [changes, setChanges] = useState<Change[] | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [warn, setWarn] = useState<string | null>(null);
  const [skipped, setSkipped] = useState<string[]>([]);
  const [withGit, setWithGit] = useState(false);

  const load = useCallback(async () => {
    try {
      setSnaps((await get<{ snapshots: TurnSnapshot[] }>(base)).snapshots);
    } catch (e) {
      setErr(String((e as Error).message ?? e));
    }
  }, [base]);
  useEffect(() => { void load(); }, [load]);

  const pick = async (id: string) => {
    setPicked(id); setChanges(null); setConfirming(false); setMsg(null); setErr(null); setWarn(null); setSkipped([]);
    try {
      setChanges((await get<{ changes: Change[] }>(`${base}/${id}/diff`)).changes);
    } catch (e) {
      setErr(String((e as Error).message ?? e));
    }
  };

  const rewind = async () => {
    if (!picked) return;
    setBusy(true); setErr(null);
    try {
      const r = await post<{ restored: number; deleted: number; not_restorable?: string[]; note?: string; git?: { note?: string } }>(
        `${base}/${picked}/restore`, withGit ? { git: true } : {});
      setMsg(`Rewound: ${r.restored} restored, ${r.deleted} removed. The state before the rewind was saved as the newest snapshot.`);
      setWarn(r.not_restorable?.length ? (r.note ?? `${r.not_restorable.length} large file(s) could not be restored: ${r.not_restorable.join(", ")}`) : r.note ?? r.git?.note ?? null);
      setSkipped(r.not_restorable ?? []);
      setPicked(null); setChanges(null); setConfirming(false);
      await load();
    } catch (e) {
      setErr(String((e as Error).message ?? e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="my-3 rounded-md border border-line surface-raised" role="group" aria-label="Rewind project">
      <div className="flex items-center gap-2 px-3 py-2 border-b border-line">
        <History size={15} aria-hidden />
        <span className="font-medium">Rewind project</span>
      </div>
      <div className="px-3 py-2 text-[13px] space-y-2">
        {err && <div role="alert" className="text-danger">{err}</div>}
        {msg && <div role="status">{msg}</div>}
        {warn && (
          <div role="alert" data-testid="not-restorable" className="text-warn">
            {warn}
            {skipped.length > 0 && <ul className="font-mono text-[12px]">{skipped.map((p) => <li key={p}>{p}</li>)}</ul>}
          </div>
        )}
        {snaps && snaps.length === 0 && <div className="text-muted">No snapshots yet. One is taken before each turn.</div>}
        <ul className="space-y-1">
          {rowsFor(snaps ?? []).map((r) => (
            <li key={r.key} className="flex items-center gap-2">
              <button className={`btn py-0.5 ${picked === r.key ? "btn-primary" : ""}`} onClick={() => void pick(r.key)} aria-pressed={picked === r.key}>
                {r.label} · {fmtTime(r.ts)}
              </button>
              <span className="text-muted">{r.snap.files} files{r.snap.large_not_restorable ? ` · ${r.snap.large_not_restorable} large not restorable` : ""}</span>
            </li>
          ))}
        </ul>
        {picked && changes && (
          <div className="space-y-1.5">
            {changes.length === 0 ? <div className="text-muted">Nothing has changed since this snapshot.</div> : (
              <>
                <div className="text-muted">{changes.length} file{changes.length === 1 ? "" : "s"} differ from this snapshot:</div>
                <ul className="max-h-48 overflow-auto font-mono text-[12px]">
                  {changes.map((c) => c.restorable === false ? (
                    <li key={c.path} data-restorable="false" className="text-warn">
                      <span>{c.note ?? `large file ${c.change} (not restorable)`}</span> {c.path}
                    </li>
                  ) : <li key={c.path}><span className="text-muted">{WORD[c.change]}</span> {c.path}</li>)}
                </ul>
              </>
            )}
            {!confirming ? (
              <button className="btn" disabled={running || changes.length === 0} onClick={() => setConfirming(true)}
                title={running ? "Stop the session first" : undefined}>
                <RotateCcw size={14} /> Rewind to before this turn
              </button>
            ) : (
              <div className="space-y-1.5" role="alertdialog" aria-label="Confirm rewind">
                <div>Files created since will be deleted and the rest put back. Your current state is saved first, so you can undo this.</div>
                <label className="flex items-start gap-1.5">
                  <input type="checkbox" checked={withGit} onChange={(e) => setWithGit(e.target.checked)} disabled={busy} />
                  <span>Also restore git branches and refs
                    <span className="block text-muted">Puts back HEAD, branches, tags and config, never the commits themselves. If the git objects are gone, run git fetch afterwards.</span>
                  </span>
                </label>
                <div className="flex gap-2">
                  <button className="btn btn-primary" onClick={() => void rewind()} disabled={busy}>{busy ? "Rewinding…" : "Confirm rewind"}</button>
                  <button className="btn" onClick={() => setConfirming(false)} disabled={busy}>Cancel</button>
                </div>
              </div>
            )}
            {running && <div className="text-muted">The session is running. Stop it before rewinding.</div>}
          </div>
        )}
      </div>
    </div>
  );
}
