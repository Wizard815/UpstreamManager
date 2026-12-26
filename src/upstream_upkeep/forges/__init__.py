"""Forges the app knows: GitHub plus any number of Forgejo/Gitea instances, behind one interface.

Configured from what the app already stores:

  GitHub   token: UPSTREAM_GITHUB_TOKEN / Settings -> Accounts, else `gh auth token`
           (UPSTREAM_GITHUB_CLI_TOKEN=off stops asking the gh CLI)
  forgejo  UPSTREAM_FORGE_URL + UPSTREAM_FORGE_TOKEN (Settings -> Accounts), its other
           addresses in UPSTREAM_FORGE_HOSTS
  more     UPSTREAM_EXTRA_FORGES="codeberg=https://codeberg.org, work=https://git.example"
           each with UPSTREAM_FORGE_TOKEN_<ID> (upper case, '-' as '_')
"""
from __future__ import annotations

import os
import re

from .base import (ActionResult, BranchInfo, Compare, Forge, ForgeAPIError, PushMirror, RepoInfo,  # noqa: F401
                   RepoRef)
from .gitea import Gitea
from .github import GitHub, gh_cli_token

_cache: list[Forge] | None = None


def _github_token() -> str:
    from .. import credentials
    token = credentials.get("github_token")
    if token or (os.environ.get("UPSTREAM_GITHUB_CLI_TOKEN") or "").lower() in ("off", "0", "false"):
        return token
    return gh_cli_token()


def configured(refresh: bool = False) -> list[Forge]:
    """Every forge set up here; GitHub is always present (without a token it reads public repos only)."""
    global _cache
    if _cache is not None and not refresh:
        return _cache
    from .. import credentials
    out: list[Forge] = [GitHub(_github_token())]
    url = (credentials.get("forge_url") or "").strip()
    if url:
        hosts = [h for h in (os.environ.get("UPSTREAM_FORGE_HOSTS") or "").split(",") if h.strip()]
        out.append(Gitea(url, credentials.get("forge_token") or "", id="forgejo", hosts=hosts))
    for item in (os.environ.get("UPSTREAM_EXTRA_FORGES") or "").split(","):
        if "=" not in item:
            continue
        fid, furl = (s.strip() for s in item.split("=", 1))
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", fid) or fid in {f.id for f in out}:
            continue
        token = os.environ.get("UPSTREAM_FORGE_TOKEN_" + fid.upper().replace("-", "_"), "")
        out.append(Gitea(furl, token, id=fid))
    _cache = out
    return out


def by_id(fid: str, forges: list[Forge] | None = None) -> Forge | None:
    return next((f for f in (forges or configured()) if f.id == fid), None)


def for_url(url: str, forges: list[Forge] | None = None) -> tuple[Forge, RepoRef] | None:
    """The forge a remote URL belongs to, and the repo on it."""
    for f in forges or configured():
        ref = f.owns_url(url)
        if ref:
            return f, ref
    return None
