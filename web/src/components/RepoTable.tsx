import { NEEDS_ORDER, PAIR_TONE, refUrl } from "../format";
import { SAFE_ACTIONS, type ForgeInfo, type RepoStatus } from "../types";
import { ForgePill, RefLink, StatusBadge } from "./ui";

export type SortKey = "needs" | "name" | "where" | "upstream";

export interface Sort {
  key: SortKey;
  dir: 1 | -1;
}

export function sortRepos(list: RepoStatus[], sort: Sort): RepoStatus[] {
  const val = (r: RepoStatus): string | number => {
    switch (sort.key) {
      case "needs":
        return NEEDS_ORDER.indexOf(r.needs);
      case "where":
        return r.where.join(",");
      case "upstream":
        return r.upstream?.ref ?? r.upstream?.url ?? "~";
      default:
        return r.name.toLowerCase();
    }
  };
  return [...list].sort((a, b) => {
    const x = val(a), y = val(b);
    const c = x < y ? -1 : x > y ? 1 : 0;
    return c * sort.dir || a.name.localeCompare(b.name);
  });
}

export function actionable(r: RepoStatus): boolean {
  return r.actions.some((a) => SAFE_ACTIONS.has(a.action));
}

function planText(r: RepoStatus): string {
  const ff = r.actions.filter((a) => a.action === "fast-forward").length;
  const mir = r.actions.filter((a) => a.action === "mirror-sync").length;
  const bits: string[] = [];
  if (ff) bits.push(`Fast-forward ${ff === 1 ? r.actions.find((a) => a.action === "fast-forward")?.branch ?? "1 branch" : `${ff} branches`}`);
  if (mir) bits.push(mir === 1 ? "Run mirror" : `Run ${mir} mirrors`);
  if (!bits.length && r.needs === "diverged") return "Merge by hand";
  return bits.join(" · ");
}

function BranchBar({ r }: { r: RepoStatus }) {
  if (!r.pairs.length) return <span className="muted">-</span>;
  const behind = r.pairs.reduce((n, p) => n + p.behind, 0);
  const ahead = r.pairs.reduce((n, p) => n + p.ahead, 0);
  return (
    <div className="branchcell">
      <div className="pips" aria-hidden>
        {r.pairs.slice(0, 14).map((p) => (
          <i key={p.fork_branch} className={`pip tone-${PAIR_TONE[p.state] ?? "muted"}`} title={`${p.fork_branch}: ${p.state}`} />
        ))}
        {r.pairs.length > 14 && <span className="muted small">+{r.pairs.length - 14}</span>}
      </div>
      <span className="small soft">
        {r.summary}
        {(behind > 0 || ahead > 0) && (
          <span className="counts">
            {behind > 0 && <span className="tone-warn-text"> −{behind}</span>}
            {ahead > 0 && <span className="tone-info-text"> +{ahead}</span>}
          </span>
        )}
      </span>
    </div>
  );
}

interface Props {
  rows: RepoStatus[];
  forges: ForgeInfo[];
  sort: Sort;
  onSort: (k: SortKey) => void;
  selected: Set<string>;
  onToggle: (key: string) => void;
  onToggleAll: (keys: string[], on: boolean) => void;
  onOpen: (key: string) => void;
  openKey: string | null;
}

export function RepoTable({ rows, forges, sort, onSort, selected, onToggle, onToggleAll, onOpen, openKey }: Props) {
  const selectable = rows.filter(actionable).map((r) => r.key);
  const allOn = selectable.length > 0 && selectable.every((k) => selected.has(k));
  const someOn = selectable.some((k) => selected.has(k));

  const th = (key: SortKey, label: string, cls = "") => (
    <th className={cls} aria-sort={sort.key === key ? (sort.dir === 1 ? "ascending" : "descending") : "none"}>
      <button className="sorter" onClick={() => onSort(key)}>
        {label}
        <span className="arrow" aria-hidden>
          {sort.key === key ? (sort.dir === 1 ? "▲" : "▼") : ""}
        </span>
      </button>
    </th>
  );

  return (
    <div className="table-wrap">
      <table className="repos">
        <thead>
          <tr>
            <th className="check">
              <input
                type="checkbox"
                aria-label="Select every repo that can be synced"
                checked={allOn}
                ref={(el) => {
                  if (el) el.indeterminate = someOn && !allOn;
                }}
                disabled={!selectable.length}
                onChange={(e) => onToggleAll(selectable, e.target.checked)}
              />
            </th>
            {th("name", "Repository")}
            {th("where", "Lives on", "hide-sm")}
            {th("upstream", "Upstream", "hide-md")}
            <th className="hide-sm">Branches</th>
            {th("needs", "Status")}
            <th className="hide-md">Plan</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => {
            const can = actionable(r);
            const upRef = r.upstream?.ref ?? null;
            return (
              <tr
                key={r.key}
                className={`${openKey === r.key ? "open" : ""} ${selected.has(r.key) ? "picked" : ""}`}
                onClick={() => onOpen(r.key)}
              >
                <td className="check" onClick={(e) => e.stopPropagation()}>
                  <input
                    type="checkbox"
                    aria-label={`Select ${r.name}`}
                    checked={selected.has(r.key)}
                    disabled={!can}
                    title={can ? "Include in the sync" : "Nothing to sync safely"}
                    onChange={() => onToggle(r.key)}
                  />
                </td>
                <td>
                  <button className="repo-name" onClick={(e) => (e.stopPropagation(), onOpen(r.key))}>
                    {r.name}
                  </button>
                  <div className="sub">
                    {r.relation}
                    {r.copies.some((c) => c.archived) && <span className="tag">archived</span>}
                    {r.copies.some((c) => c.private) && <span className="tag">private</span>}
                  </div>
                </td>
                <td className="hide-sm">
                  <div className="pills">
                    {r.where.map((w) => (
                      <ForgePill key={w} id={w} />
                    ))}
                    {r.local.length > 0 && <span className="forge forge-local">Local</span>}
                  </div>
                </td>
                <td className="hide-md">
                  {r.upstream ? (
                    upRef ? (
                      <span onClick={(e) => e.stopPropagation()}>
                        <RefLink refName={upRef} href={refUrl(upRef, forges)} showForge={false} />
                        {r.upstream.source !== "fork" && <span className="tag">{r.upstream.source}</span>}
                      </span>
                    ) : (
                      <span className="mono small soft ellipsis" title={r.upstream.url}>
                        {r.upstream.url}
                      </span>
                    )
                  ) : (
                    <span className="muted">None</span>
                  )}
                </td>
                <td className="hide-sm">
                  <BranchBar r={r} />
                </td>
                <td>
                  <StatusBadge needs={r.needs} />
                </td>
                <td className="hide-md small soft">{planText(r) || <span className="muted">-</span>}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
