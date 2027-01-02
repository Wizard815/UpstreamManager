"""Repo registry: watch folders, git-URL repos, per-repo branch focus + multiple upstreams.

A Repo entry describes what Upstream Manager tracks:

  id          stable slug (used as the HTML id / API key)
  path        local working-tree root (for a URL repo we clone into the watch folder)
  name        repo display name
  kind        'folder' | 'url' | 'url-cloned'
  upstream_url optional, when the repo was added by URL
  focus_branch the branch the chat UI is "looking at" right now
  watch       whether to include this repo in the daily cron sweep
  upstreams   list of upstreams to compare the focus branch against
      - name          the git remote (e.g. 'origin')
      - url            its URL
      - branch         the remote-tracking branch to compare to (e.g. 'main')
      - enabled        include this upstream in checks

Upstreams can be added/removed/rebased. 'Rebase' = refresh the remote-tracking ref
(fetch) and recompute ahead/behind.
"""
from __future__ import annotations

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

from . import components, config, gitops
from .config import PROJECT_ROOT
from . import store
from . import upstream_check

WATCH_FOLDERS = [p for p in (
    config.repos_dir(),             # UPSTREAM_HOME/Repos, or UPSTREAM_REPOS_DIR / REPOS_DIR
    Path("/home/codebox/Repos"),
    PROJECT_ROOT / "watch",
    Path("/home/codebox/OnePiece"),
) if p]
WATCH_FOLDERS = list(dict.fromkeys(WATCH_FOLDERS))


def _free_id(base: str, path: str) -> str:
    """The repo id for `path`: its own id if it is already tracked, else `base`, or base-2, -3... when another
    repo (a different folder with the same name) has it."""
    for r in store.all_repos():
        if Path(r.get("path", "")).resolve() == Path(path).resolve():
            return r["id"]
    taken = {r["id"] for r in store.all_repos()} | {store.GENERAL}
    rid, n = base, 2
    while rid in taken:
        rid, n = f"{base}-{n}", n + 1
    return rid


def _focus(path: str, wanted: str | None) -> str:
    """The branch checked out, or with a detached HEAD the remote's default (else main/master)."""
    if gitops._run(["git", "rev-parse", "-q", "--verify", "HEAD^{commit}"], cwd=path).returncode != 0:
        raise ValueError("the repo has no commits yet: commit something first, then add it")
    if wanted:
        return wanted
    cur = gitops.current_branch(path)
    if cur and cur != "HEAD":
        return cur
    head = gitops._run(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=path).stdout.strip()
    for b in ([head.split("/", 1)[1]] if "/" in head else []) + ["main", "master"]:
        if gitops.ref_exists(path, f"refs/heads/{b}"):
            return b
    raise ValueError("the repo has a detached HEAD and no main or master branch: pick its focus branch")


