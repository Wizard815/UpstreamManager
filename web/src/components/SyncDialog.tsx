import { useState } from "react";
import { syncRepos } from "../api";
import { plural, shortSha } from "../format";
import { SAFE_ACTIONS, type Inventory, type RepoStatus } from "../types";
import { Spinner, useOverlay } from "./ui";

type Stage = { kind: "review" } | { kind: "running" } | { kind: "done"; result: Inventory } | { kind: "failed"; error: string };

interface Props {
  repos: RepoStatus[] | null;    // null: closed
  onClose: (changed: boolean) => void;
}

export function SyncDialog({ repos, onClose }: Props) {
  const [stage, setStage] = useState<Stage>({ kind: "review" });
  const busy = stage.kind === "running";
  const close = () => {
    if (busy) return;
    const changed = stage.kind === "done";
    setStage({ kind: "review" });
    onClose(changed);
  };
  const ref = useOverlay(!!repos, close);
  if (!repos) return null;

  const actions = repos.flatMap((r) => r.actions.filter((a) => SAFE_ACTIONS.has(a.action)).map((a) => ({ repo: r.name, ...a })));
  const ff = actions.filter((a) => a.action === "fast-forward").length;
  // a fork that moves has its pull mirrors run straight after, so they don't wait for their interval
  const followMirrors = repos.flatMap((r) =>
    r.actions.some((a) => a.action === "fast-forward")
      ? r.mirrors.filter((m) => m.kind === "pull" && r.actions.some((a) => a.target === m.other)).map((m) => m.holder)
      : [],
  );
  const mir = actions.length - ff;

  const apply = async () => {
    setStage({ kind: "running" });
    try {
      const result = await syncRepos(true, repos.map((r) => r.key));
      setStage({ kind: "done", result });
    } catch (e) {
      setStage({ kind: "failed", error: e instanceof Error ? e.message : String(e) });
    }
  };

  const applied = stage.kind === "done" ? stage.result.applied : [];
  const okCount = applied.filter((a) => a.result?.ok).length;

  return (
    <div className="overlay center" onMouseDown={(e) => e.target === e.currentTarget && close()}>
      <div className="modal" role="dialog" aria-modal="true" aria-labelledby="sync-title" tabIndex={-1} ref={ref}>
        <header className="modal-head">
          <h2 id="sync-title">
            {stage.kind === "done" ? "Sync finished" : `Sync ${plural(repos.length, "repo")}`}
          </h2>
          <button className="icon-btn" aria-label="Close" onClick={close} disabled={busy}>
            ✕
          </button>
        </header>

        <div className="modal-body">
          {stage.kind === "review" || stage.kind === "running" ? (
            <>
              <p className="lead">
                {[ff && `Fast-forward ${plural(ff, "branch", "branches")}`, mir && `run ${plural(mir, "mirror")}`].filter(Boolean).join(" and ")}.
                Each branch moves only if it has no commits of its own; nothing is merged, deleted or force-pushed.
              </p>
              {followMirrors.length > 0 && (
                <p className="note">
                  Afterwards the {plural(followMirrors.length, "mirror")} copying these forks will run too:{" "}
                  {followMirrors.map((m) => (
                    <span key={m} className="tag mono">
                      {m}
                    </span>
                  ))}
                </p>
              )}
              <ul className="plan">
                {actions.map((a, i) => (
                  <li key={i}>
                    <span className={`tag ${a.action === "fast-forward" ? "tone-warn" : "tone-info"}`}>{a.action}</span>
                    <div>
                      <b>{a.repo}</b>
                      <div className="sub">
                        {a.detail}
                        {a.sha && <span className="mono"> ({shortSha(a.sha)})</span>}
                      </div>
                    </div>
                  </li>
                ))}
              </ul>
            </>
          ) : stage.kind === "failed" ? (
            <div className="callout bad">
              <b>The sync didn't run</b>
              <p>{stage.error}</p>
            </div>
          ) : (
            <>
              <p className={`lead ${okCount === applied.length ? "tone-good-text" : "tone-warn-text"}`}>
                {okCount} of {plural(applied.length, "action")} done.
              </p>
              <ul className="plan">
                {applied.map((a, i) => (
                  <li key={i} className={a.result?.ok ? "done" : "failed"}>
                    <span className={`tag ${a.result?.ok ? "tone-good" : "tone-bad"}`}>{a.result?.ok ? "done" : "not done"}</span>
                    <div>
                      <b>{a.repo}</b>
                      <div className="sub">{a.detail}</div>
                      <div className="sub">{a.result?.detail}</div>
                    </div>
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>

        <footer className="modal-foot">
          {stage.kind === "done" || stage.kind === "failed" ? (
            <button className="btn" onClick={close}>
              Done
            </button>
          ) : (
            <>
              <button className="btn ghost" onClick={close} disabled={busy}>
                Cancel
              </button>
              <button className="btn" onClick={apply} disabled={busy || !actions.length}>
                {busy ? <Spinner label="Syncing…" /> : `Apply ${plural(actions.length, "action")}`}
              </button>
            </>
          )}
        </footer>
      </div>
    </div>
  );
}
