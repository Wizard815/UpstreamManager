"""GitHub as a forge backend (REST v3).

The token is the app's own (Settings -> Accounts, UPSTREAM_GITHUB_TOKEN), else
the GitHub CLI's login (`gh auth token`), else none: public repos can still be
read, but your own private repos and the 5000/hour rate limit need a token.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from .base import (ActionResult, BranchInfo, Compare, Forge, ForgeAPIError, HTTP, RepoInfo, RepoRef)

API = "https://api.github.com"


def gh_cli_token() -> str:
    """The GitHub CLI's token, when `gh` is installed and logged in; "" otherwise."""
    exe = shutil.which("gh") or shutil.which("gh.exe")
    if not exe:
        for p in (r"C:\Program Files\GitHub CLI\gh.exe",):
            if os.path.exists(p):
                exe = p
                break
    if not exe:
        return ""
    try:
        out = subprocess.run([exe, "auth", "token"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def _q(branch: str) -> str:
    return quote(branch, safe="/")


class GitHub(Forge):
    kind = "github"

    def __init__(self, token: str = "", id: str = "github", send=None, api: str = API,
                 web_url: str = "https://github.com"):
        super().__init__(id, web_url)
        self.token = token
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.http = HTTP(api, headers, "GitHub", send=send)
        self._login: str | None = None

    # identity -----------------------------------------------------------
    def whoami(self) -> str:
        if self._login is None:
            if not self.token:
                raise ForgeAPIError("no GitHub token: set UPSTREAM_GITHUB_TOKEN or log in with `gh auth login`")
            self._login = (self.http.get("/user") or {}).get("login") or ""
        return self._login

    def owns_url(self, url: str) -> RepoRef | None:
        from ..github import parse_remote
        gh = parse_remote(url or "")
        return RepoRef(self.id, gh[0], gh[1]) if gh else None

    def git_auth_env(self) -> dict[str, str] | None:
        if not self.token:
            return None
        from ..github import auth_env
        return auth_env(self.token)

    # reading ------------------------------------------------------------
    def _info(self, r: dict) -> RepoInfo:
        owner = (r.get("owner") or {}).get("login") or r.get("full_name", "/").split("/")[0]
        parent = r.get("parent") or None
        return RepoInfo(
            ref=RepoRef(self.id, owner, r.get("name")),
            default_branch=r.get("default_branch"),
            private=bool(r.get("private")),
            archived=bool(r.get("archived")),
            empty=r.get("size") == 0 and not r.get("pushed_at"),
            fork=bool(r.get("fork")),
            parent=RepoRef(self.id, parent["owner"]["login"], parent["name"]) if parent else None,
            parent_clone_url=(parent or {}).get("clone_url"),
            parent_default_branch=(parent or {}).get("default_branch"),
            clone_url=r.get("clone_url"),
            html_url=r.get("html_url"),
            pushed_at=r.get("pushed_at"),
            description=r.get("description") or "",
        )

    def list_repos(self, owner: str | None = None) -> list[RepoInfo]:
        """Your own repos (owner=None), or a user's/org's public ones. Forks get their parent filled in."""
        if owner is None:
            self.whoami()
            raw = self.http.paged("/user/repos", {"affiliation": "owner", "sort": "full_name"}, per_page=100)
        else:
            raw = self.http.paged(f"/users/{quote(owner)}/repos", {"sort": "full_name"}, per_page=100)
        infos = [self._info(r) for r in raw]
        forks = [i for i in infos if i.fork and not i.parent]
        if forks:  # the list endpoint leaves out `parent`; one call per fork brings it
            with ThreadPoolExecutor(max_workers=8) as pool:
                full = dict(zip([f.ref for f in forks],
                                pool.map(lambda f: self.get_repo(f.ref.owner, f.ref.name), forks)))
            infos = [full.get(i.ref) or i for i in infos]
        return infos

    def get_repo(self, owner: str, name: str) -> RepoInfo | None:
        r = self.http.get(f"/repos/{quote(owner)}/{quote(name)}", ok404=True)
        return self._info(r) if r else None

    def list_branches(self, owner: str, name: str) -> list[BranchInfo]:
        raw = self.http.paged(f"/repos/{quote(owner)}/{quote(name)}/branches", per_page=100)
        return [BranchInfo(b["name"], (b.get("commit") or {}).get("sha", "")) for b in raw]

    def branch_sha(self, ref: RepoRef, branch: str) -> str | None:
        b = self.http.get(f"/repos/{quote(ref.owner)}/{quote(ref.name)}/branches/{_q(branch)}", ok404=True)
        return ((b or {}).get("commit") or {}).get("sha")

    def compare(self, base: RepoRef, base_branch: str, head: RepoRef, head_branch: str) -> Compare | None:
        """Across a fork network: GET /repos/HEAD/compare/BASEOWNER:branch...branch."""
        if base.forge != self.id or head.forge != self.id:
            return None
        left = _q(base_branch) if base == head else f"{quote(base.owner)}:{_q(base_branch)}"
        body = self.http.get(f"/repos/{quote(head.owner)}/{quote(head.name)}/compare/{left}...{_q(head_branch)}",
                             params={"per_page": 1}, ok404=True)
        if not body:
            return None
        commits = body.get("commits") or []
        return Compare(ahead=int(body.get("ahead_by") or 0), behind=int(body.get("behind_by") or 0),
                       merge_base=(body.get("merge_base_commit") or {}).get("sha"),
                       base_sha=(body.get("base_commit") or {}).get("sha"),
                       head_sha=commits[-1]["sha"] if commits else None, via="api")

    # the one write ------------------------------------------------------
    def fast_forward(self, ref: RepoRef, branch: str, sha: str) -> ActionResult:
        """Move `branch` to `sha` with force=false: GitHub refuses unless it is a fast-forward."""
        try:
            self.http.request("PATCH", f"/repos/{quote(ref.owner)}/{quote(ref.name)}/git/refs/heads/{_q(branch)}",
                              json={"sha": sha, "force": False}, retries=0)
        except ForgeAPIError as e:
            if e.status == 422:
                return ActionResult(False, "refused", f"GitHub refused: {e} (not a fast-forward, or no such branch)")
            raise
        return ActionResult(True, "fast-forward", f"{ref.full_name}:{branch} -> {sha[:10]}")