def slugify(text: str) -> str:
    text = (text or "").strip().lower()
    text = re.sub(r"[^a-z0-9._-]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text or "repo"


def parse_git_url(url: str) -> str:
    """Validate a git URL from any host and return it as given (trimmed). Raises ValueError.

    Accepted: http(s)://, ssh://, git://, file:// URLs; scp-like user@host:path (git@gitlab.com:g/p.git);
    and an absolute path to a repo or bare mirror on this machine. Nothing is appended, since some
    hosts (Azure DevOps, some Gitea setups) do not accept a ".git" that was not in the URL."""
    url = (url or "").strip()
    if not url:
        raise ValueError("git URL is required")
    if re.search(r"\s", url):
        raise ValueError(f"looks like not a git URL: {url!r}")
    if re.match(r"^(https?|ssh|git|file)://[^/]", url) or re.match(r"^file:///", url):
        return url
    if re.match(r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[^/\\].*", url):  # scp-like
        return url
    if os.path.isabs(url) and os.path.isdir(url):  # a repo or mirror on this machine
        return url
    if re.match(r"^[A-Za-z0-9.-]+\.[A-Za-z]{2,}/[^/]+/.+", url):  # github.com/org/repo without a scheme
        return "https://" + url
    raise ValueError(f"looks like not a git URL: {url!r}")


def repo_dir_for_url(watch: Path, url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path if parsed.scheme else url.split(":", 1)[-1] if "@" in url.split("/", 1)[0] else url
    name = re.sub(r"\.git$", "", path.rstrip("/").split("/")[-1]) or "clone"
    return os.path.join(str(watch), name)


def discover_from_watch_folders() -> list[dict]:
    """Scan configured watch folders for existing git repos and return repo dicts.

    Used on startup / when the user says 'move a repo into the watch folder'.
    """
    found: list[dict] = []
    for wf in WATCH_FOLDERS:
        if not wf.exists():
            continue
        for entry in sorted(Path(wf).iterdir()):
            if entry.is_dir() and gitops.is_git_repo(str(entry)):
                remotes = gitops.remotes(str(entry))
                focus = gitops.current_branch(str(entry))
                found.append({
                    "name": entry.name,
                    "path": str(entry),
                    "kind": "folder",
                    "focus_branch": focus,
                    "remote_url": remotes.get("origin"),
                    "upstreams": [
                        {
                            "name": name,
                            "url": url,
                            "branch": focus,
                            "enabled": True,
                        }
                        for name, url in remotes.items()
                    ],
                })
    return found


_adopt_lock = threading.Lock()
_last_adopt = 0.0


def adopt_watch_folders(force: bool = False) -> list[str]:
    """Start tracking git repos that were put into a watch folder by hand (ManagerFiles/Repos and the
    like): drop a clone in and it shows up. A repo the user removed from the list stays removed.
    Looks at most every 30 seconds unless forced; returns the ids it added."""
    global _last_adopt
    with _adopt_lock:
        if not force and time.time() - _last_adopt < 30:
            return []
        _last_adopt = time.time()
        tracked = {os.path.realpath(r["path"]) for r in store.all_repos() if r.get("path")}
        ignored = {os.path.realpath(p) for p in store.settings().get("ignored_repo_paths", [])}
        added = []
        for wf in WATCH_FOLDERS:
            try:
                entries = sorted(Path(wf).iterdir()) if Path(wf).is_dir() else []
            except OSError:
                continue
            for entry in entries:
                real = os.path.realpath(entry)
                if entry.name.startswith(".") or real in tracked or real in ignored or not entry.is_dir():
                    continue
                if not gitops.is_git_repo(str(entry)):
                    continue
                try:
                    added.append(add_repo(str(entry), None, None)["id"])
                    tracked.add(real)
                except Exception:
                    continue
        return added


def ignore_path(path: str | None) -> None:
    """Remember a repo the user removed, so the watch folder doesn't bring it back."""
    if not path:
        return
    with store.lock:
        paths = list(store.settings().get("ignored_repo_paths", []))
        if os.path.realpath(path) not in paths:
            paths.append(os.path.realpath(path))
        store.save_settings({"ignored_repo_paths": paths})


def unignore_path(path: str) -> None:
    real = os.path.realpath(path)
    with store.lock:
        paths = [p for p in store.settings().get("ignored_repo_paths", []) if p != real]
        if len(paths) != len(store.settings().get("ignored_repo_paths", [])):
            store.save_settings({"ignored_repo_paths": paths})


def add_repo(path: str | None, url: str | None, name: str | None,
             focus_branch: str | None = None, watch_dir: str | None = None) -> dict:
    """Add a repo by local path OR by git URL. Clones URL repos into a watch folder."""
    if path:
        if not gitops.is_git_repo(path):
            raise ValueError(f"not a git repo: {path}")
        p = Path(os.path.abspath(path)).resolve()
        unignore_path(str(p))
        remotes = gitops.remotes(str(p))
        if focus_branch and not gitops.ref_exists(str(p), f"refs/heads/{focus_branch}"):
            raise ValueError(f"{focus_branch!r} is not a branch in this repo")
        fb = _focus(str(p), focus_branch)
        rid = _free_id(slugify(name or p.name), str(p))
        repo = {
            "id": rid,
            "name": name or p.name,
            "path": str(p),
            "kind": "folder",
            "focus_branch": fb,
            "remote_url": remotes.get("origin"),
            "watch": True,
            "upstreams": [
                {"name": n, "url": u, "branch": fb, "enabled": True}
                for n, u in remotes.items()
            ],
        }
        repo["components"] = components.sync({**(store.get_repo(repo["id"]) or {}), **repo})
        repo["root_commits"] = sorted(gitops._run(["git", "rev-list", "--max-parents=0", "--all"], cwd=str(p)).stdout.split())[:5]
        return store.upsert_repo(repo)

    if url:
        norm = parse_git_url(url)
        wd = Path(watch_dir) if watch_dir else WATCH_FOLDERS[0]
        wd.mkdir(parents=True, exist_ok=True)
        dest = repo_dir_for_url(wd, norm)
        if not (os.path.exists(dest) and gitops.is_git_repo(dest)):
            gitops.clone_into(dest, norm)
        unignore_path(dest)
        remotes = gitops.remotes(dest)
        fb = _focus(dest, focus_branch)
        rid = _free_id(slugify(name or Path(dest).name), dest)
        repo = {
            "id": rid,
            "name": name or Path(dest).name,
            "path": dest,
            "kind": "url-cloned",
            "focus_branch": fb,
            "remote_url": norm,
            "watch": True,
            "upstreams": [
                {"name": n, "url": u, "branch": fb, "enabled": True}
                for n, u in remotes.items()
            ],
        }
        repo["components"] = components.sync({**(store.get_repo(repo["id"]) or {}), **repo})
        return store.upsert_repo(repo)

    raise ValueError("provide path= or url=")


def add_url(repo_id: str, remote_name: str, remote_url: str,
            focus_branch: str | None = None) -> dict | None:
    """Add a single upstream to an existing tracked repo (multi-upstream watching)."""
    repo = _get_repo(repo_id)
    if not repo:
        return None
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", remote_name or ""):
        raise ValueError("remote name may only use letters, digits, '.', '_' and '-'")
    remotes = gitops.remotes(repo["path"])
    remote_url = remote_url.replace(" (fetch)", "").replace(" (push)", "")
    focus = focus_branch or repo.get("focus_branch") or gitops.current_branch(repo["path"])
    if focus_branch and not gitops.valid_branch_name(repo["path"], focus_branch):
        raise ValueError(f"{focus_branch!r} is not a valid branch name")
    existing = remotes.get(remote_name)
    if existing and remote_url and existing != remote_url.strip():
        raise ValueError(f"remote {remote_name} already points to {existing}; pick another name")
    if not existing:
        if not remote_url or remote_url.startswith("-"):
            raise ValueError("enter the upstream's git URL")
        res = gitops._run(["git", "remote", "add", remote_name, remote_url], cwd=repo["path"])
        if res.returncode != 0:
            raise ValueError((res.stderr or res.stdout).strip() or "git remote add failed")
    up = {"name": remote_name, "url": existing or remote_url, "branch": focus, "enabled": True}
    with store.lock:
        repo["upstreams"] = [u for u in repo.get("upstreams", []) if u.get("name") != remote_name] + [up]
        _save_repo(repo)
    return repo


def remove_upstream(repo_id: str, remote_name: str) -> dict | None:
    """Remove an upstream (and drop its git remote) from a tracked repo."""
    repo = _get_repo(repo_id)
    if not repo:
        return None
    if remote_name not in {u.get("name") for u in repo.get("upstreams", [])}:
        return None
    gitops._run(["git", "remote", "remove", remote_name], cwd=repo["path"])
    with store.lock:
        repo["upstreams"] = [u for u in repo.get("upstreams", []) if u.get("name") != remote_name]
        _save_repo(repo)
    return repo


def set_focus_branch(repo_id: str, branch: str) -> dict | None:
    """Set the branch you work on. Each upstream keeps its own branch to compare against."""
    with store.lock:
        repo = _get_repo(repo_id)
        if not repo:
            return None
        if not gitops.valid_branch_name(repo["path"], branch) or \
                not gitops.ref_exists(repo["path"], f"refs/heads/{branch}"):
            raise ValueError(f"{branch!r} is not a branch in this repo")
        repo["focus_branch"] = branch
        _save_repo(repo)
    return repo


def remove_repo(repo_id: str) -> bool:
    repo = _get_repo(repo_id)
    if not repo:
        return False
    _save_repo({"id": repo_id, "deleted": True})
    return True


def set_watch(repo_id: str, enabled: bool) -> dict | None:
    repo = _get_repo(repo_id)
    if not repo:
        return None
    with store.lock:
        repo["watch"] = enabled
        _save_repo(repo)
    return repo


def get_repo(repo_id: str) -> dict | None:
    return store.get_repo(repo_id)


def _get_repo(repo_id: str) -> dict | None:
    return store.get_repo(repo_id)


def _save_repo(repo: dict) -> dict:
    from .store import save_repo
    return save_repo(repo)


def upstream_focus_repo(repo: dict, remote_name: str) -> dict | None:
    for up in repo.get("upstreams", []):
        if up.get("name") == remote_name:
            return up
    return None


def upstream_for_branch(repo: dict, upstream_url: str) -> dict | None:
    for up in repo.get("upstreams", []):
        if up.get("url") == upstream_url:
            return up
    return None


def repo_summary() -> list[dict]:
    """Per-repo summary for the list view, from refs already in each repo (no network).

    Repos are summarised in parallel: it is all read-only git, and each git call
    costs ~0.4s on Windows, so going one repo at a time took many seconds.
    """
    repos = store.snapshot(store.all_repos())
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(repos)))) as pool:
        return list(pool.map(_summary, repos))


