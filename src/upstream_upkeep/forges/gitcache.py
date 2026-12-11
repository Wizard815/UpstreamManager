"""Comparing (and fast-forwarding) branches of any two git URLs, without a working copy.

The forge APIs compare only inside one forge's fork network. A Forgejo copy of a
GitHub project, or an upstream on some other host, is compared here instead: a
bare repo per tracked repo under <data>/forge-cache/, fetched with
--filter=tree:0 (commits only, no files), so counting ahead/behind costs little.

`push_fast_forward` is the git route for `--apply` when a forge has no API to move
a branch: it fetches the two branches in full into a separate bare repo, checks
again that the target is an ancestor of the new commit, and pushes without
--force, so the server also refuses anything but a fast-forward.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .. import gitops
from .base import ActionResult, Compare

FETCH_TIMEOUT = int(os.environ.get("UPSTREAM_CACHE_FETCH_TIMEOUT", "600"))


def cache_root() -> Path:
    from .. import config
    return Path(os.environ.get("UPSTREAM_FORGE_CACHE") or (config.CONFIG_PATH.parent / "forge-cache"))


def _repo(key: str, full: bool = False) -> str:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in key)[:80]
    path = cache_root() / ("full" if full else "commits") / safe
    if not (path / "HEAD").exists():
        path.mkdir(parents=True, exist_ok=True)
        gitops._run(["git", "init", "-q", "--bare", str(path)], cwd=str(path.parent))
    return str(path)


def _remote(path: str, url: str) -> str:
    name = "r" + hashlib.sha1(url.encode()).hexdigest()[:12]
    have = gitops._run(["git", "remote", "get-url", name], cwd=path)
    if have.returncode != 0:
        gitops._run(["git", "remote", "add", name, url], cwd=path)
    return name


def _fetch(path: str, url: str, branch: str, env: dict | None, filtered: bool) -> tuple[str | None, str]:
    """Fetch one branch; (its sha, error)."""
    if not gitops.valid_branch_name(path, branch):
        return None, f"bad branch name {branch!r}"
    name = _remote(path, url)
    ref = f"refs/remotes/{name}/{branch}"
    args = ["git", "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=120", "fetch", "--no-tags", "-q"]
    if filtered:
        args.append("--filter=tree:0")
    args += [name, f"+refs/heads/{branch}:{ref}"]
    res = gitops._run(args, cwd=path, timeout=FETCH_TIMEOUT, extra_env=env)
    if res.returncode != 0:
        msg = (res.stderr or res.stdout).strip()
        if "couldn't find remote ref" in msg:
            return None, f"no branch {branch}"
        return None, msg[-300:] or "fetch failed"
    return gitops._run(["git", "rev-parse", ref], cwd=path).stdout.strip() or None, ""


def compare(key: str, base_url: str, base_branch: str, head_url: str, head_branch: str,
            base_env: dict | None = None, head_env: dict | None = None) -> Compare | str:
    """head against base, or an error message."""
    path = _repo(key)
    base_sha, err = _fetch(path, base_url, base_branch, base_env, True)
    if err:
        return f"upstream: {err}"
    head_sha, err = _fetch(path, head_url, head_branch, head_env, True)
    if err:
        return f"fork: {err}"
    out = gitops._run(["git", "rev-list", "--left-right", "--count", f"{base_sha}...{head_sha}"], cwd=path)
    if out.returncode != 0:
        return (out.stderr or "rev-list failed").strip()[-300:]
    behind, ahead = (int(x) for x in out.stdout.split())
    mb = gitops._run(["git", "merge-base", base_sha, head_sha], cwd=path).stdout.strip() or None
    return Compare(ahead=ahead, behind=behind, merge_base=mb, base_sha=base_sha, head_sha=head_sha, via="git")


def push_fast_forward(key: str, source_url: str, source_branch: str, target_url: str, target_branch: str,
                      source_env: dict | None = None, target_env: dict | None = None,
                      expect_sha: str | None = None) -> ActionResult:
    """Push source_url:source_branch onto target_url:target_branch, fast-forward only, never forced."""
    path = _repo(key, full=True)
    new, err = _fetch(path, source_url, source_branch, source_env, False)
    if err:
        return ActionResult(False, "refused", f"upstream: {err}")
    if expect_sha and not new.startswith(expect_sha[:7]):
        return ActionResult(False, "refused", f"upstream moved since the plan ({expect_sha[:10]} -> {new[:10]}): plan again")
    old, err = _fetch(path, target_url, target_branch, target_env, False)
    if err:
        return ActionResult(False, "refused", f"fork: {err}")
    if old == new:
        return ActionResult(True, "none", "already up to date")
    if gitops._run(["git", "merge-base", "--is-ancestor", old, new], cwd=path).returncode != 0:
        return ActionResult(False, "refused", f"{target_branch} has commits upstream lacks: needs a merge, not a fast-forward")
    res = gitops._run(["git", "push", "--porcelain", target_url, f"{new}:refs/heads/{target_branch}"],
                      cwd=path, timeout=FETCH_TIMEOUT, extra_env=target_env)
    out = (res.stdout + res.stderr).strip()
    for env in (source_env or {}, target_env or {}):
        for k, v in env.items():
            if k.startswith("GIT_CONFIG_VALUE_"):
                out = out.replace(v, "****")
    if res.returncode != 0:
        return ActionResult(False, "refused", out[-400:] or "push failed")
    return ActionResult(True, "fast-forward", f"pushed {new[:10]} to {target_branch} (was {old[:10]})")
