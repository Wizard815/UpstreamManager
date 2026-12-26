"""What every forge backend offers, in one shape.

A forge is GitHub or a Forgejo/Gitea instance. Each backend turns its own API
into these plain records, so the inventory, the fork sync and the status report
never look at a forge's JSON themselves.

Backends only *read*, apart from two narrow writes that are fast-forward only by
construction: `fast_forward` (move a branch to a commit that already contains
it; the forge refuses anything else) and `mirror_sync` (ask the forge to run a
mirror it already has). Nothing here force-pushes, deletes, or makes merge
commits.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable


class ForgeAPIError(Exception):
    """A forge answered with an error, or could not be reached."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class RepoRef:
    """A repo on one forge: `forge` is the forge's id ("github", "forgejo", ...)."""
    forge: str
    owner: str
    name: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    def __str__(self) -> str:
        return f"{self.forge}:{self.owner}/{self.name}"


@dataclass
class RepoInfo:
    ref: RepoRef
    default_branch: str | None = None
    private: bool = False
    archived: bool = False
    empty: bool = False
    fork: bool = False
    parent: RepoRef | None = None          # the repo this is a fork of, when the forge knows it
    parent_clone_url: str | None = None
    parent_default_branch: str | None = None
    mirror: bool = False                   # a pull mirror (the forge fetches it from mirror_source)
    mirror_source: str | None = None
    mirror_updated: str | None = None
    mirror_interval: str | None = None
    clone_url: str | None = None
    html_url: str | None = None
    pushed_at: str | None = None
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["ref"] = str(self.ref)
        d["parent"] = str(self.parent) if self.parent else None
        return d


@dataclass
class BranchInfo:
    name: str
    sha: str


@dataclass
class Compare:
    """Where `head` stands against `base`: ahead = commits only head has, behind = commits only base has."""
    ahead: int
    behind: int
    merge_base: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    via: str = "api"                       # "api" or "git" (computed in the local cache)

    @property
    def state(self) -> str:
        if self.ahead == 0 and self.behind == 0:
            return "up-to-date"
        if self.ahead == 0:
            return "behind"
        if self.behind == 0:
            return "ahead"
        return "diverged"


@dataclass
class PushMirror:
    address: str
    interval: str | None = None
    last_update: str | None = None
    last_error: str | None = None


@dataclass
class ActionResult:
    ok: bool
    action: str                            # "fast-forward", "mirror-sync", "none", "refused", "unsupported"
    detail: str = ""
    extra: dict = field(default_factory=dict)


# ------------------------------------------------------------------ HTTP
class HTTP:
    """A thin requests wrapper: JSON in and out, pagination, retries on 429/5xx.

    Tests replace `send` with a fake; nothing else in a backend touches the network."""

    def __init__(self, base: str, headers: dict[str, str], name: str,
                 send: Callable[..., Any] | None = None, timeout: int = 30):
        self.base = base.rstrip("/")
        self.headers = headers
        self.name = name
        self.timeout = timeout
        if send is None:
            import requests
            session = requests.Session()
            send = session.request
        self.send = send

    def request(self, method: str, path: str, *, params: dict | None = None, json: Any = None,
                ok404: bool = False, retries: int = 2) -> tuple[Any, dict]:
        """(body, response headers). 404 gives (None, {}) when ok404."""
        url = path if path.startswith("http") else self.base + path
        for attempt in range(retries + 1):
            try:
                r = self.send(method, url, headers=self.headers, params=params, json=json, timeout=self.timeout)
            except Exception as e:  # requests.RequestException and friends
                if attempt < retries:
                    time.sleep(1 + attempt)
                    continue
                raise ForgeAPIError(f"can't reach {self.name} at {self.base}: {e.__class__.__name__}") from None
            status = r.status_code
            if status in (429, 502, 503, 504) and attempt < retries:
                time.sleep(min(int(r.headers.get("Retry-After") or 0) or 2 * (attempt + 1), 30))
                continue
            break
        if ok404 and status == 404:
            return None, {}
        if status >= 400:
            try:
                body = r.json()
                msg = body.get("message") or body.get("error") or ""
            except ValueError:
                msg = (r.text or "")[:200]
            if status == 401:
                msg = msg or "the token was rejected"
            if status == 403 and r.headers.get("X-RateLimit-Remaining") == "0":
                msg = "API rate limit reached; try again later or use a token"
            raise ForgeAPIError(f"{self.name} {status}: {msg}".rstrip(": "), status)
        try:
            body = r.json() if r.content else None
        except ValueError:
            body = None
        return body, dict(r.headers)

    def get(self, path: str, **kw) -> Any:
        return self.request("GET", path, **kw)[0]

    def paged(self, path: str, params: dict | None = None, per_page: int = 50, limit: int = 5000,
              key: str | None = None) -> list:
        """Every item of a list endpoint, page by page (`page` + `per_page`/`limit` query)."""
        out: list = []
        page = 1
        while len(out) < limit:
            q = {**(params or {}), "page": page, "per_page": per_page, "limit": per_page}
            body, _ = self.request("GET", path, params=q)
            items = (body or {}).get(key) if key and isinstance(body, dict) else body
            items = items or []
            out.extend(items)
            if len(items) < per_page:
                break
            page += 1
        return out[:limit]


# ------------------------------------------------------------------ the interface
class Forge:
    """One forge. Subclasses: github.GitHub, gitea.Gitea."""

    kind = "forge"        # "github" or "gitea"

    def __init__(self, id: str, web_url: str):
        self.id = id
        self.web_url = web_url.rstrip("/")

    # identity -----------------------------------------------------------
    def whoami(self) -> str:
        raise NotImplementedError

    def owns_url(self, url: str) -> RepoRef | None:
        """The repo a git remote URL points at, if it is on this forge."""
        raise NotImplementedError

    def clone_url(self, ref: RepoRef) -> str:
        return f"{self.web_url}/{ref.owner}/{ref.name}.git"

    def git_auth_env(self) -> dict[str, str] | None:
        """Environment for one git process that sends this forge's token to this forge only."""
        return None

    # reading ------------------------------------------------------------
    def list_repos(self, owner: str | None = None) -> list[RepoInfo]:
        raise NotImplementedError

    def get_repo(self, owner: str, name: str) -> RepoInfo | None:
        raise NotImplementedError

    def list_branches(self, owner: str, name: str) -> list[BranchInfo]:
        raise NotImplementedError

    def branch_sha(self, ref: RepoRef, branch: str) -> str | None:
        """The commit a branch points at, or None when there is no such branch."""
        return next((b.sha for b in self.list_branches(ref.owner, ref.name) if b.name == branch), None)

    def compare(self, base: RepoRef, base_branch: str, head: RepoRef, head_branch: str) -> Compare | None:
        """head against base through the API, or None when the API can't answer (then the git cache does)."""
        return None

    def push_mirrors(self, owner: str, name: str) -> list[PushMirror]:
        return []

    # the two writes -----------------------------------------------------
    def fast_forward(self, ref: RepoRef, branch: str, sha: str) -> ActionResult:
        return ActionResult(False, "unsupported", f"{self.id} has no API to move a branch")

    def mirror_sync(self, ref: RepoRef) -> ActionResult:
        return ActionResult(False, "unsupported", f"{self.id} runs no mirrors")