def _link(url: str | None) -> str | None:
    """A remote's address to show: any login written into it is left out."""
    return re.sub(r"^([a-z+]+://)[^/@]*@", r"\1", url) if url else None


def _summary(repo: dict) -> dict:
    from . import repo_refs  # references.py imports this module
    ups, conflicts, error = [], [], None
    if not gitops.is_git_repo(repo["path"]):
        error = f"{repo['path']} is missing or no longer a git repository (moved or deleted?)"
    try:
        if error:
            raise RuntimeError(error)
        plan = upstream_check.build_merge_plan(
            repo["path"], repo["id"], repo["name"], repo.get("upstreams", []),
            focus_branch=repo.get("focus_branch"),
        )
        ups = [u.to_dict() for u in plan.upstreams]
        conflicts = plan.conflicts
    except Exception as e:
        error = str(e)
    commits = gitops.recent_commits(repo["path"], 1)
    return {
        "id": repo["id"],
        "name": repo.get("name"),
        "path": repo.get("path"),
        "kind": repo.get("kind"),
        "focus_branch": repo.get("focus_branch"),
        "watch": repo.get("watch", True),
        "behind": sum(u["behind"] for u in ups),
        "ahead": sum(u["ahead"] for u in ups),
        "conflicts": conflicts,
        "upstream_details": ups,
        "components": _component_summary(repo),
        "upstreams": [u["name"] for u in repo.get("upstreams", [])],
        # what the list shows as the repo's root: its link, then its upstreams and references
        "link": None if error else _link(gitops.remotes(repo["path"]).get("origin")),
        "upstream_links": [{"name": u["name"], "url": _link(u.get("url"))} for u in repo.get("upstreams", [])],
        "references": [{"path": r["path"], "url": _link(r["url"]), "state": r["state"], "missing": r["missing"]}
                       for r in repo_refs.items(repo["id"])],
        "last_commit": commits[0] if commits else None,
        "integration": repo.get("integration"),
        "groups": repo.get("groups") or [],
        "priority": repo.get("priority") or "normal",
        **({"dirty": st["dirty"], "dirty_tracked": st["tracked"]} if (st := (gitops.status_summary(repo["path"]) if not error else None)) else {"dirty": 0, "dirty_tracked": 0}),
        "error": error,
    }


