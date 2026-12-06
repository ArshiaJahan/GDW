import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

vi.mock("./Composer", () => ({ Composer: () => null }));
vi.mock("./ClaudeCode", () => ({ ClaudeCodeChip: () => null, ClaudeLoginNotice: () => null }));
vi.mock("./NewSession", () => ({ NewSession: () => null }));
vi.mock("./SessionTasks", () => ({ SessionTasks: () => null }));
vi.mock("./SetupChecklist", () => ({ SetupChecklist: () => null, NoKeyNotice: () => null }));
vi.mock("./LimitsBanner", () => ({ SessionLimitBanner: () => null }));
vi.mock("./toolRenderers", () => ({ toolRenderers: {} }));
vi.mock("./ui", () => ({ useModelCatalog: () => {}, modelLabel: (m: string) => m, ProviderDot: () => null, EffortMeter: () => null }));

vi.mock("../lib/api", async (orig) => ({
  ...(await orig<typeof import("../lib/api")>()),
  get: vi.fn(async (path: string) => (path.endsWith("/tripwire") ? { tripped: true } : {})),
  post: vi.fn(async () => ({})),
}));

import { useStore, type Session } from "../lib/store";
import { Chat, formatWait, statusText } from "./Chat";

afterEach(cleanup);

it("reserves readable title space while truncating a long session title", () => {
  const title = "A long title for a Claude subscription session";
  useStore.setState({ currentId: "s1", sessions: [{ id: "s1", title, model: "claude-sonnet-5-5", harness: "claude_code" } as Session] });
  render(<Chat />);
  const heading = screen.getByRole("heading", { name: title });
  expect(heading.classList.contains("truncate")).toBe(true);
  expect(heading.classList.contains("min-w-[6rem]")).toBe(true);
});

it("shows long rate-limit waits in days and hours, not raw seconds", () => {
  expect(formatWait(8)).toBe("8s");
  expect(formatWait(200)).toBe("3m 20s");
  expect(formatWait(7500)).toBe("2h 5m");
  expect(formatWait(546594)).toBe("6d 7h");
  const now = 1_000_000_000_000;
  const retry = { kind: "rate_limit", text: "Claude is busy, retrying in 8s", until: now / 1000 + 8, attempt: 1, max_attempts: 10 };
  expect(statusText(retry, now)).toBe("Rate limited, retrying in 8s");
  const plan = { kind: "rate_limit", text: "Claude plan limit reached (seven day), resets Thu 06:00", until: now / 1000 + 546594 };
  expect(statusText(plan, now)).toBe("Claude plan limit reached (seven day), resets Thu 06:00 (in 6d 7h)");
});

const notice = (id: string, kind: string, text: string, extra = {}) =>
  ({ id, role: "assistant", content: [{ type: "text", text }], meta: { notice: kind, ...extra } }) as never;

it("shows a touched decoy as a red alert with Clear, and broken Unity references with Open Rewind", async () => {
  useStore.setState({
    currentId: "s1", sidePanelOpen: false,
    sessions: [{ id: "s1", title: "T", model: "claude-sonnet-5-5", harness: "builtin", status: "idle" } as Session],
    messages: { s1: [notice("n1", "tripwire", "A decoy secret was touched by Bash. The session was stopped.", { level: "danger" }),
                     notice("n2", "unity_refs", "**Unity references broke** this turn", { snapshot_id: "snap1" })] },
  });
  render(<Chat />);
  const alert = screen.getByText(/decoy secret was touched/).closest("[data-notice]") as HTMLElement;
  expect(alert.getAttribute("role")).toBe("alert");
  await waitFor(() => expect(screen.getByRole("button", { name: "Clear" })).toBeTruthy());
  expect(screen.getByRole("button", { name: "Open Rewind" })).toBeTruthy();
  expect((screen.getByText(/Unity references broke/).closest("[data-notice]") as HTMLElement).getAttribute("role")).toBe("note");
});

it("renders tests_weakened findings, no_snapshot (amber) and codex_limits (grey) notices", () => {
  useStore.setState({
    currentId: "s1",
    sessions: [{ id: "s1", title: "T", model: "claude-sonnet-5-5", harness: "builtin", status: "idle" } as Session],
    messages: { s1: [notice("a", "tests_weakened", "Tests were weakened", { findings: ["removed assert in FooTests", "skipped BarTests"] }),
                     notice("b", "no_snapshot", "No snapshot for this turn: folder too broad"),
                     notice("c", "codex_limits", "Codex runs its own tools; guardrails check afterwards.")] },
  });
  render(<Chat />);
  expect(screen.getByText("removed assert in FooTests")).toBeTruthy();
  expect(screen.getByText("skipped BarTests")).toBeTruthy();
  const snap = screen.getByText(/No snapshot for this turn/).closest("[data-notice]") as HTMLElement;
  expect(snap.getAttribute("data-notice")).toBe("no_snapshot");
  expect(snap.style.background).toContain("--warn");
  const codex = screen.getByText(/Codex runs its own tools/).closest("[data-notice]") as HTMLElement;
  expect(codex.style.background).toBe("");
});
