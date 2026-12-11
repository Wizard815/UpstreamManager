"""Per-repo status, and keeping forks level with their upstreams on the forge itself.

For each inventory record this works out:

  * branch pairs: the fork's default branch against the upstream's default branch,
    plus every fork branch whose name the upstream also has (fork-sync branches),
    plus pairs set by hand (settings "sync_pairs": {"github:me/llama.cpp": {"gfx906": "master"}});
  * for each pair: up-to-date / behind / ahead / diverged / missing, compared through
    the forge's API when both sides are on one forge, else in the local git cache;
  * for mirrors: whether the two copies agree, when the mirror last ran, its last error;
  * for copies on two forges that aren't mirrored: whether they agree at all.

and the action it would take. **Planning is the default and touches nothing.**
`apply()` carries out only two kinds of action:

  fast-forward   a fork branch that is behind and has nothing of its own; the forge
                 moves it (GitHub ref update with force=false, Forgejo merge-upstream
                 with ff_only) or, where the forge can't, a git push that is never forced
  mirror-sync    ask the forge to run a mirror it already has

Diverged branches are reported, never merged; nothing is ever deleted or force-pushed.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import forges as forges_mod
from . import gitops
from .forges import ActionResult, Compare, Forge, ForgeAPIError, RepoInfo, RepoRef, gitcache
from .inventory import Record

FF, MIRROR = "fast-forward", "mirror-sync"
SAFE_ACTIONS = {FF, MIRROR}


@dataclass
class Pair:
    fork_branch: str
    upstream_branch: str
    state: str = "unknown"            # up-to-date, behind, ahead, diverged, missing, error
    ahead: int = 0
    behind: int = 0
    fork_sha: str | None = None
    upstream_sha: str | None = None
    via: str = ""
    detail: str = ""
    action: str = "none"              # fast-forward, needs-merge, none


@dataclass
class Status:
    record: Record
    pairs: list[Pair] = field(default_factory=list)
    own_branches: list[str] = field(default_factory=list)   # fork branches upstream doesn't have
    copies_agree: dict[str, Any] | None = None            # for copies on two forges
    mirror_notes: list[str] = field(default_factory=list)
    actions: list[dict] = field(default_factory=list)     # planned; with "result" after apply
    errors: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        if self.errors and not self.pairs:
            return "error"
        counts: dict[str, int] = {}
        for p in self.pairs:
            counts[p.state] = counts.get(p.state, 0) + 1
        order = ("diverged", "behind", "missing", "error", "ahead", "up-to-date")
        return ", ".join(f"{counts[s]} {s}" for s in order if counts.get(s)) or "-"

    @property
    def needs(self) -> str:
        """The one word the report sorts and filters by."""
        states = {p.state for p in self.pairs}
        if self.errors or "error" in states:
            return "errors"
        if "diverged" in states:
            return "diverged"
        if "behind" in states or any(a["action"] == MIRROR for a in self.actions):
            return "behind"
        if self.copies_agree and self.copies_agree.get("state") not in (None, "up-to-date"):
            return "differs"
        if "missing" in states or self.mirror_notes:
            return "attention"
        return "ok"

    def to_dict(self) -> dict[str, Any]:
        return {**self.record.to_dict(), "summary": self.summary, "needs": self.needs,
                "pairs": [p.__dict__ for p in self.pairs], "own_branches": self.own_branches,
                "copies_agree": self.copies_agree, "mirror_notes": self.mirror_notes,
                "actions": self.actions, "errors": self.record.errors + self.errors}


# ------------------------------------------------------------------ branch lists
def _branches(forge: Forge | None, ref: RepoRef | None, url: str, env: dict | None) -> dict[str, str]:
    """{branch: sha} through the API, or `git ls-remote --heads` for a URL on no configured forge."""
    if forge and ref:
        return {b.name: b.sha for b in forge.list_branches(ref.owner, ref.name)}
    res = gitops._run(["git", "ls-remote", "--heads", url], timeout=120, extra_env=env)
    if res.returncode != 0:
        raise ForgeAPIError(f"can't list branches of {url}: {(res.stderr or '').strip()[-200:]}")
    out = {}
    for line in res.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if name.startswith("refs/heads/"):
            out[name[len("refs/heads/"):]] = sha
    return out


def _default_branch(url: str, env: dict | None) -> str | None:
    res = gitops._run(["git", "ls-remote", "--symref", url, "HEAD"], timeout=120, extra_env=env)
    for line in res.stdout.splitlines():
        if line.startswith("ref:"):
            return line.split()[1].removeprefix("refs/heads/")
    return None


def _env(forges: list[Forge], ref: RepoRef | None) -> dict | None:
    f = forges_mod.by_id(ref.forge, forges) if ref else None
    return f.git_auth_env() if f else None


def _compare(forges: list[Forge], key: str, up_ref: RepoRef | None, up_url: str, up_branch: str,
             fork: RepoInfo, fork_branch: str) -> Compare | str:
    fork_forge = forges_mod.by_id(fork.ref.forge, forges)
    if up_ref and fork_forge and up_ref.forge == fork.ref.forge:
        try:
            c = fork_forge.compare(up_ref, up_branch, fork.ref, fork_branch)
            if c is not None:
                return c
        except ForgeAPIError as e:
            # 404/422: the API can't relate the two; 5xx: GitHub gives up on very large diffs. The git cache can.
            if not (e.status in (404, 422) or (e.status or 0) >= 500):
                return str(e)
    fork_url = fork.clone_url or (fork_forge.clone_url(fork.ref) if fork_forge else "")
    return gitcache.compare(key, up_url, up_branch, fork_url, fork_branch,
                            base_env=_env(forges, up_ref), head_env=_env(forges, fork.ref))


def _age_hours(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        t = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.year < 2000:          # Forgejo's zero time: never ran
        return None
    return (datetime.now(timezone.utc) - t).total_seconds() / 3600


def _interval_hours(interval: str | None) -> float:
    """'8h0m0s' / '8h' / '30m' -> hours (default 8)."""
    if not interval:
        return 8.0
    total, num = 0.0, ""
    for ch in interval:
        if ch.isdigit() or ch == ".":
            num += ch
        elif num:
            total += float(num) * {"h": 1, "m": 1 / 60, "s": 1 / 3600}.get(ch, 0)
            num = ""
    return total or 8.0


# ------------------------------------------------------------------ status of one record
def status(rec: Record, forges: list[Forge] | None = None, pairs_override: dict | None = None,
           branches: str = "shared") -> Status:
    """Everything the report shows for one record, and the actions it would take. Read-only.

    branches: "default" compares only the default branches; "shared" (default) also every fork
    branch the upstream has too."""
    forges = forges if forges is not None else forges_mod.configured()
    st = Status(rec)
    try:
        _fork_pairs(st, forges, pairs_override or {}, branches)
        _copies(st, forges)
        _mirrors(st, forges)
    except ForgeAPIError as e:
        st.errors.append(str(e))
    except Exception as e:  # one repo must never stop the report
        st.errors.append(f"{type(e).__name__}: {e}")
    return st


def _fork_pairs(st: Status, forges: list[Forge], overrides: dict, mode: str) -> None:
    rec, up, fork = st.record, st.record.upstream, st.record.fork_copy
    if not up or not fork or up.source == "mirror":
        return
    if fork.empty:
        st.errors.append(f"{fork.ref} is empty")
        return
    fork_forge = forges_mod.by_id(fork.ref.forge, forges)
    up_forge = forges_mod.by_id(up.ref.forge, forges) if up.ref else None
    up_env = _env(forges, up.ref)
    fork_b = _branches(fork_forge, fork.ref, fork.clone_url or "", None)
    try:
        up_b = _branches(up_forge, up.ref, up.url, up_env)
    except ForgeAPIError as e:
        if e.status == 404:
            st.errors.append(f"upstream {up.ref or up.url} is gone or private")
            return
        raise
    up_default = up.branch
    if not up_default and up_forge and up.ref:
        parent = up_forge.get_repo(up.ref.owner, up.ref.name)
        up_default = parent.default_branch if parent else None
    if not up_default:
        up_default = _default_branch(up.url, up_env) or ("main" if "main" in up_b else "master" if "master" in up_b else None)
    pairs: dict[str, str] = {}
    if fork.default_branch and up_default:
        pairs[fork.default_branch] = up_default
    if mode == "shared":
        for b in fork_b:
            if b in up_b and b not in pairs:
                pairs[b] = b
    for fb, ub in (overrides.get(str(fork.ref)) or {}).items():
        pairs[fb] = ub
    st.own_branches = sorted(b for b in fork_b if b not in pairs and b not in up_b)

    def one(item: tuple[str, str]) -> Pair:
        fb, ub = item
        p = Pair(fb, ub, fork_sha=fork_b.get(fb), upstream_sha=up_b.get(ub))
        if fb not in fork_b:
            p.state, p.detail = "missing", f"fork has no branch {fb}"
            return p
        if ub not in up_b:
            p.state, p.detail = "missing", f"upstream has no branch {ub}"
            return p
        if p.fork_sha and p.fork_sha == p.upstream_sha:
            p.state, p.via = "up-to-date", "sha"
            return p
        c = _compare(forges, f"{rec.key}", up.ref, up.url, ub, fork, fb)
        if isinstance(c, str):
            p.state, p.detail = "error", c
            return p
        p.ahead, p.behind, p.via, p.state = c.ahead, c.behind, c.via, c.state
        if p.state == "behind":
            p.action = FF
        elif p.state == "diverged":
            p.action = "needs-merge"
            p.detail = f"{c.ahead} commit(s) of yours, {c.behind} upstream: merge in a workspace, then push"
        return p

    with ThreadPoolExecutor(max_workers=4) as pool:
        st.pairs = list(pool.map(one, sorted(pairs.items(), key=lambda kv: (kv[0] != fork.default_branch, kv[0]))))
    for p in st.pairs:
        if p.action == FF and not fork.archived:
            st.actions.append({"action": FF, "target": str(fork.ref), "branch": p.fork_branch,
                               "upstream_branch": p.upstream_branch, "sha": p.upstream_sha,
                               "detail": f"fast-forward {fork.ref}:{p.fork_branch} by {p.behind} commit(s) "
                                         f"to {up.ref or up.url}:{p.upstream_branch}"})
        elif p.action == FF:
            p.detail = "archived: read-only, not synced"


def _copies(st: Status, forges: list[Forge]) -> None:
    """For copies on two forges: do their default branches agree?"""
    copies = [c for c in st.record.copies if not c.empty]
    if len(copies) < 2:
        return
    a, b = copies[0], copies[1]
    branch_a, branch_b = a.default_branch, b.default_branch
    if not branch_a or not branch_b:
        return
    fa, fb = forges_mod.by_id(a.ref.forge, forges), forges_mod.by_id(b.ref.forge, forges)
    try:
        sha_a = fa.branch_sha(a.ref, branch_a) if fa else None
        sha_b = fb.branch_sha(b.ref, branch_b) if fb else None
    except ForgeAPIError:
        sha_a = sha_b = None
    if sha_a and sha_a == sha_b:
        st.copies_agree = {"a": f"{a.ref}:{branch_a}", "b": f"{b.ref}:{branch_b}", "state": "up-to-date",
                           "a_has": 0, "b_has": 0}
        return
    c = gitcache.compare(f"{st.record.key}-copies", a.clone_url or fa.clone_url(a.ref), branch_a,
                         b.clone_url or fb.clone_url(b.ref), branch_b,
                         base_env=fa.git_auth_env() if fa else None, head_env=fb.git_auth_env() if fb else None)
    if isinstance(c, str):
        st.copies_agree = {"a": str(a.ref), "b": str(b.ref), "state": "error", "detail": c}
        return
    state = c.state if c.merge_base else "unrelated"
    st.copies_agree = {"a": f"{a.ref}:{branch_a}", "b": f"{b.ref}:{branch_b}", "state": state,
                       "a_has": c.behind, "b_has": c.ahead}
    if state == "unrelated":
        st.record.links.append("histories share no commit: these are different projects with one name")


def _mirrors(st: Status, forges: list[Forge]) -> None:
    for m in st.record.mirrors:
        if m.last_error:
            st.mirror_notes.append(f"{m.kind} mirror on {m.holder} failed: {m.last_error[:160]}")
        age = _age_hours(m.last_update)
        limit = 2 * _interval_hours(m.interval) + 1
        stale = age is None or age > limit
        lagging = bool(st.copies_agree and st.copies_agree.get("state") in ("behind", "ahead", "diverged"))
        if m.kind == "pull" and (stale or lagging):
            when = "never ran" if age is None else f"last ran {age:.0f}h ago"
            st.mirror_notes.append(f"pull mirror on {m.holder}: {when}" + ("; the copies differ" if lagging else ""))
            st.actions.append({"action": MIRROR, "target": str(m.holder), "detail": f"run the pull mirror on {m.holder}"})
        elif m.kind == "push" and (lagging or m.last_error):
            st.actions.append({"action": MIRROR, "target": str(m.holder), "detail": f"run the push mirror on {m.holder}"})


# ------------------------------------------------------------------ all records
def report(records: list[Record], forges: list[Forge] | None = None, pairs_override: dict | None = None,
           branches: str = "shared", workers: int = 6) -> list[Status]:
    forges = forges if forges is not None else forges_mod.configured()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda r: status(r, forges, pairs_override, branches), records))


# ------------------------------------------------------------------ apply
def apply(statuses: list[Status], forges: list[Forge] | None = None) -> list[dict]:
    """Carry out the planned fast-forwards and mirror syncs. Returns every action with its result."""
    forges = forges if forges is not None else forges_mod.configured()
    done: list[dict] = []
    for st in statuses:
        synced_forges: set[str] = set()
        for a in st.actions:
            if a["action"] not in SAFE_ACTIONS:
                continue
            try:
                res = _apply_ff(st, a, forges) if a["action"] == FF else _apply_mirror(a, forges)
            except ForgeAPIError as e:
                res = ActionResult(False, "error", str(e))
            a["result"] = res.__dict__
            done.append({"repo": st.record.name, **a})
            if res.ok and a["action"] == FF:
                synced_forges.add(a["target"])
        # a fork on GitHub just moved: let Forgejo pull mirrors of it catch up now, not in 8 hours
        for m in st.record.mirrors:
            if m.kind == "pull" and m.other in synced_forges and \
                    not any(x["action"] == MIRROR and x["target"] == str(m.holder) for x in st.actions):
                try:
                    res = _apply_mirror({"target": str(m.holder)}, forges)
                except ForgeAPIError as e:
                    res = ActionResult(False, "error", str(e))
                done.append({"repo": st.record.name, "action": MIRROR, "target": str(m.holder),
                             "detail": "after the fast-forward", "result": res.__dict__})
    return done


def _forge_and_ref(target: str, forges: list[Forge]) -> tuple[Forge, RepoRef]:
    fid, _, full = target.partition(":")
    owner, _, name = full.partition("/")
    f = forges_mod.by_id(fid, forges)
    if not f:
        raise ForgeAPIError(f"forge {fid} isn't configured")
    return f, RepoRef(fid, owner, name)


def _apply_mirror(a: dict, forges: list[Forge]) -> ActionResult:
    f, ref = _forge_and_ref(a["target"], forges)
    return f.mirror_sync(ref)


def _apply_ff(st: Status, a: dict, forges: list[Forge]) -> ActionResult:
    f, ref = _forge_and_ref(a["target"], forges)
    up, fork = st.record.upstream, st.record.fork_copy
    branch, ub, sha = a["branch"], a["upstream_branch"], a.get("sha")
    # the forge's own way works only against the fork parent it knows (and Forgejo's only for one branch name)
    is_parent = bool(up and up.source == "fork" and up.ref and up.ref.forge == ref.forge)
    if is_parent and sha and (f.kind == "github" or branch == ub):
        res = f.fast_forward(ref, branch, sha)
        if res.action != "unsupported":
            return res
    # the git route: push the upstream commit onto the fork branch, never forced
    return gitcache.push_fast_forward(
        f"{st.record.key}", up.url, ub, fork.clone_url or f.clone_url(ref), branch,
        source_env=_env(forges, up.ref), target_env=f.git_auth_env(), expect_sha=sha)


# ------------------------------------------------------------------ text report
def _copies_text(c: dict) -> str:
    """One line on how two copies of a repo compare, e.g. 'forgejo:me/x:main has 1 commit codeberg:me/x:main lacks'."""
    a, b, state = c.get("a"), c.get("b"), c.get("state")
    if state == "error":
        return f"{a} vs {b}: couldn't compare ({c.get('detail')})"
    if state == "up-to-date":
        return f"{a} and {b} are the same"
    if state == "unrelated":
        return f"{a} and {b} share no history"
    parts = [f"{x} has {n} commit(s) {y} lacks" for x, y, n in ((a, b, c.get("a_has")), (b, a, c.get("b_has"))) if n]
    return "; ".join(parts) or f"{a} vs {b}: {state}"


def render(statuses: list[Status], verbose: bool = False) -> str:
    rows = [("REPO", "WHERE", "UPSTREAM", "BRANCHES", "NEEDS", "PLANNED")]
    for st in statuses:
        rec = st.record
        up = rec.upstream
        up_s = "" if not up else (str(up.ref.full_name) if up.ref else up.url) + ("" if up.source == "fork" else f" ({up.source})")
        rows.append((rec.name, rec.relation, up_s or "-", st.summary, st.needs,
                     ", ".join(sorted({a["action"] for a in st.actions})) or "-"))
    widths = [min(max(len(r[i]) for r in rows), cap) for i, cap in enumerate((32, 34, 36, 34, 9, 28))]
    lines = []
    for r in rows:
        lines.append("  ".join(cell[:w].ljust(w) for cell, w in zip(r, widths)).rstrip())
    if verbose:
        for st in statuses:
            if st.needs == "ok" and not st.errors:
                continue
            lines.append("")
            lines.append(f"## {st.record.name}  [{st.record.relation}]")
            for c in st.record.copies:
                flags = [x for x, on in (("fork", c.fork), ("mirror", c.mirror), ("archived", c.archived),
                                         ("private", c.private)) if on]
                lines.append(f"   copy  {c.ref}" + (f"  ({', '.join(flags)})" if flags else ""))
            for lc in st.record.local:
                lines.append(f"   local {lc['path']}")
            for p in st.pairs:
                if p.state != "up-to-date":
                    lines.append(f"   {p.fork_branch} <- {p.upstream_branch}: {p.state}"
                                 + (f" (+{p.ahead} / -{p.behind})" if p.ahead or p.behind else "")
                                 + (f"  {p.detail}" if p.detail else ""))
            if st.own_branches:
                lines.append(f"   your own branches: {', '.join(st.own_branches[:12])}"
                             + (" ..." if len(st.own_branches) > 12 else ""))
            if st.copies_agree:
                lines.append(f"   copies: {_copies_text(st.copies_agree)}")
            for n in st.mirror_notes:
                lines.append(f"   mirror: {n}")
            for a in st.actions:
                res = a.get("result")
                lines.append(f"   {'did' if res and res['ok'] else 'plan'}: {a['detail']}"
                             + (f" -> {res['action']}: {res['detail']}" if res else ""))
            for e in st.record.errors + st.errors:
                lines.append(f"   error: {e}")
    return "\n".join(lines)


def run(dry_run: bool = True, names: list[str] | None = None, needs: str | None = None,
        forge: str | None = None, branches: str = "shared", owner: str | None = None,
        forges: list[Forge] | None = None, local: list[dict] | None = None) -> dict:
    """The whole pass: inventory, status of each repo, and (dry_run=False) the safe actions."""
    from . import inventory
    started = time.time()
    forges = forges if forges is not None else forges_mod.configured()
    records, errors = inventory.build(forges, local, owner=owner)
    if forge:
        records = [r for r in records if forge in r.where]
    if names:
        wanted = {n.lower() for n in names}
        records = [r for r in records if r.key in wanted or r.name.lower() in wanted
                   or any(c.ref.full_name.lower() in wanted or str(c.ref).lower() in wanted for c in r.copies)]
    overrides = {}
    try:
        from . import store
        overrides = store.settings().get("sync_pairs") or {}
    except Exception:
        pass
    statuses = report(records, forges, overrides, branches)
    applied = [] if dry_run else apply(statuses, forges)
    if needs:
        statuses = [s for s in statuses if s.needs == needs or (needs == "attention" and s.needs != "ok")]
    return {"dry_run": dry_run, "forges": [{"id": f.id, "kind": f.kind, "url": f.web_url} for f in forges],
            "errors": errors, "statuses": statuses, "applied": applied, "seconds": round(time.time() - started, 1)}