def repo_by_path(path: str) -> dict | None:
    """The tracked repo at `path`, if any (so path-taking endpoints stay inside tracked repos)."""
    try:
        want = Path(path).resolve()
    except (OSError, ValueError):
        return None
    for r in store.all_repos():
        if Path(r["path"]).resolve() == want:
            return r
    return None


def _component_summary(repo: dict) -> list[dict]:
    """Per-component drift for the repo list (no network)."""
    try:
        return [{k: c.get(k) for k in ("name", "path", "status", "behind", "local", "enabled", "watched_changes")}
                for c in components.compare_all(repo, light=True)]
    except Exception as e:  # never break the list over one hub
        return [{"name": "components", "status": "error", "detail": str(e)}]


def get_watching_repos() -> list[dict]:
    return [r for r in store.all_repos() if r.get("watch", True)]


# ------------------------------------------------------------------ groups
def clean_groups(groups) -> list[str]:
    """Group names a repo belongs to ("glance", "studio", "work"): trimmed, lower-case, unique, at most 20."""
    if isinstance(groups, str):
        groups = groups.split(",")
    out = []
    for g in groups or []:
        if not isinstance(g, str):
            continue
        g = re.sub(r"\s+", "-", g.strip().lower())[:40]
        if g and re.fullmatch(r"[a-z0-9][a-z0-9._-]*", g) and g not in out:
            out.append(g)
    return out[:20]


