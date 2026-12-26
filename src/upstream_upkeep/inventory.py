"""One list of every repo you have, wherever it lives: GitHub, Forgejo/Gitea, and local clones.

Each repo you own on any configured forge is a *copy*. Copies of the same project
are joined into one Record by evidence, strongest first:

  1. a Forgejo pull mirror whose source URL is another of your copies;
  2. a Forgejo push mirror whose address is another of your copies;
  3. a local clone (tracked by the app) whose remotes point at several of your copies;
  4. the same repo name on two different forges (checked later by the status: copies
     whose histories share no commit are split apart again and reported).

Then each record gets its upstream: the fork parent the forge knows, else an
upstream remote of a local clone, else (for a pull mirror of a project that isn't
yours) the mirror's source, which the forge keeps fetching by itself.

Nothing here writes anywhere.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from . import forges as forges_mod
from .forges import Forge, ForgeAPIError, PushMirror, RepoInfo, RepoRef


@dataclass
class Mirror:
    kind: str                 # "pull" (the forge copy fetches `source`) or "push" (the forge copy pushes to `target`)
    holder: RepoRef           # the forge copy that runs the mirror
    other: str                # the other side: a ref string when it is one of your copies, else its URL
    last_update: str | None = None
    last_error: str | None = None
    interval: str | None = None


@dataclass
class Upstream:
    source: str               # "fork" (the forge's parent), "local" (a clone's upstream remote), "mirror"
    url: str
    ref: RepoRef | None = None    # when it is on a configured forge
    branch: str | None = None     # its default branch, when known
    remote: str | None = None     # the local remote's name, for source "local"


@dataclass
class Record:
    key: str
    name: str
    copies: list[RepoInfo] = field(default_factory=list)
    local: list[dict] = field(default_factory=list)      # tracked clones: {"id", "path", "remotes", "upstreams"}
    mirrors: list[Mirror] = field(default_factory=list)
    links: list[str] = field(default_factory=list)       # why the copies were joined
    upstream: Upstream | None = None
    fork_copy: RepoInfo | None = None                    # the copy that follows the upstream
    errors: list[str] = field(default_factory=list)

    @property
    def where(self) -> list[str]:
        out = sorted({c.ref.forge for c in self.copies})
        return out + (["local"] if self.local else [])

    @property
    def relation(self) -> str:
        forges = sorted({c.ref.forge for c in self.copies})
        if not forges:
            return "local only"
        kinds = {m.kind for m in self.mirrors if not m.other.startswith(("http", "git@", "ssh"))}
        if len(forges) == 1:
            if self.mirrors and any(m.kind == "pull" for m in self.mirrors):
                return f"{forges[0]} only (pull mirror)"
            return f"{forges[0]} only"
        if "pull" in kinds and "push" in kinds:
            return "on " + " + ".join(forges) + " (mirrored both ways)"
        if "pull" in kinds:
            return "on " + " + ".join(forges) + " (pull mirror)"
        if "push" in kinds:
            return "on " + " + ".join(forges) + " (push mirror)"
        return "on " + " + ".join(forges) + " (not mirrored)"

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key, "name": self.name, "where": self.where, "relation": self.relation,
            "copies": [c.to_dict() for c in self.copies],
            "local": self.local,
            "mirrors": [{**m.__dict__, "holder": str(m.holder)} for m in self.mirrors],
            "links": self.links,
            "upstream": ({**self.upstream.__dict__, "ref": str(self.upstream.ref) if self.upstream.ref else None}
                         if self.upstream else None),
            "fork_copy": str(self.fork_copy.ref) if self.fork_copy else None,
            "errors": self.errors,
        }


# ------------------------------------------------------------------ helpers
class _Union:
    def __init__(self):
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def local_repos() -> list[dict]:
    """Clones the app tracks, with their remotes (read from git, no network)."""
    from . import gitops, store
    out = []
    for r in store.all_repos():
        path = r.get("path")
        if not path or not gitops.is_git_repo(path):
            continue
        out.append({"id": r["id"], "path": path, "remotes": gitops.remotes(path),
                    "upstreams": r.get("upstreams") or [], "focus_branch": r.get("focus_branch")})
    return out


def _resolve(url: str, forges: list[Forge]) -> RepoRef | None:
    hit = forges_mod.for_url(url, forges)
    return hit[1] if hit else None


# ------------------------------------------------------------------ build
def build(forges: list[Forge] | None = None, local: list[dict] | None = None,
          owner: str | None = None, include_archived: bool = True) -> tuple[list[Record], list[str]]:
    """(records, errors). `owner` lists that user/org instead of the token's own account."""
    forges = forges if forges is not None else forges_mod.configured()
    local = local if local is not None else local_repos()
    errors: list[str] = []

    copies: dict[str, RepoInfo] = {}
    for f in forges:
        try:
            for info in f.list_repos(owner):
                if include_archived or not info.archived:
                    copies[str(info.ref)] = info
        except ForgeAPIError as e:
            errors.append(f"{f.id}: {e}")

    # push mirrors are a call per repo: only on Gitea-style forges, only for repos that aren't pull mirrors
    push: dict[str, list[PushMirror]] = {}
    targets = [c for c in copies.values() if (f := forges_mod.by_id(c.ref.forge, forges)) and f.kind == "gitea"
               and not c.mirror and not c.empty]
    if targets:
        def get_push(c: RepoInfo):
            try:
                return str(c.ref), forges_mod.by_id(c.ref.forge, forges).push_mirrors(c.ref.owner, c.ref.name)
            except ForgeAPIError as e:
                return str(c.ref), e
        with ThreadPoolExecutor(max_workers=8) as pool:
            for key, res in pool.map(get_push, targets):
                if isinstance(res, Exception):
                    errors.append(f"{key}: push mirrors: {res}")
                else:
                    push[key] = res

    uf = _Union()
    links: dict[str, list[str]] = {}
    mirrors: dict[str, list[Mirror]] = {}

    def link(a: str, b: str, why: str) -> None:
        uf.union(a, b)
        links.setdefault(a, []).append(why)

    for key, c in copies.items():
        uf.find(key)
        if c.mirror and c.mirror_source:
            src = _resolve(c.mirror_source, forges)
            other = str(src) if src and str(src) in copies else c.mirror_source
            mirrors.setdefault(key, []).append(Mirror("pull", c.ref, other, c.mirror_updated, None, c.mirror_interval))
            if other in copies:
                link(key, other, f"{key} pull-mirrors {other}")
        for m in push.get(key, []):
            dst = _resolve(m.address, forges)
            other = str(dst) if dst and str(dst) in copies else m.address
            mirrors.setdefault(key, []).append(Mirror("push", c.ref, other, m.last_update, m.last_error, m.interval))
            if other in copies:
                link(key, other, f"{key} push-mirrors to {other}")

    # local clones join the copies their remotes point at
    local_key: dict[str, str] = {}
    for lc in local:
        hits = [str(r) for u in lc["remotes"].values() if (r := _resolve(u, forges)) and str(r) in copies]
        origin = _resolve(lc["remotes"].get("origin", ""), forges)
        mine = [h for h in hits if h == str(origin)] or hits
        if mine:
            for h in mine[1:]:
                link(mine[0], h, f"local clone {lc['id']} has remotes for {mine[0]} and {h}")
            local_key[lc["id"]] = mine[0]
        else:
            uf.find("local:" + lc["id"])
            local_key[lc["id"]] = "local:" + lc["id"]
    # mine: a clone's own copies are origin-like remotes; upstream remotes to another of your copies also link
    for lc in local:
        for name, u in lc["remotes"].items():
            r = _resolve(u, forges)
            if r and str(r) in copies and local_key[lc["id"]] in copies and name in ("origin", "forge", "github", "home"):
                if uf.find(str(r)) != uf.find(local_key[lc["id"]]):
                    link(local_key[lc["id"]], str(r), f"local clone {lc['id']}: remote {name}")

    # same name on two forges (verified by the status step)
    by_name: dict[str, list[str]] = {}
    for key, c in copies.items():
        by_name.setdefault(c.ref.name.lower(), []).append(key)
    for name, keys in by_name.items():
        forges_seen: dict[str, str] = {}
        for k in keys:
            forge_id = copies[k].ref.forge
            if forge_id in forges_seen:
                continue  # two copies on one forge are different repos (a fork and an original, say)
            forges_seen[forge_id] = k
        ks = list(forges_seen.values())
        for k in ks[1:]:
            if uf.find(k) != uf.find(ks[0]):
                link(ks[0], k, f"same name on {copies[ks[0]].ref.forge} and {copies[k].ref.forge} (unverified)")

    # gather groups
    groups: dict[str, list[str]] = {}
    for key in copies:
        groups.setdefault(uf.find(key), []).append(key)
    for lc in local:
        groups.setdefault(uf.find(local_key[lc["id"]]), [])
    records: list[Record] = []
    used: set[str] = set()
    for root, keys in sorted(groups.items()):
        cs = sorted((copies[k] for k in keys), key=lambda c: (c.ref.forge != "github", c.ref.forge, str(c.ref)))
        lcs = [lc for lc in local if uf.find(local_key[lc["id"]]) == root]
        name = cs[0].ref.name if cs else lcs[0]["id"]
        key = name.lower()
        n = 2
        while key in used:
            key, n = f"{name.lower()}-{n}", n + 1
        used.add(key)
        rec = Record(key=key, name=name, copies=cs, local=lcs,
                     mirrors=[m for k in keys for m in mirrors.get(k, [])],
                     links=[w for k in keys for w in links.get(k, [])])
        _find_upstream(rec, copies, forges)
        records.append(rec)
    records.sort(key=lambda r: r.name.lower())
    return records, errors


