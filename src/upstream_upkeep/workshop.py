"""Workshop (Wizard815/workshop): run a command on a repo in a throwaway container, with no chat.

The repo's committed files (the current branch, pushed or not) are sent with the request, so the run
needs no network and no forge. Workshop limits this app by its own key
(UPSTREAM_WORKSHOP_URL, UPSTREAM_WORKSHOP_KEY, or Settings → Accounts).
"""
from __future__ import annotations

import base64
import subprocess

import requests

from . import credentials

MAX_UPLOAD = 30 * 1024 * 1024  # Workshop takes 32 MB of files at most
TIMEOUT = 60
DONE = {"passed", "failed", "error", "cancelled", "timeout"}


class WorkshopError(Exception):
    pass


def configured() -> bool:
    return bool(credentials.get("workshop_url").strip() and credentials.get("workshop_key").strip())


def _req(method: str, path: str, **kw) -> dict:
    if not configured():
        raise WorkshopError("Workshop isn't set up: add its address and this app's key in Settings → Accounts")
    url = credentials.get("workshop_url").strip().rstrip("/")
    try:
        r = requests.request(method, url + path, timeout=TIMEOUT, allow_redirects=False,
                             headers={"Authorization": f"Bearer {credentials.get('workshop_key').strip()}"}, **kw)
    except requests.RequestException as e:
        raise WorkshopError(f"can't reach Workshop at {url}: check that its container is running") from e
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 300:
        raise WorkshopError(f"Workshop said no: {data.get('error') or r.status_code}")
    return data


def _archive(repo_path: str) -> str:
    """The checked-out branch's committed files as a base64 tar.gz."""
    r = subprocess.run(["git", "-C", repo_path, "archive", "--format=tar.gz", "HEAD"], capture_output=True, timeout=300)
    if r.returncode != 0:
        raise WorkshopError("can't pack the repo: " + r.stderr.decode(errors="replace")[-300:])
    if len(r.stdout) > MAX_UPLOAD:
        raise WorkshopError(f"the repo is {len(r.stdout) >> 20} MB packed; Workshop takes {MAX_UPLOAD >> 20} MB here")
    return base64.b64encode(r.stdout).decode()


def _view(data: dict) -> dict:
    run = data.get("run") or {}
    base = credentials.get("workshop_url").strip().rstrip("/")
    return {"ok": True, "run": run.get("id"), "status": run.get("state"), "done": run.get("state") in DONE,
            "exit_code": run.get("exit_code"), "error_text": run.get("error"), "output": data.get("log_tail") or "",
            "url": base + data["link"] if data.get("link") else None}


def start(repo: dict, command: str, image: str = "", packages: str = "", network: bool = False, minutes: int = 15) -> dict:
    if not (command or "").strip():
        raise WorkshopError("give the command to run, e.g. make test")
    wanted = [p for p in (packages or "").split() if p]
    if wanted and not network:
        raise WorkshopError("installing packages needs the network: turn it on for this run, or use an image that has them")
    spec = {"title": f"Upstream Manager: {repo.get('name') or repo['id']}"[:120], "command": command,
            "files_b64": {"repo.tar.gz": _archive(repo["path"])},
            "setup": "mkdir -p /work/repo && tar -xzf /work/repo.tar.gz -C /work/repo && rm /work/repo.tar.gz",
            "network": bool(network), "minutes": max(1, min(int(minutes), 120))}
    if image.strip():
        spec["image"] = image.strip()
    if wanted:
        spec["packages"] = wanted
    # the run script starts in /work (the repo isn't there until setup has unpacked it)
    spec["command"] = "cd /work/repo && " + command
    return _view(_req("POST", "/api/runs", json=spec))


def status(run_id: str) -> dict:
    if not run_id.replace("-", "").replace("_", "").isalnum():
        raise WorkshopError("bad run id")
    return _view(_req("GET", f"/api/runs/{run_id}"))
