import type { CopiesAgree, ForgeInfo, Needs, PairState } from "./types";

export const NEEDS_ORDER: Needs[] = ["errors", "diverged", "behind", "differs", "attention", "ok"];

export const NEEDS_LABEL: Record<Needs, string> = {
  errors: "Errors",
  diverged: "Diverged",
  behind: "Behind",
  differs: "Copies differ",
  attention: "Attention",
  ok: "Up to date",
};

export const NEEDS_HELP: Record<Needs, string> = {
  errors: "Couldn't be checked: see the details",
  diverged: "Your branch and upstream both have new commits: needs a merge",
  behind: "Only behind upstream, or a mirror is stale: can be synced safely",
  differs: "Copies on two forges don't match",
  attention: "A branch or mirror needs a look",
  ok: "Level with upstream",
};

export const NEEDS_TONE: Record<Needs, "bad" | "warn" | "info" | "good"> = {
  errors: "bad",
  diverged: "bad",
  behind: "warn",
  differs: "info",
  attention: "warn",
  ok: "good",
};

export const PAIR_TONE: Record<PairState, "bad" | "warn" | "info" | "good" | "muted"> = {
  "up-to-date": "good",
  behind: "warn",
  ahead: "info",
  diverged: "bad",
  missing: "muted",
  error: "bad",
  unknown: "muted",
};

/** "forgejo:demo/llama.cpp" -> { forge: "forgejo", full: "demo/llama.cpp" } */
export function splitRef(ref: string): { forge: string; full: string } {
  const i = ref.indexOf(":");
  return i < 0 ? { forge: "", full: ref } : { forge: ref.slice(0, i), full: ref.slice(i + 1) };
}

/** Web address of a "forge:owner/name" ref, from the forge's base URL. */
export function refUrl(ref: string | null, forges: ForgeInfo[]): string | null {
  if (!ref) return null;
  const { forge, full } = splitRef(ref);
  const f = forges.find((x) => x.id === forge);
  if (!f) return null;
  return `${f.url.replace(/\/$/, "")}/${full}`;
}

export function relTime(iso: string | number | null | undefined, now = Date.now()): string {
  if (iso == null || iso === "") return "never";
  const t = typeof iso === "number" ? iso * 1000 : Date.parse(iso);
  if (Number.isNaN(t)) return String(iso);
  const s = Math.round((now - t) / 1000);
  if (s < 45) return "just now";
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  if (h < 36) return `${h} h ago`;
  const d = Math.round(h / 24);
  return `${d} days ago`;
}

export function plural(n: number, one: string, many = one + "s"): string {
  return `${n} ${n === 1 ? one : many}`;
}

export function copiesText(c: CopiesAgree): string {
  if (c.state === "error") return `Couldn't compare ${c.a} and ${c.b}: ${c.detail ?? ""}`;
  if (c.state === "up-to-date") return "Both copies are the same";
  if (c.state === "unrelated") return "The copies share no history: two different projects with one name";
  const parts: string[] = [];
  if (c.a_has) parts.push(`${c.a} has ${plural(c.a_has, "commit")} the other lacks`);
  if (c.b_has) parts.push(`${c.b} has ${plural(c.b_has, "commit")} the other lacks`);
  return parts.join("; ") || c.state;
}

export function shortSha(sha: string | null | undefined): string {
  return sha ? sha.slice(0, 8) : "-";
}