def _find_upstream(rec: Record, copies: dict[str, RepoInfo], forges: list[Forge]) -> None:
    mine = {str(c.ref) for c in rec.copies}
    # 1. a fork the forge knows about (its parent is somebody else's, or another repo of yours)
    for c in rec.copies:
        if c.fork and c.parent and str(c.parent) not in mine:
            f = forges_mod.by_id(c.parent.forge, forges)
            rec.upstream = Upstream("fork", c.parent_clone_url or (f.clone_url(c.parent) if f else ""),
                                    ref=c.parent, branch=c.parent_default_branch)
            rec.fork_copy = c
            return
    # 2. an upstream remote of a tracked clone that isn't one of this record's copies
    for lc in rec.local:
        for up in lc.get("upstreams") or []:
            name, url = up.get("name"), lc["remotes"].get(up.get("name") or "") or up.get("url")
            if not url or name in ("origin", "forge", "github", "home") or up.get("enabled") is False:
                continue
            r = _resolve(url, forges)
            if r and str(r) in mine:
                continue
            origin_ref = _resolve(lc["remotes"].get("origin", ""), forges)
            rec.upstream = Upstream("local", url, ref=r, branch=None, remote=name)
            rec.fork_copy = next((c for c in rec.copies if origin_ref and c.ref == origin_ref), None) or \
                (rec.copies[0] if rec.copies else None)
            return
    # 3. a pull mirror of a project that isn't yours: the forge itself keeps it current
    for m in rec.mirrors:
        if m.kind == "pull" and m.other not in mine and m.other not in copies:
            rec.upstream = Upstream("mirror", m.other, ref=_resolve(m.other, forges))
            return
