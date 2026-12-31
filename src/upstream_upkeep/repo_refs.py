"""Reference repos (or files) listed under a tracked repo.

The files live in the reference library (references.py); a repo only keeps the list of library
paths that belong to it, so one copy can sit under several repos.
"""
from __future__ import annotations

from . import gitops, references, store


def _paths(repo: dict) -> list[str]:
    return [p for p in repo.get("references") or [] if isinstance(p, str)]


def items(repo_id: str) -> list[dict]:
    repo = store.get_repo(repo_id)
    if not repo:
        return []
    out = []
    jobs = references.jobs()
    for rel in _paths(repo):
        folder = references.root() / rel
        url = None
        if (folder / ".git").exists():
            url = gitops._run(["git", "remote", "get-url", "origin"], cwd=str(folder)).stdout.strip() or None
        job = jobs.get(rel)
        out.append({"path": rel, "folder": str(folder), "url": url or (job or {}).get("url") or references.source_of(rel),
                    "state": (job or {}).get("state"), "error": (job or {}).get("error"),
                    "missing": not folder.exists()})
    return out


def _save(repo_id: str, paths: list[str]) -> None:
    with store.lock:
        store.get_repo(repo_id)["references"] = paths
        store.save_state()


def add(repo_id: str, url: str = "", path: str = "") -> dict:
    """List a reference under a repo: an item already in the library (path), or a git URL to clone
    into the library's folder for this repo."""
    repo = store.get_repo(repo_id)
    if not repo:
        raise references.RefError("no such repo")
    if path:
        rel = references.norm(path)
        references._p(rel)  # inside the library, and there
    elif url:
        folder = references._clean_name(repo.get("name") or repo["id"])
        if not (references.root() / folder).exists():
            references.mkdir("", folder)
        rel = references.clone(url, folder)["path"]
    else:
        raise references.RefError("give a git URL, or a path in the reference library")
    if not rel:
        raise references.RefError("pick one item, not the whole library")
    paths = _paths(repo)
    if rel not in paths:
        _save(repo_id, [*paths, rel])
    return {"path": rel}


def remove(repo_id: str, path: str) -> None:
    """Take it off the repo's list. The copy in the library stays."""
    repo = store.get_repo(repo_id)
    if repo:
        _save(repo_id, [p for p in _paths(repo) if p != path])


def prompt_block(repo_id: str) -> str:
    listed = [r for r in items(repo_id) if not r["missing"]]
    if not listed:
        return ""
    return ("Reference repositories and files for this repo (read them at these paths when the question is about them):\n"
            + "\n".join(f"- {r['folder']}" + (f" (from {r['url']})" if r["url"] else "") for r in listed))
