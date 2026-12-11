import { useCallback, useEffect, useMemo, useState } from "react";
import { basePath, fetchInventory } from "./api";
import { NEEDS_HELP, NEEDS_LABEL, NEEDS_ORDER, NEEDS_TONE, plural, relTime } from "./format";
import type { Inventory, Needs } from "./types";
import { RepoDrawer } from "./components/RepoDrawer";
import { actionable, RepoTable, sortRepos, type Sort, type SortKey } from "./components/RepoTable";
import { SyncDialog } from "./components/SyncDialog";
import { forgeLabel, Spinner } from "./components/ui";

type Filter = Needs | "all" | "attention-any";

// the main app's sections, in its order (app.py TEMPLATE)
const NAV: [string, string][] = [
  ["repos", "Repos"],
  ["work", "Work"],
  ["chats", "Chats"],
  ["references", "References"],
  ["overseer", "Overseer"],
  ["workflows", "Workflows"],
  ["requests", "Requests"],
  ["settings", "Settings"],
];

function useNow(ms: number) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}

function readUrl() {
  const q = new URLSearchParams(location.search);
  return { filter: (q.get("needs") as Filter) || "all", query: q.get("q") || "", forge: q.get("forge") || "", open: q.get("repo") };
}

export default function App() {
  const init = readUrl();
  const [inv, setInv] = useState<Inventory | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [filter, setFilter] = useState<Filter>(init.filter);
  const [query, setQuery] = useState(init.query);
  const [forge, setForge] = useState(init.forge);
  const [sort, setSort] = useState<Sort>({ key: "needs", dir: 1 });
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [openKey, setOpenKey] = useState<string | null>(init.open);
  const [syncKeys, setSyncKeys] = useState<string[] | null>(null);
  const now = useNow(30_000);

  const load = useCallback(async (refresh: boolean) => {
    setLoading(true);
    setError(null);
    try {
      setInv(await fetchInventory(refresh));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load(false);
  }, [load]);

  // keep filters and the open repo in the address bar, so a view can be shared or reloaded
  useEffect(() => {
    const q = new URLSearchParams();
    if (filter !== "all") q.set("needs", filter);
    if (query) q.set("q", query);
    if (forge) q.set("forge", forge);
    if (openKey) q.set("repo", openKey);
    const s = q.toString();
    history.replaceState(null, "", location.pathname + (s ? `?${s}` : ""));
  }, [filter, query, forge, openKey]);

  const statuses = inv?.statuses ?? [];
  const counts = useMemo(() => {
    const c = Object.fromEntries(NEEDS_ORDER.map((n) => [n, 0])) as Record<Needs, number>;
    for (const s of statuses) c[s.needs]++;
    return c;
  }, [statuses]);

  const rows = useMemo(() => {
    const q = query.trim().toLowerCase();
    const list = statuses.filter(
      (s) =>
        (filter === "all" || (filter === "attention-any" ? s.needs !== "ok" : s.needs === filter)) &&
        (!forge || s.where.includes(forge)) &&
        (!q ||
          s.name.toLowerCase().includes(q) ||
          s.copies.some((c) => c.ref.toLowerCase().includes(q)) ||
          (s.upstream?.ref ?? s.upstream?.url ?? "").toLowerCase().includes(q)),
    );
    return sortRepos(list, sort);
  }, [statuses, filter, forge, query, sort]);

  const syncable = statuses.filter(actionable);
  const pickedRepos = syncable.filter((s) => selected.has(s.key));
  const openRepo = statuses.find((s) => s.key === openKey) ?? null;
  const syncRepos = syncKeys ? statuses.filter((s) => syncKeys.includes(s.key)) : null;

  const onSort = (key: SortKey) => setSort((s) => ({ key, dir: s.key === key ? ((-s.dir) as 1 | -1) : 1 }));
  const toggle = (key: string) =>
    setSelected((s) => {
      const n = new Set(s);
      n.has(key) ? n.delete(key) : n.add(key);
      return n;
    });
  const toggleAll = (keys: string[], on: boolean) =>
    setSelected((s) => {
      const n = new Set(s);
      keys.forEach((k) => (on ? n.add(k) : n.delete(k)));
      return n;
    });

  const onSyncClosed = (changed: boolean) => {
    setSyncKeys(null);
    if (changed) {
      setSelected(new Set());
      load(true);
    }
  };

  const tiles: { id: Filter; label: string; value: number; tone: string; help: string }[] = [
    { id: "all", label: "Repositories", value: statuses.length, tone: "", help: "Every repo on every forge, one row per project" },
    ...NEEDS_ORDER.filter((n) => n !== "ok" && (counts[n] > 0 || n === "behind" || n === "diverged")).map((n) => ({
      id: n as Filter,
      label: NEEDS_LABEL[n],
      value: counts[n],
      tone: NEEDS_TONE[n],
      help: NEEDS_HELP[n],
    })),
    { id: "ok", label: NEEDS_LABEL.ok, value: counts.ok, tone: "good", help: NEEDS_HELP.ok },
  ];

  const base = basePath();

  return (
    <div className="app">
      <header className="topbar">
        <a className="brand" href={`${base}/repos`}>
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="#9fb4ff" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <circle cx="6" cy="6" r="2.5" />
            <circle cx="6" cy="18" r="2.5" />
            <circle cx="18" cy="9" r="2.5" />
            <path d="M6 8.5v7" />
            <path d="M18 11.5c0 3.5-4 3.5-9.5 5" />
          </svg>
          Upstream Manager
        </a>
        <nav className="mainnav" aria-label="Main">
          {NAV.map(([path, label]) => (
            <a key={path} href={`${base}/${path}`}>
              {label}
            </a>
          ))}
          <a className="on" aria-current="page" href={`${base}/inventory`}>
            Forks &amp; mirrors
          </a>
        </nav>
        <div className="spacer" />
        {inv && (
          <div className="forges" aria-label="Forges">
            {inv.forges.map((f) => (
              <span key={f.id} className="forge-status" title={f.url}>
                <i className="ok" aria-hidden />
                {forgeLabel(f.id)}
              </span>
            ))}
          </div>
        )}
      </header>

      <main className="page">
        <div className="page-head">
          <div>
            <h1>Forks &amp; mirrors</h1>
            <p className="muted">
              Every repository on your forges, where its copies live, and how far each fork is from upstream.
            </p>
          </div>
          <div className="head-actions">
            <span className="muted small" aria-live="polite">
              {loading ? <Spinner label={inv ? "Checking again…" : "Checking every repo…"} /> : inv?.built_at ? `Checked ${relTime(inv.built_at, now)}` : ""}
            </span>
            <button className="btn ghost" onClick={() => load(true)} disabled={loading}>
              Check again
            </button>
            <button
              className="btn"
              disabled={loading || !(pickedRepos.length || syncable.length)}
              onClick={() => setSyncKeys((pickedRepos.length ? pickedRepos : syncable).map((s) => s.key))}
            >
              {pickedRepos.length ? `Sync ${plural(pickedRepos.length, "selected repo")}…` : `Sync ${plural(syncable.length, "repo")}…`}
            </button>
          </div>
        </div>

        {error && (
          <div className="callout bad" role="alert">
            <b>Couldn't load the repos</b>
            <p>{error}</p>
            <button className="btn small" onClick={() => load(false)}>
              Try again
            </button>
          </div>
        )}
        {inv && inv.errors.length > 0 && (
          <div className="callout warn">
            <b>Some forges didn't answer</b>
            <ul>
              {inv.errors.map((e, i) => (
                <li key={i}>{e}</li>
              ))}
            </ul>
          </div>
        )}

        {!inv && loading ? (
          <div className="skeleton" aria-hidden>
            <div className="tiles">{Array.from({ length: 5 }, (_, i) => <div key={i} className="tile shimmer" />)}</div>
            {Array.from({ length: 8 }, (_, i) => (
              <div key={i} className="line shimmer" />
            ))}
          </div>
        ) : inv ? (
          <>
            <div className="tiles" role="group" aria-label="Filter by status">
              {tiles.map((t) => (
                <button
                  key={t.id}
                  className={`tile ${t.tone ? `tone-${t.tone}` : ""} ${filter === t.id ? "on" : ""}`}
                  aria-pressed={filter === t.id}
                  title={t.help}
                  onClick={() => setFilter(filter === t.id && t.id !== "all" ? "all" : t.id)}
                >
                  <span className="tile-label">{t.label}</span>
                  <b>{t.value}</b>
                </button>
              ))}
            </div>

            <div className="toolbar">
              <input
                type="search"
                className="search"
                placeholder="Search repos, owners, upstreams…"
                aria-label="Search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
              <select aria-label="Forge" value={forge} onChange={(e) => setForge(e.target.value)}>
                <option value="">All forges</option>
                {inv.forges.map((f) => (
                  <option key={f.id} value={f.id}>
                    {forgeLabel(f.id)}
                  </option>
                ))}
              </select>
              <button
                className={`btn ghost small ${filter === "attention-any" ? "on" : ""}`}
                aria-pressed={filter === "attention-any"}
                onClick={() => setFilter(filter === "attention-any" ? "all" : "attention-any")}
              >
                Needs something
              </button>
              <div className="spacer" />
              <span className="muted small">
                {rows.length === statuses.length ? plural(rows.length, "repo") : `${rows.length} of ${statuses.length}`}
                {inv.seconds ? ` · checked in ${inv.seconds}s` : ""}
              </span>
            </div>

            {rows.length ? (
              <RepoTable
                rows={rows}
                forges={inv.forges}
                sort={sort}
                onSort={onSort}
                selected={selected}
                onToggle={toggle}
                onToggleAll={toggleAll}
                onOpen={setOpenKey}
                openKey={openKey}
              />
            ) : (
              <div className="empty">
                <b>No repos match</b>
                <p className="muted">Try another filter or search.</p>
                <button
                  className="btn ghost small"
                  onClick={() => {
                    setFilter("all");
                    setQuery("");
                    setForge("");
                  }}
                >
                  Clear filters
                </button>
              </div>
            )}
          </>
        ) : null}
      </main>

      {pickedRepos.length > 0 && !syncKeys && (
        <div className="selection-bar" role="region" aria-label="Selection">
          <span>{plural(pickedRepos.length, "repo")} selected</span>
          <button className="btn ghost small" onClick={() => setSelected(new Set())}>
            Clear
          </button>
          <button className="btn small" onClick={() => setSyncKeys(pickedRepos.map((s) => s.key))}>
            Review sync…
          </button>
        </div>
      )}

      <RepoDrawer
        repo={syncKeys ? null : openRepo}
        forges={inv?.forges ?? []}
        onClose={() => setOpenKey(null)}
        canSync={!!openRepo && actionable(openRepo)}
        onSync={(key) => setSyncKeys([key])}
      />
      <SyncDialog repos={syncRepos} onClose={onSyncClosed} />
    </div>
  );
}
