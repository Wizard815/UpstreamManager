"""A sandbox to try `upstream-manager repos` without touching real repos.

It starts two small Forgejo-compatible servers on 127.0.0.1 ("forgejo" and "codeberg"), each backed by
real bare git repos in a temporary folder, fills them with a made-up set of forks and mirrors, and points
the app at them (GitHub is left out). Only the parts of the Forgejo API the app uses are served, and
`merge-upstream`, `mirror-sync` and `push_mirrors-sync` really move the git refs.

    uv run python scripts/forge_sandbox.py demo            status, dry run, apply, status again
    uv run python scripts/forge_sandbox.py demo --old-forgejo
                                                            the same, on a server without merge-upstream
    uv run python scripts/forge_sandbox.py serve [--port 5077]
                                                            the same world, plus the web app: open /inventory

The world:
    demo/llama.cpp     fork of ggml/llama.cpp, 2 behind          -> fast-forward (Forgejo's merge-upstream)
    demo/whisper.cpp   fork of ggerganov/whisper.cpp, diverged   -> reported, never touched
    demo/TheRock       fork of ROCm/TheRock, level               -> nothing to do
    demo/hermes-agent  fork of nous/hermes-agent, 1 behind; codeberg pull-mirrors it
                                                              -> fast-forward, then the mirror is run
    demo/PLEX-ANIME    no upstream; push mirror to codeberg failing, codeberg copy behind -> run the push mirror
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

TOKEN = "sandbox-token"
ROOT_SRC = Path(__file__).resolve().parents[1] / "src"


def git(*args: str, cwd: Path | str | None = None, check: bool = True) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "Sandbox", "GIT_AUTHOR_EMAIL": "sandbox@example.invalid",
           "GIT_COMMITTER_NAME": "Sandbox", "GIT_COMMITTER_EMAIL": "sandbox@example.invalid",
           "GIT_TERMINAL_PROMPT": "0"}
    r = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.strip()


def now_iso(delta_hours: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=delta_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ one fake server
class FakeForge:
    def __init__(self, name: str, root: Path, user: str = "demo"):
        self.name, self.root, self.user = name, root, user
        self.repos: dict[tuple[str, str], dict] = {}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.log: list[str] = []

    def path(self, owner: str, name: str) -> Path:
        return self.root / owner / f"{name}.git"

    def file_url(self, owner: str, name: str) -> str:
        return self.path(owner, name).as_uri()

    def add(self, owner: str, name: str, **meta) -> Path:
        p = self.path(owner, name)
        p.parent.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "--bare", "-b", "main", str(p))
        self.repos[(owner, name)] = {"default_branch": "main", "fork_of": None, "mirror": None,
                                     "push_mirrors": [], **meta}
        return p

    def start(self) -> None:
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    # -- JSON shapes, as Forgejo answers them
    def branches(self, owner: str, name: str) -> dict[str, str]:
        out = git("for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads", cwd=self.path(owner, name))
        return dict(line.split(" ", 1) for line in out.splitlines() if line)

    def repo_json(self, owner: str, name: str, nested: bool = False) -> dict:
        m = self.repos[(owner, name)]
        j = {"owner": {"login": owner}, "name": name, "full_name": f"{owner}/{name}",
             "default_branch": m["default_branch"], "private": False, "archived": False,
             "empty": not self.branches(owner, name), "fork": bool(m["fork_of"]),
             "clone_url": self.file_url(owner, name), "html_url": f"{self.url}/{owner}/{name}",
             "updated_at": now_iso(), "description": m.get("description", ""),
             "mirror": bool(m["mirror"])}
        if m["mirror"]:
            j.update(original_url=m["mirror"]["original_url"], mirror_updated=m["mirror"]["updated"],
                     mirror_interval="8h0m0s")
        if m["fork_of"] and not nested:
            j["parent"] = self.repo_json(*m["fork_of"], nested=True)
        return j

    def _handler(self):
        forge = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def _send(self, code: int, body=None):
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _route(self, method: str):
                if self.headers.get("Authorization") != f"token {TOKEN}":
                    return self._send(401, {"message": "token is required"})
                parts = urlsplit(self.path)
                path = parts.path
                if not path.startswith("/api/v1/"):
                    return self._send(404, {"message": "not found"})
                path = path[len("/api/v1"):]
                page = int(dict(p.split("=", 1) for p in parts.query.split("&") if "=" in p).get("page", 1))
                try:
                    code, body = forge.dispatch(method, path, page, self._json())
                except Exception as e:   # a bug here should be visible, not a hang
                    code, body = 500, {"message": f"sandbox: {e}"}
                forge.log.append(f"{method} {path} -> {code}")
                self._send(code, body)

            def _json(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"null") if n else None

            def do_GET(self):
                self._route("GET")

            def do_POST(self):
                self._route("POST")

        return H

    def dispatch(self, method: str, path: str, page: int, body):
        if path == "/version":
            return 200, {"version": "sandbox (Forgejo API subset)"}
        if path == "/user":
            return 200, {"login": self.user}
        if path == "/user/repos" or (m := re.fullmatch(r"/users/([^/]+)/repos", path)):
            owner = self.user if path == "/user/repos" else unquote(m.group(1))
            items = [self.repo_json(o, n) for (o, n) in sorted(self.repos) if o == owner]
            return 200, items if page == 1 else []
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)(/.*)?", path)
        if not m:
            return 404, {"message": "not found"}
        owner, name, rest = unquote(m.group(1)), unquote(m.group(2)), unquote(m.group(3) or "")
        if (owner, name) not in self.repos:
            return 404, {"message": "repo not found"}
        meta = self.repos[(owner, name)]
        if rest == "" and method == "GET":
            return 200, self.repo_json(owner, name)
        if rest == "/branches":
            items = [{"name": b, "commit": {"id": s}} for b, s in sorted(self.branches(owner, name).items())]
            return 200, items if page == 1 else []
        if rest.startswith("/branches/"):
            sha = self.branches(owner, name).get(rest[len("/branches/"):])
            return (200, {"name": rest[10:], "commit": {"id": sha}}) if sha else (404, {"message": "no branch"})
        if rest.startswith("/compare/"):
            return self.compare(owner, name, rest[len("/compare/"):])
        if rest == "/push_mirrors":
            return 200, [{k: v for k, v in pm.items() if k != "push_to"} for pm in meta["push_mirrors"]]
        if method == "POST" and rest == "/merge-upstream":
            if os.environ.get("SANDBOX_OLD_FORGEJO"):
                return 404, {"message": "not found"}   # servers before merge-upstream existed
            return self.merge_upstream(owner, name, body or {})
        if method == "POST" and rest == "/mirror-sync":
            src = meta["mirror"]
            git("fetch", "-q", "--prune", src["fetch_from"], "+refs/heads/*:refs/heads/*", cwd=self.path(owner, name))
            src["updated"] = now_iso()
            return 200, None
        if method == "POST" and rest == "/push_mirrors-sync":
            for pm in meta["push_mirrors"]:
                git("push", "-q", pm["push_to"], "refs/heads/*:refs/heads/*", cwd=self.path(owner, name))
                pm.update(last_update=now_iso(), last_error="")
            return 200, None
        return 404, {"message": "not found"}

    def compare(self, owner: str, name: str, spec: str):
        base, _, head = spec.partition("...")
        head_owner, head_branch = (head.split(":", 1) if ":" in head else (owner, head))
        here = self.path(owner, name)
        other = next(((o, n) for (o, n) in self.repos if o == head_owner and n == name), None) or \
            next(((o, n) for (o, n) in self.repos if o == head_owner and self.repos[(owner, name)].get("fork_of") ==
                  (o, n)), None)
        if not other:
            return 404, {"message": "head repo not found"}
        git("fetch", "-q", str(self.path(*other)), f"+refs/heads/{head_branch}:refs/sandbox/compare", cwd=here)
        if base not in self.branches(owner, name):
            return 404, {"message": "no base branch"}
        n = git("rev-list", "--count", f"refs/heads/{base}..refs/sandbox/compare", cwd=here)
        return 200, {"total_commits": int(n), "commits": []}

    def merge_upstream(self, owner: str, name: str, body: dict):
        meta = self.repos[(owner, name)]
        if not meta["fork_of"]:
            return 422, {"message": "not a fork"}
        branch = body.get("branch") or meta["default_branch"]
        here, parent = self.path(owner, name), self.path(*meta["fork_of"])
        git("fetch", "-q", str(parent), f"+refs/heads/{branch}:refs/sandbox/upstream", cwd=here)
        new = git("rev-parse", "refs/sandbox/upstream", cwd=here)
        old = self.branches(owner, name).get(branch)
        if old and subprocess.run(["git", "merge-base", "--is-ancestor", old, new], cwd=here).returncode != 0:
            return 409, {"message": "the branch has diverged; ff_only refuses to merge"}
        git("update-ref", f"refs/heads/{branch}", new, *( [old] if old else []), cwd=here)
        return 200, {"merge_type": "fast-forward"}


# ------------------------------------------------------------------ the made-up world
def commit(work: Path, msg: str) -> None:
    f = work / "log.txt"
    f.write_text((f.read_text() if f.exists() else "") + msg + "\n")
    git("add", "log.txt", cwd=work)
    git("commit", "-q", "-m", msg, cwd=work)


def build_world(root: Path) -> tuple[FakeForge, FakeForge]:
    fj, cb = FakeForge("forgejo", root / "forgejo"), FakeForge("codeberg", root / "codeberg")
    work_root = root / "work"

    def seeded(forge: FakeForge, owner: str, name: str, n: int, **meta) -> Path:
        bare = forge.add(owner, name, **meta)
        w = work_root / f"{forge.name}-{owner}-{name}"
        git("clone", "-q", str(bare), str(w))
        git("checkout", "-q", "-b", "main", cwd=w)
        for i in range(n):
            commit(w, f"{name}: change {i + 1}")
        git("push", "-q", "origin", "main", cwd=w)
        return w

    def fork(forge: FakeForge, src: tuple[str, str], name: str | None = None) -> Path:
        name = name or src[1]
        bare = forge.add("demo", name, fork_of=src)
        git("fetch", "-q", str(forge.path(*src)), "+refs/heads/*:refs/heads/*", cwd=bare)
        w = work_root / f"{forge.name}-demo-{name}"
        git("clone", "-q", str(bare), str(w))
        return w

    def more(w: Path, n: int, what: str, branch: str = "main") -> None:
        for i in range(n):
            commit(w, f"{what} {i + 1}")
        git("push", "-q", "origin", f"HEAD:{branch}", cwd=w)

    # llama.cpp: upstream moves on by 2; the fork also keeps its own branch
    up = seeded(fj, "ggml", "llama.cpp", 3)
    fk = fork(fj, ("ggml", "llama.cpp"))
    git("checkout", "-q", "-b", "gfx906-fixes", cwd=fk)
    more(fk, 1, "gfx906 tuning", "gfx906-fixes")
    more(up, 2, "upstream feature")

    # whisper.cpp: both sides have new commits
    up = seeded(fj, "ggerganov", "whisper.cpp", 3)
    fk = fork(fj, ("ggerganov", "whisper.cpp"))
    more(fk, 1, "rocm build fix")
    more(up, 2, "upstream fix")

    # TheRock: level
    seeded(fj, "ROCm", "TheRock", 2)
    fork(fj, ("ROCm", "TheRock"))

    # hermes-agent: 1 behind, and codeberg pull-mirrors the fork
    up = seeded(fj, "nous", "hermes-agent", 2)
    fork(fj, ("nous", "hermes-agent"))
    mirror = cb.add("demo", "hermes-agent", mirror={"original_url": "", "fetch_from": "", "updated": now_iso(1)})
    git("fetch", "-q", str(fj.path("demo", "hermes-agent")), "+refs/heads/*:refs/heads/*", cwd=mirror)
    more(up, 1, "upstream tool")

    # PLEX-ANIME: only yours; its push mirror to codeberg is failing and the copy there is behind
    w = seeded(fj, "demo", "PLEX-ANIME", 2, description="Forgejo-only project")
    copy = cb.add("demo", "PLEX-ANIME")
    git("push", "-q", str(copy), "main", cwd=w)
    more(w, 1, "new episode list")

    fj.start()
    cb.start()
    # addresses are known only once the servers listen
    cb.repos[("demo", "hermes-agent")]["mirror"].update(original_url=f"{fj.url}/demo/hermes-agent",
                                                         fetch_from=str(fj.path("demo", "hermes-agent")))
    fj.repos[("demo", "PLEX-ANIME")]["push_mirrors"] = [{
        "remote_address": f"{cb.url}/demo/PLEX-ANIME", "interval": "8h0m0s", "last_update": now_iso(30),
        "last_error": "authentication required", "push_to": str(cb.path("demo", "PLEX-ANIME"))}]
    return fj, cb


def point_app_at(root: Path, fj: FakeForge, cb: FakeForge) -> None:
    """Environment for the app: sandbox state, the two forges, no GitHub."""
    os.environ.update({
        "UPSTREAM_STATE_FILE": str(root / "state" / "state.json"),
        "UPSTREAM_SECRETS_BACKEND": "file",
        "UPSTREAM_FORGE_CACHE": str(root / "forge-cache"),
        "UPSTREAM_FORGE_URL": fj.url, "UPSTREAM_FORGE_TOKEN": TOKEN,
        "UPSTREAM_EXTRA_FORGES": f"codeberg={cb.url}", "UPSTREAM_FORGE_TOKEN_CODEBERG": TOKEN,
        "UPSTREAM_GITHUB_CLI_TOKEN": "off", "UPSTREAM_HOME": str(root / "home"),
    })
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "home" / "Repos").mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(ROOT_SRC))
    from upstream_upkeep import forges
    # configured() as the app builds it, minus GitHub: the sandbox has no GitHub
    forges._cache = [f for f in forges.configured(refresh=True) if f.kind != "github"]


def demo(root: Path) -> int:
    fj, cb = build_world(root)
    point_app_at(root, fj, cb)
    from upstream_upkeep import repos_cli
    steps = [("repos forges", ["forges"]),
             ("repos status -v", ["status", "-v"]),
             ("repos sync  (dry run)", ["sync"]),
             ("repos sync --apply", ["sync", "--apply"]),
             ("repos status  (afterwards)", ["status", "-v"])]
    for title, argv in steps:
        print(f"\n{'=' * 78}\n$ upstream-manager {title}\n{'=' * 78}", flush=True)
        repos_cli.main(argv)
        sys.stdout.flush()
        sys.stderr.flush()
        time.sleep(0.2)
    # what the servers ended up with, checked straight from git
    print(f"\n{'=' * 78}\nbranch heads, read with git\n{'=' * 78}")
    for forge, owner, name, branch in [(fj, "demo", "llama.cpp", "main"), (fj, "ggml", "llama.cpp", "main"),
                                       (fj, "demo", "llama.cpp", "gfx906-fixes"),
                                       (fj, "demo", "whisper.cpp", "main"), (fj, "ggerganov", "whisper.cpp", "main"),
                                       (fj, "demo", "hermes-agent", "main"), (cb, "demo", "hermes-agent", "main"),
                                       (fj, "demo", "PLEX-ANIME", "main"), (cb, "demo", "PLEX-ANIME", "main")]:
        print(f"  {forge.name:9} {f'{owner}/{name}:{branch}':36} {forge.branches(owner, name).get(branch, '-')[:10]}")
    writes = [line for f in (fj, cb) for line in f.log if line.startswith("POST")]
    print("\nwrites the servers received:\n  " + "\n  ".join(writes or ["none"]))
    return 0


def serve(root: Path, port: int) -> int:
    fj, cb = build_world(root)
    point_app_at(root, fj, cb)
    from waitress import serve as waitress_serve
    from upstream_upkeep.app import flask_app as app
    print(f"sandbox forgejo  {fj.url}\nsandbox codeberg {cb.url}\napp              http://127.0.0.1:{port}/inventory",
          flush=True)
    waitress_serve(app, host="127.0.0.1", port=port)
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("cmd", choices=["demo", "serve"])
    p.add_argument("--port", type=int, default=5077)
    p.add_argument("--dir", help="where to build the sandbox (default: a new temporary folder)")
    p.add_argument("--old-forgejo", action="store_true",
                   help="answer merge-upstream with 404, as older servers do: the app then pushes with git")
    a = p.parse_args()
    if a.old_forgejo:
        os.environ["SANDBOX_OLD_FORGEJO"] = "1"
    root = Path(a.dir) if a.dir else Path(tempfile.mkdtemp(prefix="upstream-sandbox-"))
    root.mkdir(parents=True, exist_ok=True)
    print(f"sandbox in {root}", flush=True)
    return demo(root) if a.cmd == "demo" else serve(root, a.port)


if __name__ == "__main__":
    sys.exit(main())