def set_groups(repo_id: str, groups) -> dict | None:
    repo = _get_repo(repo_id)
    if not repo:
        return None
    with store.lock:
        repo["groups"] = clean_groups(groups)
        _save_repo(repo)
    return repo


def groups() -> dict[str, list[str]]:
    """Every group and the ids of its repos."""
    out: dict[str, list[str]] = {}
    for r in store.all_repos():
        for g in r.get("groups") or []:
            out.setdefault(g, []).append(r["id"])
    return dict(sorted(out.items()))


def in_group(repo: dict, group: str | None) -> bool:
    return not group or group in (repo.get("groups") or [])


# ------------------------------------------------------------------ fork parents from the forge
def link_fork_parents(apply: bool = False, forges=None) -> list[str]:
    """For each tracked clone whose origin is a fork on GitHub or Forgejo: make sure the fork's parent is
    one of its upstreams, compared on a branch the parent really has (its default branch unless the
    parent also has the focus branch). Before this, a clone of a fork only knew the remotes it was
    cloned with, and every upstream was compared on the focus branch's name.

    Dry run unless apply: returns one line per repo saying what it did or would do. Adding a git remote
    and changing which branch an upstream is compared on are the only changes; nothing is fetched,
    merged or pushed."""
    from . import forges as forges_mod
    forges = forges if forges is not None else forges_mod.configured()
    out = []
    verb = "added" if apply else "would add"
    for repo in store.all_repos():
        path = repo.get("path")
        if not path or not gitops.is_git_repo(path):
            continue
        remotes = gitops.remotes(path)
        hit = forges_mod.for_url(remotes.get("origin", ""), forges)
        if not hit:
            continue
        forge, ref = hit
        try:
            info = forge.get_repo(ref.owner, ref.name)
        except forges_mod.ForgeAPIError as e:
            out.append(f"{repo['id']}: can't read {ref}: {e}")
            continue
        if not info or not info.fork or not info.parent:
            continue
        parent_url = info.parent_clone_url or forge.clone_url(info.parent)
        parent_default = info.parent_default_branch
        try:
            parent_branches = {b.name for b in forge.list_branches(info.parent.owner, info.parent.name)}
        except forges_mod.ForgeAPIError:
            parent_branches = set()
        focus = repo.get("focus_branch") or ""
        branch = focus if focus in parent_branches else (parent_default or focus)
        existing = next((n for n, u in remotes.items()
                         if (r := forges_mod.for_url(u, forges)) and r[1] == info.parent), None)
        ups = repo.get("upstreams") or []
        if existing:
            up = next((u for u in ups if u.get("name") == existing), None)
            if up and up.get("branch") not in parent_branches and parent_branches and up.get("branch") != branch:
                out.append(f"{repo['id']}: upstream {existing} compared on {up.get('branch')}, which {info.parent.full_name} "
                           f"doesn't have: {'now' if apply else 'would be'} {branch}")
                if apply:
                    with store.lock:
                        r = store.get_repo(repo["id"])
                        for u in r.get("upstreams", []):
                            if u.get("name") == existing:
                                u["branch"] = branch
                        _save_repo(r)
            elif not up:
                out.append(f"{repo['id']}: {verb} {existing} ({info.parent.full_name}) as an upstream on {branch}")
                if apply:
                    with store.lock:
                        r = store.get_repo(repo["id"])
                        r["upstreams"] = r.get("upstreams", []) + [
                            {"name": existing, "url": remotes[existing], "branch": branch, "enabled": True}]
                        _save_repo(r)
            continue
        name = "upstream" if "upstream" not in remotes else f"upstream-{info.parent.owner.lower()}"
        out.append(f"{repo['id']}: {verb} remote {name} -> {parent_url} (fork parent), compared on {branch}")
        if apply:
            res = gitops._run(["git", "remote", "add", name, parent_url], cwd=path)
            if res.returncode != 0:
                out[-1] = f"{repo['id']}: git remote add {name} failed: {(res.stderr or '').strip()}"
                continue
            with store.lock:
                r = store.get_repo(repo["id"])
                r["upstreams"] = r.get("upstreams", []) + [{"name": name, "url": parent_url, "branch": branch, "enabled": True}]
                _save_repo(r)
    return out
