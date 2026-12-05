import { useEffect } from "react";
import { get } from "../lib/api";
import { useStore, type SessionActivity } from "../lib/store";

/** The label for what a session is doing, or null when there is nothing to say. `status` is the session's
 *  running/idle flag: a stale "working" from the activity feed never outlives it. */
export function activityLabel(a: SessionActivity | undefined, status: string, pendingApprovals = 0): string | null {
  if (!a) return pendingApprovals ? "Waiting for you" : null;
  const running = status === "running";
  const state = (running && pendingApprovals) || (running && a.state === "waiting_for_user") ? "waiting_for_user" : running ? "working" : a.state === "waiting_on_background" ? a.state : "idle";
  if (state === "waiting_for_user") return "Waiting for you";
  if (state === "waiting_on_background") return a.background_tasks > 1 ? `Waiting on ${a.background_tasks} background jobs` : "Waiting on background job";
  if (state === "idle") return "Idle";
  // tool_running_for_s counts from the tool call's start (not the last event); a stalled one gets the backend's notice.
  const mins = Math.floor((a.tool_running_for_s ?? 0) / 60);
  return a.tool && mins >= 1 ? `Working · ${a.tool} running for ${mins} min` : "Working";
}

export function ActivityBadge({ sid, status, pendingApprovals }: { sid: string; status: string; pendingApprovals: number }) {
  const a = useStore((s) => s.activity[sid]);
  useEffect(() => {
    let live = true;
    get<{ activity?: SessionActivity }>(`/sessions/${sid}`).then((s) => {
      if (live && s?.activity) useStore.setState((x) => ({ activity: { ...x.activity, [sid]: x.activity[sid] ?? s.activity! } }));
    }).catch(() => {});
    return () => { live = false; };
  }, [sid]);
  const label = activityLabel(a, status, pendingApprovals);
  if (!label) return null;
  const tone = label === "Idle" ? "text-faint" : label === "Waiting for you" ? "text-action" : "text-muted";
  return <span className={`text-[12px] whitespace-nowrap shrink-0 ${tone}`} role="status" aria-label={`Session activity: ${label}`} title="What this session is doing right now">{label}</span>;
}
