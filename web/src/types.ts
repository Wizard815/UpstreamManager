// The JSON of /api/inventory and /api/inventory/sync (sync.Status.to_dict, inventory.Record.to_dict).

export type Needs = "errors" | "diverged" | "behind" | "differs" | "attention" | "ok";
export type PairState = "up-to-date" | "behind" | "ahead" | "diverged" | "missing" | "error" | "unknown";

export interface Copy {
  ref: string;                 // "forgejo:demo/llama.cpp"
  default_branch: string | null;
  private: boolean;
  archived: boolean;
  empty: boolean;
  fork: boolean;
  parent: string | null;
  mirror: boolean;
  mirror_source: string | null;
  mirror_updated: string | null;
  mirror_interval: string | null;
  html_url: string | null;
  pushed_at: string | null;
  description: string;
}

export interface Mirror {
  kind: "pull" | "push";
  holder: string;
  other: string;
  last_update: string | null;
  last_error: string | null;
  interval: string | null;
}

export interface Upstream {
  source: "fork" | "local" | "mirror";
  url: string;
  ref: string | null;
  branch: string | null;
  remote: string | null;
}

export interface Pair {
  fork_branch: string;
  upstream_branch: string;
  state: PairState;
  ahead: number;
  behind: number;
  fork_sha: string | null;
  upstream_sha: string | null;
  via: string;
  detail: string;
  action: string;
}

export interface ActionResult {
  ok: boolean;
  action: string;
  detail: string;
}

export interface PlannedAction {
  action: "fast-forward" | "mirror-sync" | string;
  target: string;
  branch?: string;
  upstream_branch?: string;
  sha?: string;
  detail: string;
  result?: ActionResult;
}

export interface CopiesAgree {
  a: string;
  b: string;
  state: string;
  a_has?: number;
  b_has?: number;
  detail?: string;
}

export interface RepoStatus {
  key: string;
  name: string;
  where: string[];
  relation: string;
  copies: Copy[];
  local: { path: string; [k: string]: unknown }[];
  mirrors: Mirror[];
  links: string[];
  upstream: Upstream | null;
  fork_copy: string | null;
  summary: string;
  needs: Needs;
  pairs: Pair[];
  own_branches: string[];
  copies_agree: CopiesAgree | null;
  mirror_notes: string[];
  actions: PlannedAction[];
  errors: string[];
}

export interface ForgeInfo {
  id: string;
  kind: "github" | "gitea" | string;
  url: string;
}

export interface Inventory {
  ok: boolean;
  dry_run: boolean;
  built_at?: number;
  seconds: number;
  forges: ForgeInfo[];
  errors: string[];
  statuses: RepoStatus[];
  applied: (PlannedAction & { repo: string })[];
}

export const SAFE_ACTIONS = new Set(["fast-forward", "mirror-sync"]);
