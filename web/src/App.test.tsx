import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import App from "./App";
import type { Inventory, RepoStatus } from "./types";

function repo(over: Partial<RepoStatus>): RepoStatus {
  return {
    key: over.name!.toLowerCase(), name: "x", where: ["forgejo"], relation: "forgejo only", copies: [], local: [],
    mirrors: [], links: [], upstream: null, fork_copy: null, summary: "-", needs: "ok", pairs: [], own_branches: [],
    copies_agree: null, mirror_notes: [], actions: [], errors: [], ...over,
  };
}

const llama = repo({
  name: "llama.cpp", needs: "behind", summary: "1 behind",
  upstream: { source: "fork", url: "file:///up", ref: "forgejo:ggml/llama.cpp", branch: "main", remote: null },
  copies: [{ ref: "forgejo:demo/llama.cpp", default_branch: "main", private: false, archived: false, empty: false, fork: true,
             parent: "forgejo:ggml/llama.cpp", mirror: false, mirror_source: null, mirror_updated: null, mirror_interval: null,
             html_url: "http://forge/demo/llama.cpp", pushed_at: null, description: "" }],
  pairs: [{ fork_branch: "main", upstream_branch: "main", state: "behind", ahead: 0, behind: 2, fork_sha: "a", upstream_sha: "b",
            via: "api", detail: "", action: "fast-forward" }],
  actions: [{ action: "fast-forward", target: "forgejo:demo/llama.cpp", branch: "main", upstream_branch: "main", sha: "bbbbbbbbbb",
              detail: "fast-forward forgejo:demo/llama.cpp:main by 2 commit(s)" }],
});
const whisper = repo({ name: "whisper.cpp", needs: "diverged", summary: "1 diverged" });
const rock = repo({ name: "TheRock", needs: "ok", summary: "1 up-to-date" });

const inventory: Inventory = {
  ok: true, dry_run: true, built_at: Date.now() / 1000, seconds: 1.2, errors: [], applied: [],
  forges: [{ id: "forgejo", kind: "gitea", url: "http://forge" }],
  statuses: [rock, whisper, llama],
};

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  history.replaceState(null, "", "/inventory");
  fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.startsWith("/api/inventory/sync")) {
      const body = JSON.parse(String(init?.body));
      return new Response(JSON.stringify({
        ...inventory, dry_run: !body.apply,
        applied: [{ repo: "llama.cpp", ...llama.actions[0], result: { ok: true, action: "fast-forward", detail: "synced with its parent" } }],
      }));
    }
    return new Response(JSON.stringify(inventory));
  });
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("lists repos with the ones that need something first", async () => {
  render(<App />);
  const rows = await screen.findAllByRole("row");
  const names = rows.slice(1).map((r) => within(r).getAllByRole("button")[0].textContent);
  expect(names).toEqual(["whisper.cpp", "llama.cpp", "TheRock"]);
  expect(screen.getByRole("button", { name: /Behind\s*1/ })).toBeTruthy();
});

test("tiles filter the table and search narrows it", async () => {
  render(<App />);
  await screen.findByText("whisper.cpp");
  fireEvent.click(screen.getByRole("button", { name: /Diverged\s*1/ }));
  expect(screen.queryByText("llama.cpp")).toBeNull();
  expect(screen.getByText("whisper.cpp")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /Repositories/ }));
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "ggml" } });
  expect(screen.getByText("llama.cpp")).toBeTruthy();
  expect(screen.queryByText("whisper.cpp")).toBeNull();
  expect(location.search).toContain("q=ggml");
});

test("only repos with a safe action can be selected", async () => {
  render(<App />);
  await screen.findByText("llama.cpp");
  expect((screen.getByLabelText("Select whisper.cpp") as HTMLInputElement).disabled).toBe(true);
  expect((screen.getByLabelText("Select llama.cpp") as HTMLInputElement).disabled).toBe(false);
});

test("the detail panel explains a repo and closes on Escape", async () => {
  render(<App />);
  fireEvent.click(await screen.findByText("llama.cpp"));
  const panel = screen.getByRole("dialog", { name: "llama.cpp" });
  expect(within(panel).getByText("the forge's fork parent")).toBeTruthy();
  expect(within(panel).getByText(/fast-forward forgejo:demo\/llama.cpp:main by 2/)).toBeTruthy();
  fireEvent.keyDown(document, { key: "Escape" });
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("sync asks first, sends apply for the chosen repos only, then reloads", async () => {
  render(<App />);
  await screen.findByText("llama.cpp");
  fireEvent.click(screen.getByLabelText("Select llama.cpp"));
  fireEvent.click(screen.getByRole("button", { name: /Review sync/ }));
  const dialog = screen.getByRole("dialog", { name: /Sync 1 repo/ });
  expect(fetchMock.mock.calls.some(([u]) => String(u).includes("/sync"))).toBe(false);   // nothing sent yet
  await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: /Apply 1 action/ })));
  const call = fetchMock.mock.calls.find(([u]) => String(u).includes("/api/inventory/sync"))!;
  expect(JSON.parse(String(call[1].body))).toEqual({ apply: true, repos: ["llama.cpp"] });
  expect(await screen.findByText("Sync finished")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  await waitFor(() => expect(fetchMock.mock.calls.some(([u]) => String(u) === "/api/inventory?refresh=1")).toBe(true));
});

test("cancel sends nothing", async () => {
  render(<App />);
  await screen.findByText("llama.cpp");
  fireEvent.click(screen.getByRole("button", { name: /^Sync 1 repo…$/ }));
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(fetchMock.mock.calls.some(([u]) => String(u).includes("/sync"))).toBe(false);
});

test("a failed load says so and can retry", async () => {
  fetchMock.mockImplementationOnce(async () => new Response(JSON.stringify({ ok: false, error: "forge down" }), { status: 502 }));
  render(<App />);
  expect(await screen.findByText("forge down")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(await screen.findByText("llama.cpp")).toBeTruthy();
});
