import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const get = vi.hoisted(() => vi.fn());
const post = vi.hoisted(() => vi.fn(async () => ({ ok: true, restored: 2, deleted: 1, undo_snapshot: "u" })));
vi.mock("../lib/api", () => ({ get, post }));

import { TurnRewind } from "./TurnRewind";

afterEach(() => { cleanup(); get.mockReset(); post.mockClear(); });

const SNAPS = { snapshots: [{ id: "s2", ts: 1700000000, files: 12, reason: "turn start" }] };
const DIFF = { changes: [{ path: "Assets/Art/a.png", change: "deleted" }, { path: "Assets/new.cs", change: "added" }] };
const setup = () => get.mockImplementation(async (p: string) => (p.endsWith("/diff") ? DIFF : SNAPS));

describe("TurnRewind", () => {
  it("shows the diff first, needs a confirm, then posts the restore", async () => {
    setup();
    render(<TurnRewind sessionId="sx" />);
    const b = await screen.findByText(/Before turn/);
    await act(async () => { fireEvent.click(b); });
    expect(screen.getByText("Assets/Art/a.png")).toBeTruthy();
    expect(screen.getByText("Assets/new.cs")).toBeTruthy();
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("Rewind to before this turn"));
    expect(post).not.toHaveBeenCalled();
    await act(async () => { fireEvent.click(screen.getByText("Confirm rewind")); });
    expect(post).toHaveBeenCalledWith("/sessions/sx/turn-snapshots/s2/restore", {});
    expect(await screen.findByRole("status")).toBeTruthy();
  });

  it("cancel does nothing and a running session can't be rewound", async () => {
    setup();
    const { rerender } = render(<TurnRewind sessionId="sx" />);
    const b = await screen.findByText(/Before turn/);
    await act(async () => { fireEvent.click(b); });
    fireEvent.click(screen.getByText("Rewind to before this turn"));
    fireEvent.click(screen.getByText("Cancel"));
    expect(post).not.toHaveBeenCalled();
    rerender(<TurnRewind sessionId="sx" running />);
    expect((screen.getByText("Rewind to before this turn").closest("button") as HTMLButtonElement).disabled).toBe(true);
  });

  it("shows an empty state and errors", async () => {
    get.mockResolvedValueOnce({ snapshots: [] });
    render(<TurnRewind sessionId="sx" />);
    expect(await screen.findByText(/No snapshots yet/)).toBeTruthy();
    cleanup();
    get.mockRejectedValueOnce(new Error("boom"));
    render(<TurnRewind sessionId="sx" />);
    expect((await screen.findByRole("alert")).textContent).toBe("boom");
  });

  it("groups a turn's start and end snapshots as Before/After turn N", async () => {
    get.mockResolvedValueOnce({ snapshots: [
      { id: "e2", ts: 1700000400, files: 3, reason: "turn end", turn_id: "t2" },
      { id: "s2", ts: 1700000300, files: 3, reason: "turn start", turn_id: "t2" },
      { id: "e1", ts: 1700000200, files: 3, reason: "turn end", turn_id: "t1" },
      { id: "s1", ts: 1700000100, files: 3, reason: "turn start", turn_id: "t1" },
    ] });
    render(<TurnRewind sessionId="sx" />);
    expect(await screen.findByText(/Before turn 1/)).toBeTruthy();
    expect(screen.getByText(/After turn 1/)).toBeTruthy();
    expect(screen.getByText(/Before turn 2/)).toBeTruthy();
    expect(screen.getByText(/After turn 2/)).toBeTruthy();
    expect(screen.queryByText(/· turn end/)).toBeNull();
  });

  it("marks large files as not restorable in the diff and reports them after a restore", async () => {
    get.mockImplementation(async (p: string) => (p.endsWith("/diff")
      ? { changes: [{ path: "big.bin", change: "modified", restorable: false, note: "large file changed (not restorable)" }, { path: "a.cs", change: "added" }] }
      : SNAPS));
    post.mockResolvedValueOnce({ ok: true, restored: 1, deleted: 1, undo_snapshot: "u", not_restorable: ["big.bin"], note: "1 large file(s) could not be restored" } as never);
    render(<TurnRewind sessionId="sx" />);
    const b = await screen.findByText(/Before turn/);
    await act(async () => { fireEvent.click(b); });
    expect(screen.getByText("large file changed (not restorable)")).toBeTruthy();
    fireEvent.click(screen.getByText("Rewind to before this turn"));
    await act(async () => { fireEvent.click(screen.getByText("Confirm rewind")); });
    const w = await screen.findByTestId("not-restorable");
    expect(w.textContent).toContain("could not be restored");
    expect(w.textContent).toContain("big.bin");
  });

  it("git restore is off by default and sent as git:true when ticked, showing the git note", async () => {
    setup();
    post.mockResolvedValueOnce({ ok: true, restored: 1, deleted: 0, undo_snapshot: "u", git: { note: "objects are gone: run git fetch" }, note: "objects are gone: run git fetch" } as never);
    render(<TurnRewind sessionId="sx" />);
    const b = await screen.findByText(/Before turn/);
    await act(async () => { fireEvent.click(b); });
    fireEvent.click(screen.getByText("Rewind to before this turn"));
    const box = screen.getByLabelText(/Also restore git branches and refs/) as HTMLInputElement;
    expect(box.checked).toBe(false);
    fireEvent.click(box);
    await act(async () => { fireEvent.click(screen.getByText("Confirm rewind")); });
    expect(post).toHaveBeenCalledWith("/sessions/sx/turn-snapshots/s2/restore", { git: true });
    expect(screen.getByTestId("not-restorable").textContent).toContain("git fetch");
  });
});
