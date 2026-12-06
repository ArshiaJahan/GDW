import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const post = vi.hoisted(() => vi.fn(async () => ({})));
vi.mock("../lib/api", () => ({ post }));

import { ApprovalBatch, batchableIds, planSession } from "./ApprovalBatch";
import type { Approval } from "../lib/store";

const card = (id: string, kind: string, risk_tier: string | undefined, session = "s", extra: object = {}): Approval =>
  ({ id, kind, status: "pending", session_id: session, payload: { subject: `subj-${id}`, command: `cmd-${id}`, ...(risk_tier ? { risk_tier } : {}), ...extra } });

beforeEach(() => vi.useFakeTimers());
afterEach(() => { cleanup(); post.mockClear(); vi.useRealTimers(); });

describe("batching", () => {
  it("only ever includes low-risk pending cards, never irreversible, high or tier-less ones", () => {
    const cards = [card("a", "command", "low"), card("b", "edit", "low"), card("c", "delete", "irreversible"),
      card("d", "harness_edit", "high"), card("e", "command", undefined), card("f", "command", "LOW"),
      { ...card("g", "command", "low"), status: "approved" }];
    expect(batchableIds(cards)).toEqual(["a", "b"]);
  });

  it("an agent-supplied tier in an unrelated field does not make a card batchable", () => {
    const forged = card("x", "delete", undefined, "s", { tier: "low", risk: "low", low_risk: true });
    expect(batchableIds([forged])).toEqual([]);
  });

  it("shows an irreversible card alone and offers no batch", () => {
    const plan = planSession([card("a", "command", "low"), card("b", "command", "low"), card("c", "delete", "irreversible"), card("d", "delete", "irreversible")]);
    expect(plan.shown.map((c) => c.id)).toEqual(["c"]);
    expect(plan.batch).toEqual([]);
    expect(plan.waiting).toBe(3);
  });

  it("batches only within one session and posts the low ids", async () => {
    render(<ApprovalBatch approvals={[card("a", "command", "low", "s1"), card("b", "edit", "low", "s1"),
      card("c", "command", "low", "s2"), card("d", "harness_edit", "high", "s1")]} />);
    expect(screen.getAllByText(/Approve all/).length).toBe(1);
    await act(async () => { fireEvent.click(screen.getByText("Approve all 2 low-risk")); });
    expect(post).toHaveBeenCalledWith("/approvals/batch", { session_id: "s1", ids: ["a", "b"], dwell_ms: expect.any(Number) });
  });

  it("disables Approve on an irreversible card for the first second, but Decline always works", async () => {
    render(<ApprovalBatch approvals={[card("c", "delete", "irreversible", "s", { path: "/x" })]} />);
    const approve = screen.getByText("Approve") as HTMLButtonElement;
    expect(approve.disabled).toBe(true);
    await act(async () => { fireEvent.click(approve); });
    expect(post).not.toHaveBeenCalled();
    await act(async () => { vi.advanceTimersByTime(1100); });
    expect(approve.disabled).toBe(false);
    await act(async () => { fireEvent.click(approve); });
    expect(post).toHaveBeenCalledWith("/approvals/c", { decision: "approve", dwell_ms: expect.any(Number) });
  });
});
