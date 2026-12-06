import { useState } from "react";
import { post } from "../lib/api";
import { actions } from "../lib/store";

export type PinReviewItem = {
  tool: string; status: "new" | "changed" | "flagged"; hash: string; findings: string[];
  description: string; old_description?: string | null; schema_changed?: boolean;
};

const LABEL = { new: "new — review", changed: "changed — review", flagged: "suspicious — review" } as const;

/** Lines of `next` marked + when `prev` doesn't have them; lines only in `prev` marked -. Whole text, nothing hidden. */
export function lineDiff(prev: string, next: string): { mark: "+" | "-" | " "; text: string }[] {
  const a = prev.split("\n"), b = next.split("\n");
  const sa = new Set(a), sb = new Set(b);
  return [...a.filter((l) => !sb.has(l)).map((text) => ({ mark: "-" as const, text })),
    ...b.map((text) => ({ mark: sa.has(text) ? (" " as const) : ("+" as const), text }))];
}

/** MCP tools held back because they are new, changed since approval, or have a suspicious description. */
export function McpPinReview({ server, items, onDone }: { server: string; items: PinReviewItem[]; onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  if (!items.length) return null;
  const approve = async (list: PinReviewItem[]) => {
    setBusy(true);
    try {
      const r = await post(`/mcp/servers/${server}/pins/approve`, { tools: list.map((i) => i.tool), hashes: Object.fromEntries(list.map((i) => [i.tool, i.hash])) });
      const left = (r.tool_review ?? []).length;
      actions.toast(left ? `Approved ${r.approved.length}; ${left} changed again and need another look` : `Approved ${r.approved.length} tool(s)`);
    } catch (e: any) {
      actions.toast(e.message, "error");
    } finally {
      setBusy(false);
      onDone();
    }
  };
  return (
    <div className="mt-2 rounded-md border border-warn px-3 py-2 text-[13px]" role="region" aria-label={`Tools to review in ${server}`}>
      <div className="flex items-center gap-2">
        <span className="font-medium text-warn">{items.length} tool{items.length > 1 ? "s" : ""} disabled until you review {items.length > 1 ? "them" : "it"}</span>
        {items.length > 1 && <button className="btn ml-auto" disabled={busy} onClick={() => approve(items)}>Approve all</button>}
      </div>
      {items.map((i) => (
        <div key={i.tool} className="mt-2 border-t border-line pt-2">
          <div className="flex items-center gap-2">
            <span className="font-mono">{i.tool}</span>
            <span className="chip" style={{ color: "var(--warn)" }}>{LABEL[i.status]}</span>
            <button className="btn ml-auto" disabled={busy} onClick={() => approve([i])} aria-label={`Approve ${i.tool}`}>Re-approve</button>
          </div>
          {i.findings.length > 0 && <ul className="mt-1 list-disc pl-5 text-bad">{i.findings.map((f) => <li key={f}>{f}</li>)}</ul>}
          {i.schema_changed && <div className="mt-1 text-[12px] text-muted">Its input schema changed too.</div>}
          <div className="mt-1 text-[12px] text-muted">{i.old_description != null ? "Description (full text; − was approved, + is new):" : "Description (full text):"}</div>
          <pre className="mt-1 max-h-72 overflow-auto whitespace-pre-wrap break-words rounded border border-line p-2 text-[12px] font-mono">
            {i.old_description != null
              ? lineDiff(i.old_description, i.description).map((l, n) => (
                <div key={n} data-mark={l.mark} style={{ color: l.mark === "+" ? "var(--bad)" : l.mark === "-" ? "var(--muted)" : undefined, textDecoration: l.mark === "-" ? "line-through" : undefined }}>{l.mark} {l.text}</div>))
              : i.description || "(empty)"}
          </pre>
        </div>
      ))}
    </div>
  );
}
