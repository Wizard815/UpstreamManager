import { copiesText, PAIR_TONE, plural, refUrl, relTime, shortSha } from "../format";
import type { ForgeInfo, RepoStatus } from "../types";
import { RefLink, Section, StatusBadge, useOverlay } from "./ui";

interface Props {
  repo: RepoStatus | null;
  forges: ForgeInfo[];
  onClose: () => void;
  onSync: (key: string) => void;
  canSync: boolean;
}

export function RepoDrawer({ repo, forges, onClose, onSync, canSync }: Props) {
  const ref = useOverlay(!!repo, onClose);
  if (!repo) return null;
  const r = repo;
  const problems = [...r.errors];
  return (
    <div className="overlay drawer-overlay" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <aside className="drawer" role="dialog" aria-modal="true" aria-labelledby="drawer-title" tabIndex={-1} ref={ref}>
        <header className="drawer-head">
          <div>
            <h2 id="drawer-title">{r.name}</h2>
            <div className="sub">{r.relation}</div>
          </div>
          <StatusBadge needs={r.needs} />
          <button className="icon-btn" aria-label="Close" onClick={onClose}>
            ✕
          </button>
        </header>

        <div className="drawer-body">
          {problems.length > 0 && (
            <div className="callout bad">
              <b>Couldn't check everything</b>
              <ul>
                {problems.map((e, i) => (
                  <li key={i}>{e}</li>
                ))}
              </ul>
            </div>
          )}

          {r.needs === "diverged" && (
            <div className="callout bad">
              <b>Needs a merge</b>
              <p>
                Your branch and upstream both have commits the other lacks. Upstream Manager never merges or force-pushes
                on its own: merge in a workspace, then push.
              </p>
            </div>
          )}

          <Section title="Copies">
            <ul className="list">
              {r.copies.map((c) => (
                <li key={c.ref}>
                  <RefLink refName={c.ref} href={c.html_url} />
                  <span className="flags">
                    {c.fork && <span className="tag">fork</span>}
                    {c.mirror && <span className="tag">mirror</span>}
                    {c.archived && <span className="tag">archived</span>}
                    {c.private && <span className="tag">private</span>}
                    {c.default_branch && <span className="tag mono">{c.default_branch}</span>}
                  </span>
                  {c.description && <div className="sub">{c.description}</div>}
                </li>
              ))}
              {r.local.map((l) => (
                <li key={l.path}>
                  <span className="forge forge-local">Local</span> <span className="mono small">{l.path}</span>
                </li>
              ))}
            </ul>
            {r.copies_agree && <p className={`note ${r.copies_agree.state === "up-to-date" ? "" : "warn"}`}>{copiesText(r.copies_agree)}</p>}
          </Section>

          <Section title="Upstream">
            {r.upstream ? (
              <div className="kv">
                <span>Repository</span>
                {r.upstream.ref ? (
                  <RefLink refName={r.upstream.ref} href={refUrl(r.upstream.ref, forges)} />
                ) : (
                  <span className="mono small ellipsis">{r.upstream.url}</span>
                )}
                <span>Found from</span>
                <span>
                  {r.upstream.source === "fork"
                    ? "the forge's fork parent"
                    : r.upstream.source === "local"
                      ? `the local clone's ${r.upstream.remote ?? "upstream"} remote`
                      : "the mirror's source"}
                </span>
                {r.upstream.branch && (
                  <>
                    <span>Default branch</span>
                    <span className="mono">{r.upstream.branch}</span>
                  </>
                )}
              </div>
            ) : (
              <p className="muted">No upstream: this is your own project.</p>
            )}
          </Section>

          {r.pairs.length > 0 && (
            <Section title="Branches" aside={<span className="muted small">{plural(r.pairs.length, "branch", "branches")} compared</span>}>
              <table className="mini">
                <thead>
                  <tr>
                    <th>Your branch</th>
                    <th>Upstream</th>
                    <th>State</th>
                    <th className="num">Behind</th>
                    <th className="num">Ahead</th>
                  </tr>
                </thead>
                <tbody>
                  {r.pairs.map((p) => (
                    <tr key={p.fork_branch + p.upstream_branch}>
                      <td className="mono">{p.fork_branch}</td>
                      <td className="mono soft">{p.upstream_branch}</td>
                      <td>
                        <span className={`chip tone-${PAIR_TONE[p.state] ?? "muted"}`} title={p.detail || `compared via ${p.via}`}>
                          {p.state}
                        </span>
                      </td>
                      <td className="num">{p.behind || ""}</td>
                      <td className="num">{p.ahead || ""}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {r.pairs.some((p) => p.detail) && (
                <ul className="details">
                  {r.pairs
                    .filter((p) => p.detail)
                    .map((p) => (
                      <li key={p.fork_branch}>
                        <span className="mono">{p.fork_branch}</span>: {p.detail}
                      </li>
                    ))}
                </ul>
              )}
              {r.own_branches.length > 0 && (
                <p className="note">
                  Your own branches (not upstream): {r.own_branches.slice(0, 20).map((b) => (
                    <span key={b} className="tag mono">
                      {b}
                    </span>
                  ))}
                  {r.own_branches.length > 20 && <span className="muted"> and {r.own_branches.length - 20} more</span>}
                </p>
              )}
            </Section>
          )}

          {r.mirrors.length > 0 && (
            <Section title="Mirrors">
              <ul className="list">
                {r.mirrors.map((m) => (
                  <li key={m.holder + m.other + m.kind}>
                    <span className="tag">{m.kind}</span> <RefLink refName={m.holder} href={refUrl(m.holder, forges)} />
                    <span className="muted small">{m.kind === "pull" ? " pulls from " : " pushes to "}</span>
                    <span className="mono small">{m.other}</span>
                    <div className="sub">
                      Last ran {relTime(m.last_update)}
                      {m.interval && ` · every ${m.interval.replace(/0m0s$/, "").replace(/h$/, " h")}`}
                      {m.last_error && <span className="tone-bad-text"> · failed: {m.last_error}</span>}
                    </div>
                  </li>
                ))}
              </ul>
              {r.mirror_notes.map((n, i) => (
                <p key={i} className="note warn">
                  {n}
                </p>
              ))}
            </Section>
          )}

          <Section title="Planned">
            {r.actions.length ? (
              <ul className="actions">
                {r.actions.map((a, i) => (
                  <li key={i} className={a.result ? (a.result.ok ? "done" : "failed") : ""}>
                    <span className="tag">{a.action}</span> {a.detail}
                    {a.sha && <span className="mono muted small"> → {shortSha(a.sha)}</span>}
                    {a.result && <div className="sub">{a.result.detail}</div>}
                  </li>
                ))}
              </ul>
            ) : (
              <p className="muted">{r.needs === "ok" ? "Nothing to do." : "Nothing Upstream Manager can do safely on its own."}</p>
            )}
          </Section>
        </div>

        <footer className="drawer-foot">
          <span className="muted small">Fast-forward only. Nothing is merged, deleted or force-pushed.</span>
          <button className="btn" disabled={!canSync} onClick={() => onSync(r.key)}>
            Sync this repo…
          </button>
        </footer>
      </aside>
    </div>
  );
}
