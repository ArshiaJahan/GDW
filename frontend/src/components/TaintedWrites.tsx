import { TriangleAlert } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { get, post } from "../lib/api";
import { useStore } from "../lib/store";

/** Files the agent wrote while it had read untrusted content (backend features/taint.py). They stay on this
 *  list across turns, and running code asks, until you look at them and mark them reviewed. */
export function TaintedWrites({ sessionId, refreshKey }: { sessionId: string; refreshKey?: string }) {
  const base = `/sessions/${sessionId}/tainted-writes`;
  const [paths, setPaths] = useState<string[]>([]);
  const [err, setErr] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setPaths((await get<{ paths: string[] }>(base)).paths ?? []);
    } catch {
      setPaths([]);
    }
  }, [base]);
  useEffect(() => { void load(); }, [load, refreshKey]);

  if (paths.length === 0 && !err) return null;
  const review = async () => {
    setErr(null);
    try {
      const r = await post<{ paths?: string[] }>(`${base}/review`, {});
      setPaths(r.paths ?? []);
    } catch (e) {
      setErr(String((e as Error).message ?? e));
    }
  };
  const openDiff = () => { localStorage.setItem("card:rewind", "1"); useStore.setState({ sidePanelOpen: true }); };
  return (
    <section role="group" aria-label="Unreviewed files" data-testid="tainted-writes"
      className="mx-3 my-2 rounded-md border border-warn/60 bg-warn/10 px-3 py-2 text-[13px] space-y-1.5">
      <div className="flex items-center gap-1.5 font-medium text-warn">
        <TriangleAlert size={14} aria-hidden /> Files written after untrusted content
      </div>
      <div className="text-muted">The agent wrote these while it had read outside content. Running code asks first until you have looked at them.</div>
      {err && <div role="alert" className="text-danger">{err}</div>}
      <ul className="max-h-32 overflow-auto font-mono text-[12px]">{paths.map((p) => <li key={p}>{p}</li>)}</ul>
      <div className="flex gap-2">
        <button className="btn py-0.5" onClick={openDiff}>Open diff</button>
        <button className="btn btn-primary py-0.5" onClick={() => void review()}>Mark reviewed</button>
      </div>
    </section>
  );
}
