import type { Inventory } from "./types";

/** The app's URL prefix when it runs behind a proxy (Flask fills the meta tag from X-Upstream-Base). */
export function basePath(): string {
  const m = document.querySelector<HTMLMetaElement>('meta[name="upstream-base"]');
  return (m?.content || "").replace(/\/$/, "");
}

export class ApiError extends Error {
  constructor(message: string, public status: number) {
    super(message);
  }
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  let r: Response;
  try {
    r = await fetch(basePath() + path, init);
  } catch {
    throw new ApiError("Can't reach Upstream Manager. Is it still running?", 0);
  }
  let body: any = null;
  try {
    body = await r.json();
  } catch {
    /* not JSON */
  }
  if (!r.ok || body?.ok === false) {
    throw new ApiError(body?.error || `${r.status} ${r.statusText}`, r.status);
  }
  return body as T;
}

export function fetchInventory(refresh = false): Promise<Inventory> {
  return call<Inventory>(`/api/inventory${refresh ? "?refresh=1" : ""}`);
}

/** apply=false returns the plan; apply=true carries out the fast-forwards and mirror syncs for `repos`. */
export function syncRepos(apply: boolean, repos: string[]): Promise<Inventory> {
  return call<Inventory>("/api/inventory/sync", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ apply, repos }),
  });
}
