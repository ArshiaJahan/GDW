import { useState } from "react";
import { post } from "../lib/api";
import type { Approval } from "../lib/store";
import { ApprovalCard, tierOf, useDwell } from "./ApprovalCard";

/** The ids "Approve all" may cover: pending, low-risk (tier computed by the server), one session.
 *  Irreversible and high-risk cards are never in the list, whatever else their payload says. */
export const batchableIds = (cards: Approval[]): string[] =>
  cards.filter((c) => c.status === "pending" && tierOf(c) === "low").map((c) => c.id);

/** What to show for one session's open cards: an irreversible card is shown alone (the first one;
 *  the rest wait), otherwise everything in order with a batch bar over the low-risk ones. */
export function planSession(cards: Approval[]): { shown: Approval[]; waiting: number; batch: string[] } {
  const open = cards.filter((c) => c.status === "pending");
  const irr = open.find((c) => tierOf(c) === "irreversible");
  if (irr) return { shown: [irr], waiting: open.length - 1, batch: [] };
  const batch = batchableIds(open);
  return { shown: open, waiting: 0, batch: batch.length >= 2 ? batch : [] };
}

function BatchBar({ sessionId, ids }: { sessionId: string | null; ids: string[] }) {
  const [busy, setBusy] = useState(false);
  const { ref, dwell } = useDwell();
  return (
    <div ref={ref} className="my-2 flex items-center gap-2 rounded-md border border-line px-3 py-2 text-[13px]">
      <span className="text-muted flex-1">{ids.length} low-risk requests are waiting (reads and edits inside this project).</span>
      <button className="btn" disabled={busy}
        onClick={async () => {
          setBusy(true);
          try { await post("/approvals/batch", { session_id: sessionId, ids, dwell_ms: dwell() }); } finally { setBusy(false); }
        }}>Approve all {ids.length} low-risk</button>
    </div>
  );
}

export function ApprovalBatch({ approvals }: { approvals: Approval[] }) {
  const bySession = new Map<string, Approval[]>();
  for (const a of approvals) bySession.set(a.session_id ?? "", [...(bySession.get(a.session_id ?? "") ?? []), a]);
  return (
    <>
      {[...bySession.entries()].map(([sid, cards]) => {
        const plan = planSession(cards);
        return (
          <div key={sid}>
            {plan.batch.length > 0 && <BatchBar sessionId={sid || null} ids={plan.batch} />}
            {plan.shown.map((a) => <ApprovalCard key={a.id} a={a} />)}
            {plan.waiting > 0 && <div className="text-[12px] text-faint px-1">{plan.waiting} more waiting until you decide this one.</div>}
          </div>
        );
      })}
    </>
  );
}
