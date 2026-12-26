"""Forgejo and Gitea as a forge backend (/api/v1; the two share it).

One instance per Forgejo/Gitea server. `hosts` are the other addresses the same
server answers under (its container name, a LAN IP), so remotes cloned through
any of them are recognised; the token is only ever sent to those hosts.
"""
from __future__ import annotations

import re
from urllib.parse import quote, urlsplit

from .base import (ActionResult, BranchInfo, Compare, Forge, ForgeAPIError, HTTP, PushMirror, RepoInfo,
                   RepoRef)

_SCP = re.compile(r"^(?:[^@/]+@)?([^:/]+):(?!//)(.+)$")  # git@host:owner/repo.git


def _netloc(u: str) -> str:
    parts = urlsplit(u if "://" in u else f"http://{u}")
    return (parts.hostname or "").lower() + (f":{parts.port}" if parts.port else "")


def _q(branch: str) -> str:
    return quote(branch, safe="/")


class Gitea(Forge):
    kind = "gitea"

    def __init__(self, url: str, token: str = "", id: str = "forgejo", hosts: list[str] | None = None, send=None):
        super().__init__(id, url)
        self.token = token
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"token {token}"
        self.http = HTTP(self.web_url + "/api/v1", headers, f"forge {id}", send=send)
        self.hosts = {_netloc(self.web_url)} | {_netloc(h) for h in (hosts or []) if h.strip()}
        self.hosts.discard("")
        self.prefix = urlsplit(self.web_url).path.rstrip("/")
        self._login: str | None = None
        self._merge_upstream = True    # set False once the server says it has no merge-upstream

    # identity -----------------------------------------------------------
    def whoami(self) -> str:
        if self._login is None:
            if not self.token:
                raise ForgeAPIError(f"no token for forge {self.id}: set UPSTREAM_FORGE_TOKEN")
            self._login = (self.http.get("/user") or {}).get("login") or ""
        return self._login

    def version(self) -> str:
        return (self.http.get("/version") or {}).get("version") or ""

    def owns_url(self, url: str) -> RepoRef | None:
        url = (url or "").strip()
        names = {h.split(":")[0] for h in self.hosts}
        m = _SCP.match(url) if "://" not in url else None
        if m:
            if m.group(1).lower() not in names:
                return None
            path = m.group(2)
        else:
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https", "ssh"):
                return None
            host = (parts.hostname or "").lower()
            netloc = host + (f":{parts.port}" if parts.port else "")
            # HTTP must match host and port; SSH runs on its own port, so the host name is enough
            if (parts.scheme == "ssh" and host not in names) or (parts.scheme != "ssh" and netloc not in self.hosts):
                return None
            path = parts.path
            if parts.scheme != "ssh" and self.prefix and path.startswith(self.prefix + "/"):
                path = path[len(self.prefix):]
        bits = [b for b in path.strip("/").split("/") if b]
        if len(bits) != 2:
            return None
        return RepoRef(self.id, bits[0], re.sub(r"\.git$", "", bits[1]))

    def git_auth_env(self) -> dict[str, str] | None:
        if not self.token:
            return None
        env: dict[str, str] = {}
        targets = [f"{s}://{h}/" for h in sorted(self.hosts) for s in ("http", "https")]
        for i, t in enumerate(targets):
            env[f"GIT_CONFIG_KEY_{i}"] = f"http.{t}.extraheader"
            env[f"GIT_CONFIG_VALUE_{i}"] = f"Authorization: token {self.token}"
        env["GIT_CONFIG_COUNT"] = str(len(targets))
        return env

    # reading ------------------------------------------------------------
    def _info(self, r: dict) -> RepoInfo:
        parent = r.get("parent") or None
        return RepoInfo(
            ref=RepoRef(self.id, (r.get("owner") or {}).get("login") or "", r.get("name") or ""),
            default_branch=r.get("default_branch") or None,
            private=bool(r.get("private")),
            archived=bool(r.get("archived")),
            empty=bool(r.get("empty")),
            fork=bool(r.get("fork")),
            parent=RepoRef(self.id, (parent.get("owner") or {}).get("login") or "", parent.get("name") or "")
            if parent else None,
            parent_clone_url=(parent or {}).get("clone_url"),
            parent_default_branch=(parent or {}).get("default_branch"),
            mirror=bool(r.get("mirror")),
            mirror_source=r.get("original_url") or None,
            mirror_updated=r.get("mirror_updated") or None,
            mirror_interval=r.get("mirror_interval") or None,
            clone_url=r.get("clone_url"),
            html_url=r.get("html_url"),
            pushed_at=r.get("updated_at"),
            description=r.get("description") or "",
        )

    def list_repos(self, owner: str | None = None) -> list[RepoInfo]:
        if owner is None:
            self.whoami()
            raw = self.http.paged("/user/repos", per_page=50)
        else:
            raw = self.http.paged(f"/users/{quote(owner)}/repos", per_page=50)
        return [self._info(r) for r in raw]

    def get_repo(self, owner: str, name: str) -> RepoInfo | None:
        r = self.http.get(f"/repos/{quote(owner)}/{quote(name)}", ok404=True)
        return self._info(r) if r else None

    def list_branches(self, owner: str, name: str) -> list[BranchInfo]:
        raw = self.http.paged(f"/repos/{quote(owner)}/{quote(name)}/branches", per_page=50)
        return [BranchInfo(b["name"], (b.get("commit") or {}).get("id", "")) for b in raw]

    def branch_sha(self, ref: RepoRef, branch: str) -> str | None:
        b = self.http.get(f"/repos/{quote(ref.owner)}/{quote(ref.name)}/branches/{_q(branch)}", ok404=True)
        return ((b or {}).get("commit") or {}).get("id")

    def _count(self, repo: RepoRef, base_branch: str, other: RepoRef, head_branch: str) -> int | None:
        """Commits on other:head_branch that repo:base_branch lacks (the compare endpoint, Gitea 1.22+)."""
        head = _q(head_branch) if other == repo else f"{quote(other.owner)}:{_q(head_branch)}"
        try:
            body = self.http.get(f"/repos/{quote(repo.owner)}/{quote(repo.name)}/compare/{_q(base_branch)}...{head}",
                                 ok404=True)
        except ForgeAPIError:
            return None
        if not isinstance(body, dict) or "total_commits" not in body:
            return None
        return int(body["total_commits"])

    def compare(self, base: RepoRef, base_branch: str, head: RepoRef, head_branch: str) -> Compare | None:
        if base.forge != self.id or head.forge != self.id:
            return None
        ahead = self._count(base, base_branch, head, head_branch)
        behind = self._count(head, head_branch, base, base_branch) if ahead is not None else None
        if ahead is None or behind is None:
            return None
        return Compare(ahead=ahead, behind=behind, via="api")

    def push_mirrors(self, owner: str, name: str) -> list[PushMirror]:
        raw = self.http.get(f"/repos/{quote(owner)}/{quote(name)}/push_mirrors", ok404=True) or []
        return [PushMirror(m.get("remote_address") or "", m.get("interval"), m.get("last_update"),
                           m.get("last_error") or None) for m in raw]

    # the writes ---------------------------------------------------------
    def fast_forward(self, ref: RepoRef, branch: str, sha: str) -> ActionResult:
        """Sync a fork branch with the same branch of its parent, fast-forward only (merge-upstream with
        ff_only). Servers without merge-upstream answer "unsupported"; the caller then pushes the commit
        with git instead (also never forced)."""
        if not self._merge_upstream:
            return ActionResult(False, "unsupported", f"{self.id} has no merge-upstream API")
        try:
            body, _ = self.http.request("POST", f"/repos/{quote(ref.owner)}/{quote(ref.name)}/merge-upstream",
                                        json={"branch": branch, "ff_only": True}, retries=0)
        except ForgeAPIError as e:
            if e.status in (404, 405):
                self._merge_upstream = False
                return ActionResult(False, "unsupported", f"{self.id} has no merge-upstream API")
            if e.status in (409, 422):
                return ActionResult(False, "refused", f"{self.id} refused: {e}")
            raise
        kind = (body or {}).get("merge_type") or "fast-forward"
        if kind not in ("fast-forward", "ff", ""):
            # ff_only should make this impossible; say so loudly if an old server ignored the flag
            return ActionResult(True, "merge", f"{ref.full_name}:{branch} was synced with a {kind} (server ignored ff_only)")
        return ActionResult(True, "fast-forward", f"{ref.full_name}:{branch} synced with its parent")

    def mirror_sync(self, ref: RepoRef) -> ActionResult:
        info = self.get_repo(ref.owner, ref.name)
        if info is None:
            return ActionResult(False, "refused", f"{ref.full_name} isn't on {self.id}")
        if info.mirror:
            self.http.request("POST", f"/repos/{quote(ref.owner)}/{quote(ref.name)}/mirror-sync", retries=0)
            return ActionResult(True, "mirror-sync", f"{ref.full_name} is fetching {info.mirror_source or 'its source'}")
        if self.push_mirrors(ref.owner, ref.name):
            self.http.request("POST", f"/repos/{quote(ref.owner)}/{quote(ref.name)}/push_mirrors-sync", retries=0)
            return ActionResult(True, "mirror-sync", f"{ref.full_name} is pushing to its mirrors")
        return ActionResult(False, "none", f"{ref.full_name} has no mirrors")
