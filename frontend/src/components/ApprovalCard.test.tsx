// Approval kinds without their own renderer use the generic card (subject, markdown, buttons, note),
// and harness-written chat messages are dispatched to their row components by meta key.
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const post = vi.hoisted(() => vi.fn(async () => ({})));
vi.mock("../lib/api", () => ({ post }));

import { ApprovalCard } from "./ApprovalCard";
import { metaRow } from "./rows";
import { GateRow } from "./rows/GateRow";
import { SkillLoadRow } from "./rows/SkillLoadRow";

afterEach(() => { cleanup(); post.mockClear(); });

describe("generic approval card", () => {
  it("shows the Opus title, tier, effort and brief before consent", async () => {
    render(<ApprovalCard a={{ id: "apr_opus", kind: "opus_subagent", status: "pending", session_id: "s", payload: {
      subject: "Opus subagent: review", name: "review", tier: "claude.deep", model: "claude-opus-5-5",
      effort: "medium", instructions: "Check the design before implementation.",
    } }} />);
    expect(screen.getByText("Start an Opus subagent?")).toBeTruthy();
    expect(screen.getByText("Tier: claude.deep · Effort: medium")).toBeTruthy();
    expect(screen.getByText("Check the design before implementation.")).toBeTruthy();
    await act(async () => { fireEvent.click(screen.getByText("Decline")); });
    expect(post).toHaveBeenCalledWith("/approvals/apr_opus", { dwell_ms: expect.any(Number), decision: "deny" });
  });

  it("shows subject and markdown, and answers with the chosen button and the note", async () => {
    render(<ApprovalCard a={{ id: "apr_1", kind: "gate_escalation", status: "pending", session_id: "s", payload: {
      subject: "Gate still fails", markdown: "**3 errors** in Hit.cs", note: { label: "Your notes" },
      buttons: [{ id: "accept", label: "Accept as is", decision: "approve", style: "primary" }, { id: "park", label: "Park", decision: "deny" }],
    } }} />);
    expect(screen.getByText("Gate still fails")).toBeTruthy();
    expect(screen.getByText("3 errors").tagName).toBe("STRONG");
    expect(screen.queryByText("Approve")).toBeNull();
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "try later" } });
    await act(async () => { fireEvent.click(screen.getByText("Park")); });
    expect(post).toHaveBeenCalledWith("/approvals/apr_1", { dwell_ms: expect.any(Number), decision: "deny", choice: "park", note: "try later" });
  });

  it("falls back to Approve / Decline without buttons", async () => {
    render(<ApprovalCard a={{ id: "apr_2", kind: "hook_trust", status: "pending", session_id: "s", payload: { subject: ".gamedevworkstation/hooks.toml", markdown: "x" } }} />);
    expect(screen.getByText("Trust this hook file?")).toBeTruthy();
    await act(async () => { fireEvent.click(screen.getByText("Approve")); });
    expect(post).toHaveBeenCalledWith("/approvals/apr_2", { dwell_ms: expect.any(Number), decision: "approve", choice: undefined, note: undefined });
  });

  it("keeps the dedicated renderers' answer unchanged", async () => {
    render(<ApprovalCard a={{ id: "apr_3", kind: "command", status: "pending", session_id: "s", payload: { command: "ls", cwd: "/tmp" } }} />);
    await act(async () => { fireEvent.click(screen.getByText("Approve")); });
    expect(post).toHaveBeenCalledWith("/approvals/apr_3", { dwell_ms: expect.any(Number), decision: "approve" });
  });
});

describe("Claude Code question card", () => {
  const card = (multi = false) => ({ id: "apr_q", kind: "claude_code_question", status: "pending", session_id: "s", payload: {
    subject: "Color", markdown: "Which color?", note: { label: "Other" },
    question: { multi, options: [{ id: "o0", label: "Red", description: "warm" }, { id: "o1", label: "Blue" }] },
    buttons: [{ id: "o0", label: "Red", decision: "approve" }, { id: "o1", label: "Blue", decision: "approve" },
      { id: "submit", label: "Submit", decision: "approve", style: "primary" }, { id: "skip", label: "Don't answer", decision: "deny" }],
  } });
  const submit = () => screen.getByText("Submit") as HTMLButtonElement;

  it("enables Submit once an option is picked, and sends the pick", async () => {
    render(<ApprovalCard a={card()} />);
    expect(screen.queryByRole("button", { name: "Red" })).toBeNull();  // options are choices, not instant buttons
    expect(submit().disabled).toBe(true);
    fireEvent.click(screen.getByRole("radio", { name: /Blue/ }));
    expect(submit().disabled).toBe(false);
    await act(async () => { fireEvent.click(submit()); });
    expect(post).toHaveBeenCalledWith("/approvals/apr_q", { dwell_ms: expect.any(Number), decision: "approve", choice: "submit", choices: ["o1"], note: "" });
  });

  it("enables Submit when Other has text, and Other replaces a single pick", async () => {
    render(<ApprovalCard a={card()} />);
    fireEvent.click(screen.getByRole("radio", { name: /Red/ }));
    fireEvent.change(screen.getByLabelText("Other answer"), { target: { value: "Green" } });
    expect((screen.getByRole("radio", { name: /Red/ }) as HTMLInputElement).checked).toBe(false);
    expect(submit().disabled).toBe(false);
    await act(async () => { fireEvent.click(submit()); });
    expect(post).toHaveBeenCalledWith("/approvals/apr_q", { dwell_ms: expect.any(Number), decision: "approve", choice: "submit", choices: [], note: "Green" });
  });

  it("Other with no text keeps Submit off; multi-select sends every pick plus Other", async () => {
    render(<ApprovalCard a={card(true)} />);
    fireEvent.click(screen.getByRole("checkbox", { name: "Other" }));
    expect(submit().disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox", { name: /Red/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /Blue/ }));
    fireEvent.change(screen.getByLabelText("Other answer"), { target: { value: "Green" } });
    await act(async () => { fireEvent.click(submit()); });
    expect(post).toHaveBeenCalledWith("/approvals/apr_q", { dwell_ms: expect.any(Number), decision: "approve", choice: "submit", choices: ["o0", "o1"], note: "Green" });
  });

  it("Don't answer is always available", async () => {
    render(<ApprovalCard a={card()} />);
    await act(async () => { fireEvent.click(screen.getByText("Don't answer")); });
    expect(post).toHaveBeenCalledWith("/approvals/apr_q", { dwell_ms: expect.any(Number), decision: "deny", choice: "skip", choices: [], note: "" });
  });
});

describe("chat meta rows", () => {
  const msg = (meta: Record<string, unknown>) => ({ id: "m", role: "user" as const, content: [{ type: "text", text: "body" }], meta });
  it("dispatches by meta key", () => {
    expect(metaRow(msg({ gate: { id: "unity.compile", status: "fail", attempt: 1, max: 2 } }))).toBe(GateRow);
    expect(metaRow(msg({ skill_load: "play-verify" }))).toBe(SkillLoadRow);
    expect(metaRow(msg({ invoked_skill: "x" }))).toBeNull();
    render(<GateRow m={msg({ gate: { id: "unity.compile", status: "fail", attempt: 1, max: 2 } })} />);
    expect(screen.getByText("Gate unity.compile failed (attempt 1/2)")).toBeTruthy();
  });
});
