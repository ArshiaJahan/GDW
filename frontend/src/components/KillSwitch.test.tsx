import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const get = vi.hoisted(() => vi.fn());
const post = vi.hoisted(() => vi.fn());
vi.mock("../lib/api", () => ({ get, post }));

import { KillSwitch } from "./KillSwitch";

const idle = { halted: false, reason: "", at: null, running: 2 };
const halted = { halted: true, reason: "Stopped by you", at: 1, running: 0 };

afterEach(() => { cleanup(); get.mockReset(); post.mockReset(); });

describe("KillSwitch", () => {
  it("asks for a confirm before halting, and Cancel sends nothing", async () => {
    get.mockResolvedValue(idle);
    render(<KillSwitch pollMs={0} />);
    await act(async () => { fireEvent.click(await screen.findByText("Stop everything")); });
    expect(post).not.toHaveBeenCalled();
    expect(screen.getByRole("alertdialog")).toBeTruthy();
    fireEvent.click(screen.getByText("Cancel"));
    expect(post).not.toHaveBeenCalled();
    expect(screen.getByText("Stop everything")).toBeTruthy();
  });

  it("halts after the confirm and shows the banner", async () => {
    get.mockResolvedValue(idle);
    post.mockResolvedValue(halted);
    render(<KillSwitch pollMs={0} />);
    fireEvent.click(await screen.findByText("Stop everything"));
    await act(async () => { fireEvent.click(screen.getByText("Yes, stop everything")); });
    expect(post).toHaveBeenCalledWith("/kill-switch", { action: "halt" });
    expect(screen.getByRole("alert").textContent).toContain("Everything is stopped.");
  });

  it("shows the banner when already halted and Resume re-enables", async () => {
    get.mockResolvedValue(halted);
    post.mockResolvedValue(idle);
    render(<KillSwitch pollMs={0} />);
    expect(await screen.findByText("Everything is stopped.")).toBeTruthy();
    await act(async () => { fireEvent.click(screen.getByText("Resume")); });
    expect(post).toHaveBeenCalledWith("/kill-switch", { action: "resume" });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText("Stop everything")).toBeTruthy();
  });

  it("shows a failure instead of pretending it halted", async () => {
    get.mockResolvedValue(idle);
    post.mockRejectedValue(new Error("boom"));
    render(<KillSwitch pollMs={0} />);
    fireEvent.click(await screen.findByText("Stop everything"));
    await act(async () => { fireEvent.click(screen.getByText("Yes, stop everything")); });
    expect(screen.getByText("boom")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
