import { describe, expect, it } from "vitest";
import type { SessionActivity } from "../lib/store";
import { activityLabel } from "./ActivityBadge";

const act = (o: Partial<SessionActivity>): SessionActivity => ({
  state: "idle", running: false, tool: null, tool_running_for_s: null, background_tasks: 0, pending_approvals: 0, ...o });

describe("activityLabel", () => {
  it("names each state", () => {
    expect(activityLabel(act({ state: "working", running: true }), "running")).toBe("Working");
    expect(activityLabel(act({ state: "waiting_on_background", background_tasks: 1 }), "idle")).toBe("Waiting on background job");
    expect(activityLabel(act({ state: "waiting_on_background", background_tasks: 3 }), "idle")).toBe("Waiting on 3 background jobs");
    expect(activityLabel(act({ state: "waiting_for_user", running: true }), "running")).toBe("Waiting for you");
    expect(activityLabel(act({}), "idle")).toBe("Idle");
  });
  it("shows how long a tool call has been running (since it started)", () => {
    expect(activityLabel(act({ state: "working", running: true, tool: "Monitor", tool_running_for_s: 725 }), "running")).toBe("Working · Monitor running for 12 min");
    expect(activityLabel(act({ state: "working", running: true, tool: "Bash", tool_running_for_s: 20 }), "running")).toBe("Working");
  });
  it("lets an open approval card win, and a stale working flag not outlive the session", () => {
    expect(activityLabel(act({ state: "working", running: true }), "running", 1)).toBe("Waiting for you");
    expect(activityLabel(act({ state: "working", running: true }), "idle")).toBe("Idle");
    expect(activityLabel(undefined, "idle")).toBeNull();
  });
});
