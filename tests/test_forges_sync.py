"""The forge layer (GitHub + Forgejo/Gitea backends), the inventory, and the fork sync.

Backends are tested against a fake HTTP transport; the inventory and sync against an
in-memory forge; the git cache against real local repos. Live checks at the end:

  UPSTREAM_LIVE_GITHUB=1                 read-only status of your own GitHub repos (token or `gh auth token`)
  FORGE_TEST_URL + FORGE_TEST_TOKEN      read-only listing on a real Forgejo/Gitea
"""
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from conftest import commit_file, git

from upstream_upkeep import inventory, sync
from upstream_upkeep.forges import (ActionResult, BranchInfo, Compare, Forge, ForgeAPIError, PushMirror,
                                    RepoInfo, RepoRef, gitcache)
from upstream_upkeep.forges.gitea import Gitea
from upstream_upkeep.forges.github import GitHub


# ------------------------------------------------------------------ fake HTTP
class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.content = b"" if body is None else json.dumps(body).encode()
        self.text = self.content.decode()

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeHTTP:
    """routes: [(METHOD, regex on the URL path, handler or Resp)]; records every call."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, headers=None, params=None, json=None, timeout=None):
        path = re.sub(r"^https?://[^/]+", "", url)
        self.calls.append((method, path, params, json))
        for m, pat, out in self.routes:
            if m == method and re.fullmatch(pat, path):
                return out(params or {}, json) if callable(out) else out
        return Resp(404, {"message": "Not Found"})

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


def gh_repo(owner, name, fork=False, parent=None, default="main"):
    r = {"name": name, "full_name": f"{owner}/{name}", "owner": {"login": owner}, "default_branch": default,
         "private": False, "archived": False, "fork": fork, "size": 10, "pushed_at": "2026-12-01T00:00:00Z",
         "clone_url": f"https://github.com/{owner}/{name}.git", "html_url": f"https://github.com/{owner}/{name}"}
    if parent:
        r["parent"] = gh_repo(*parent)
    return r


# ------------------------------------------------------------------ GitHub backend
def test_github_lists_own_repos_across_pages_and_fills_in_fork_parents():
    page1 = [gh_repo("me", f"r{i}") for i in range(100)]
    page2 = [gh_repo("me", "llama.cpp", fork=True)]

    def user_repos(params, _):
        return Resp(200, page1 if params["page"] == 1 else page2)
    http = FakeHTTP([
        ("GET", "/user", Resp(200, {"login": "me"})),
        ("GET", "/user/repos", user_repos),
        ("GET", "/repos/me/llama.cpp", Resp(200, gh_repo("me", "llama.cpp", True, ("ggml-org", "llama.cpp", False, None, "master")))),
    ])
    repos = GitHub("tok", send=http).list_repos()
    assert len(repos) == 101
    fork = repos[-1]
    assert fork.fork and fork.parent == RepoRef("github", "ggml-org", "llama.cpp")
    assert fork.parent_default_branch == "master"
    assert http.calls[1][2]["affiliation"] == "owner"


def test_github_compare_across_a_fork_network():
    http = FakeHTTP([("GET", r"/repos/me/llama.cpp/compare/ggml-org:master\.\.\.gfx906",
                      Resp(200, {"ahead_by": 3, "behind_by": 40, "merge_base_commit": {"sha": "m"},
                                 "base_commit": {"sha": "b"}, "commits": [{"sha": "h"}]}))])
    c = GitHub("tok", send=http).compare(RepoRef("github", "ggml-org", "llama.cpp"), "master",
                                         RepoRef("github", "me", "llama.cpp"), "gfx906")
    assert (c.ahead, c.behind, c.state, c.merge_base) == (3, 40, "diverged", "m")


def test_github_compare_refuses_other_forges():
    gh = GitHub("tok", send=FakeHTTP([]))
    assert gh.compare(RepoRef("forgejo", "a", "b"), "main", RepoRef("github", "me", "b"), "main") is None


def test_github_fast_forward_never_forces_and_reports_a_refusal():
    http = FakeHTTP([("PATCH", r"/repos/me/x/git/refs/heads/main", Resp(200, {}))])
    res = GitHub("tok", send=http).fast_forward(RepoRef("github", "me", "x"), "main", "abc1234")
    assert res.ok and res.action == "fast-forward"
    assert http.calls[0][3] == {"sha": "abc1234", "force": False}
    http = FakeHTTP([("PATCH", r".*", Resp(422, {"message": "Update is not a fast forward"}))])
    res = GitHub("tok", send=http).fast_forward(RepoRef("github", "me", "x"), "main", "abc1234")
    assert not res.ok and res.action == "refused"


def test_github_rate_limit_and_auth_errors_read_plainly():
    http = FakeHTTP([("GET", "/user", Resp(401, {"message": "Bad credentials"}))])
    with pytest.raises(ForgeAPIError, match="401"):
        GitHub("bad", send=http).whoami()
    http = FakeHTTP([("GET", r"/repos/a/b", Resp(403, {"message": "x"}, {"X-RateLimit-Remaining": "0"}))])
    with pytest.raises(ForgeAPIError, match="rate limit"):
        GitHub("", send=http).get_repo("a", "b")


def test_github_without_token_says_how_to_get_one():
    with pytest.raises(ForgeAPIError, match="gh auth login"):
        GitHub("", send=FakeHTTP([])).whoami()


# ------------------------------------------------------------------ Gitea / Forgejo backend
def fj_repo(owner, name, **kw):
    r = {"name": name, "owner": {"login": owner}, "default_branch": kw.get("default", "main"), "private": True,
         "archived": False, "empty": False, "fork": bool(kw.get("parent")), "mirror": bool(kw.get("source")),
         "original_url": kw.get("source", ""), "mirror_updated": kw.get("updated", "2026-12-11T00:00:00Z"),
         "mirror_interval": "8h0m0s", "clone_url": f"http://forgejo:3000/{owner}/{name}.git",
         "html_url": f"http://forgejo:3000/{owner}/{name}"}
    if kw.get("parent"):
        r["parent"] = fj_repo(*kw["parent"])
    return r


def test_gitea_knows_its_urls_under_every_address():
    f = Gitea("http://forgejo:3000", "t", hosts=["192.168.20.5:3030"], send=FakeHTTP([]))
    assert f.owns_url("http://192.168.20.5:3030/wiz/PLEX-ANIME.git") == RepoRef("forgejo", "wiz", "PLEX-ANIME")
    assert f.owns_url("git@forgejo:wiz/argos.git") == RepoRef("forgejo", "wiz", "argos")
    assert f.owns_url("ssh://git@192.168.20.5:2222/wiz/argos.git") == RepoRef("forgejo", "wiz", "argos")
    assert f.owns_url("http://192.168.20.5:8080/wiz/argos") is None
    assert f.owns_url("https://github.com/wiz/argos") is None
    env = f.git_auth_env()
    assert env["GIT_CONFIG_COUNT"] == "4" and all("github" not in v for v in env.values())


def test_gitea_lists_repos_with_parents_and_mirrors():
    def user_repos(params, _):
        return Resp(200, [fj_repo("wiz", "PLEX-ANIME"),
                          fj_repo("wiz", "hermes-agent", source="https://github.com/Wizard815/hermes-agent.git"),
                          fj_repo("wiz", "argos-fork", parent=("base", "argos"))] if params["page"] == 1 else [])
    http = FakeHTTP([("GET", "/api/v1/user", Resp(200, {"login": "wiz"})), ("GET", "/api/v1/user/repos", user_repos)])
    repos = {r.ref.name: r for r in Gitea("http://forgejo:3000", "t", send=http).list_repos()}
    assert repos["hermes-agent"].mirror and repos["hermes-agent"].mirror_source.startswith("https://github.com")
    assert repos["argos-fork"].parent == RepoRef("forgejo", "base", "argos")
    assert not repos["PLEX-ANIME"].fork


def test_gitea_compare_counts_both_ways():
    http = FakeHTTP([
        ("GET", r"/api/v1/repos/base/argos/compare/main\.\.\.wiz:main", Resp(200, {"total_commits": 2, "commits": []})),
        ("GET", r"/api/v1/repos/wiz/argos/compare/main\.\.\.base:main", Resp(200, {"total_commits": 7, "commits": []})),
    ])
    c = Gitea("http://forgejo:3000", "t", send=http).compare(RepoRef("forgejo", "base", "argos"), "main",
                                                             RepoRef("forgejo", "wiz", "argos"), "main")
    assert (c.ahead, c.behind, c.state) == (2, 7, "diverged")


def test_gitea_compare_on_an_old_server_hands_over_to_git():
    c = Gitea("http://forgejo:3000", "t", send=FakeHTTP([])).compare(
        RepoRef("forgejo", "a", "b"), "main", RepoRef("forgejo", "c", "b"), "main")
    assert c is None


def test_gitea_fast_forward_asks_ff_only_and_falls_back_when_unsupported():
    http = FakeHTTP([("POST", r"/api/v1/repos/wiz/argos/merge-upstream", Resp(200, {"merge_type": "fast-forward"}))])
    res = Gitea("http://forgejo:3000", "t", send=http).fast_forward(RepoRef("forgejo", "wiz", "argos"), "main", "abc")
    assert res.ok and http.calls[0][3] == {"branch": "main", "ff_only": True}
    f = Gitea("http://forgejo:3000", "t", send=FakeHTTP([]))
    assert f.fast_forward(RepoRef("forgejo", "wiz", "argos"), "main", "abc").action == "unsupported"
    assert f.fast_forward(RepoRef("forgejo", "wiz", "argos"), "main", "abc").action == "unsupported"
    assert len(f.http.send.calls) == 1   # remembered: no second try


def test_gitea_mirror_sync_picks_pull_or_push():
    http = FakeHTTP([
        ("GET", r"/api/v1/repos/wiz/m", Resp(200, fj_repo("wiz", "m", source="https://github.com/a/m.git"))),
        ("POST", r"/api/v1/repos/wiz/m/mirror-sync", Resp(200, None)),
        ("GET", r"/api/v1/repos/wiz/p", Resp(200, fj_repo("wiz", "p"))),
        ("GET", r"/api/v1/repos/wiz/p/push_mirrors", Resp(200, [{"remote_address": "https://github.com/a/p.git"}])),
        ("POST", r"/api/v1/repos/wiz/p/push_mirrors-sync", Resp(200, None)),
    ])
    f = Gitea("http://forgejo:3000", "t", send=http)
    assert f.mirror_sync(RepoRef("forgejo", "wiz", "m")).ok
    assert f.mirror_sync(RepoRef("forgejo", "wiz", "p")).ok
    assert [c[1] for c in http.writes()] == ["/api/v1/repos/wiz/m/mirror-sync", "/api/v1/repos/wiz/p/push_mirrors-sync"]


# ------------------------------------------------------------------ an in-memory forge for inventory + sync
class MemForge(Forge):
    def __init__(self, id, kind, web, repos, branches, compares=None, push=None):
        super().__init__(id, web)
        self.kind = kind
        self.repos = {str(r.ref): r for r in repos}
        self.branches = branches            # {"owner/name": {branch: sha}}
        self.compares = compares or {}      # {(base_full, base_branch, head_full, head_branch): (ahead, behind)}
        self.push = push or {}
        self.writes = []

    def whoami(self):
        return "me"

    def owns_url(self, url):
        m = re.match(re.escape(self.web_url) + r"/([^/]+)/([^/]+?)(?:\.git)?$", url or "")
        return RepoRef(self.id, m.group(1), m.group(2)) if m else None

    def list_repos(self, owner=None):
        return [r for r in self.repos.values() if r.ref.owner == (owner or "me")]

    def get_repo(self, owner, name):
        return self.repos.get(f"{self.id}:{owner}/{name}")

    def list_branches(self, owner, name):
        return [BranchInfo(n, s) for n, s in self.branches.get(f"{owner}/{name}", {}).items()]

    def compare(self, base, bb, head, hb):
        hit = self.compares.get((base.full_name, bb, head.full_name, hb))
        return Compare(*hit) if hit else None

    def push_mirrors(self, owner, name):
        return self.push.get(f"{owner}/{name}", [])

    def fast_forward(self, ref, branch, sha):
        self.writes.append(("ff", str(ref), branch, sha))
        return ActionResult(True, "fast-forward", "moved")

    def mirror_sync(self, ref):
        self.writes.append(("mirror", str(ref)))
        return ActionResult(True, "mirror-sync", "ran")


def info(forge, owner, name, **kw):
    web = "https://github.com" if forge == "github" else "http://forgejo:3000"
    return RepoInfo(ref=RepoRef(forge, owner, name), default_branch=kw.pop("default", "main"),
                    clone_url=f"{web}/{owner}/{name}.git", **kw)


@pytest.fixture
def world():
    """GitHub: a fork of ggml-org/llama.cpp with a gfx906 fork-sync branch, a fork that diverged, an original;
    Forgejo: a pull mirror of the GitHub fork, a Forgejo-only repo, and a same-name copy of the original."""
    gh = MemForge("github", "github", "https://github.com", [
        info("github", "me", "llama.cpp", fork=True, parent=RepoRef("github", "ggml-org", "llama.cpp"),
             parent_default_branch="master", default="master"),
        info("github", "me", "hermes-agent", fork=True, parent=RepoRef("github", "nous", "hermes-agent"),
             parent_default_branch="main"),
        info("github", "me", "argos"),
    ], branches={
        "me/llama.cpp": {"master": "a1", "gfx906": "g1", "my-work": "w1"},
        "ggml-org/llama.cpp": {"master": "a2", "gfx906": "g1"},
        "me/hermes-agent": {"main": "h1"},
        "nous/hermes-agent": {"main": "h2"},
        "me/argos": {"main": "x1"},
    }, compares={
        ("ggml-org/llama.cpp", "master", "me/llama.cpp", "master"): (0, 12),
        ("nous/hermes-agent", "main", "me/hermes-agent", "main"): (25, 300),
    })
    fj = MemForge("forgejo", "gitea", "http://forgejo:3000", [
        info("forgejo", "me", "llama.cpp", mirror=True, mirror_source="https://github.com/me/llama.cpp.git",
             mirror_updated=datetime.now(timezone.utc).isoformat(), mirror_interval="8h0m0s", default="master"),
        info("forgejo", "me", "PLEX-ANIME"),
        info("forgejo", "me", "argos"),
    ], branches={"me/llama.cpp": {"master": "a1"}, "me/PLEX-ANIME": {"main": "p1"}, "me/argos": {"main": "x1"}})
    return [gh, fj]


def test_inventory_joins_copies_and_finds_upstreams(world):
    records, errors = inventory.build(world, local=[])
    assert not errors
    by = {r.key: r for r in records}
    assert set(by) == {"llama.cpp", "hermes-agent", "argos", "plex-anime"}
    llama = by["llama.cpp"]
    assert [str(c.ref) for c in llama.copies] == ["github:me/llama.cpp", "forgejo:me/llama.cpp"]
    assert llama.relation == "on forgejo + github (pull mirror)"
    assert llama.upstream.source == "fork" and llama.upstream.ref == RepoRef("github", "ggml-org", "llama.cpp")
    assert str(llama.fork_copy.ref) == "github:me/llama.cpp"
    assert by["plex-anime"].relation == "forgejo only"
    assert by["argos"].relation == "on forgejo + github (not mirrored)"
    assert any("same name" in link for link in by["argos"].links)


def test_inventory_joins_a_local_clone_to_its_copies(world, tmp_path):
    local = [{"id": "argos", "path": str(tmp_path), "upstreams": [], "focus_branch": "main",
              "remotes": {"origin": "https://github.com/me/argos.git", "forge": "http://forgejo:3000/me/argos.git"}}]
    records, _ = inventory.build(world, local=local)
    argos = next(r for r in records if r.key == "argos")
    assert argos.local and argos.local[0]["id"] == "argos"
    assert "local" in argos.where


def test_status_plans_fast_forwards_only_for_branches_that_are_just_behind(world):
    records, _ = inventory.build(world, local=[])
    st = {s.record.key: s for s in sync.report(records, world)}
    llama = st["llama.cpp"]
    pairs = {p.fork_branch: p for p in llama.pairs}
    assert pairs["master"].state == "behind" and pairs["master"].behind == 12
    assert pairs["gfx906"].state == "up-to-date" and pairs["gfx906"].via == "sha"   # same sha: no compare at all
    assert "my-work" not in pairs and llama.own_branches == ["my-work"]
    assert [a["action"] for a in llama.actions] == ["fast-forward"]
    herm = st["hermes-agent"]
    assert herm.pairs[0].state == "diverged" and herm.pairs[0].action == "needs-merge"
    assert herm.actions == [] and herm.needs == "diverged"
    assert st["plex-anime"].needs == "ok" and st["argos"].copies_agree["state"] == "up-to-date"
    assert all(not f.writes for f in world)      # planning writes nothing


def test_apply_fast_forwards_then_runs_the_mirror_of_the_fork(world):
    records, _ = inventory.build(world, local=[])
    statuses = sync.report(records, world)
    done = sync.apply(statuses, world)
    gh, fj = world
    assert gh.writes == [("ff", "github:me/llama.cpp", "master", "a2")]
    assert fj.writes == [("mirror", "forgejo:me/llama.cpp")]
    assert {d["action"] for d in done} == {"fast-forward", "mirror-sync"}
    assert all(d["result"]["ok"] for d in done)


def test_archived_forks_are_reported_but_never_synced(world):
    gh = world[0]
    gh.repos["github:me/llama.cpp"].archived = True
    records, _ = inventory.build(world, local=[])
    llama = next(s for s in sync.report(records, world) if s.record.key == "llama.cpp")
    assert not llama.actions and "archived" in llama.pairs[0].detail


def test_hand_set_pairs_compare_a_fork_branch_with_another_upstream_branch(world):
    world[0].compares[("ggml-org/llama.cpp", "master", "me/llama.cpp", "gfx906")] = (4, 9)
    records, _ = inventory.build(world, local=[])
    st = sync.status(next(r for r in records if r.key == "llama.cpp"), world,
                     {"github:me/llama.cpp": {"gfx906": "master"}})
    p = next(p for p in st.pairs if p.fork_branch == "gfx906")
    assert (p.upstream_branch, p.state, p.ahead, p.behind) == ("master", "diverged", 4, 9)


def test_a_stale_pull_mirror_gets_a_mirror_sync(world):
    world[1].repos["forgejo:me/llama.cpp"].mirror_updated = "2026-01-01T00:00:00Z"
    records, _ = inventory.build(world, local=[])
    st = next(s for s in sync.report(records, world) if s.record.key == "llama.cpp")
    assert any(a["action"] == "mirror-sync" for a in st.actions)
    assert any("pull mirror" in n for n in st.mirror_notes)


def test_render_is_plain_ascii(world):
    records, _ = inventory.build(world, local=[])
    text = sync.render(sync.report(records, world), verbose=True)
    text.encode("ascii")
    assert "llama.cpp" in text and "fast-forward" in text


def test_one_broken_repo_does_not_stop_the_report(world):
    def boom(*a):
        raise ForgeAPIError("forge 500: boom", 500)
    world[0].list_branches = boom
    records, _ = inventory.build(world, local=[])
    statuses = sync.report(records, world)
    assert next(s for s in statuses if s.record.key == "llama.cpp").needs == "errors"
    assert next(s for s in statuses if s.record.key == "plex-anime").needs == "ok"


def test_a_forge_that_is_down_is_an_error_not_a_crash(world):
    def down(owner=None):
        raise ForgeAPIError("can't reach forge forgejo")
    world[1].list_repos = down
    records, errors = inventory.build(world, local=[])
    assert errors == ["forgejo: can't reach forge forgejo"]
    assert {r.key for r in records} == {"llama.cpp", "hermes-agent", "argos"}


# ------------------------------------------------------------------ the git cache (real repos, file URLs)
@pytest.fixture
def cache(monkeypatch, tmp_path):
    monkeypatch.setenv("UPSTREAM_FORGE_CACHE", str(tmp_path / "cache"))


def _bare_pair(tmp_path):
    """An upstream and a fork (bare), plus a work clone of each to make commits."""
    up_w = tmp_path / "up_w"
    up_w.mkdir()
    git(up_w, "init", "-q", "-b", "main")
    git(up_w, "config", "user.email", "t@t.t")
    git(up_w, "config", "user.name", "T")
    commit_file(up_w, "a.txt", "1\n", "base")
    up = tmp_path / "up.git"
    fork = tmp_path / "fork.git"
    git(tmp_path, "clone", "-q", "--bare", str(up_w), str(up))
    git(tmp_path, "clone", "-q", "--bare", str(up), str(fork))
    git(up_w, "remote", "add", "bare", str(up))
    return up_w, up, fork


def test_git_cache_compares_and_fast_forwards_without_force(cache, tmp_path):
    up_w, up, fork = _bare_pair(tmp_path)
    for i in range(3):
        commit_file(up_w, "a.txt", f"{i}\n", f"up {i}")
    git(up_w, "push", "-q", "bare", "main")
    c = gitcache.compare("t", up.as_uri(), "main", fork.as_uri(), "main")
    assert (c.ahead, c.behind, c.state, c.via) == (0, 3, "behind", "git")
    res = gitcache.push_fast_forward("t", up.as_uri(), "main", fork.as_uri(), "main", expect_sha=c.base_sha)
    assert res.ok and res.action == "fast-forward"
    assert git(fork, "rev-parse", "main") == git(up, "rev-parse", "main")


def test_git_cache_refuses_to_fast_forward_a_diverged_fork(cache, tmp_path):
    up_w, up, fork = _bare_pair(tmp_path)
    commit_file(up_w, "a.txt", "up\n", "upstream change")
    git(up_w, "push", "-q", "bare", "main")
    fork_w = tmp_path / "fork_w"
    git(tmp_path, "clone", "-q", str(fork), str(fork_w))
    git(fork_w, "config", "user.email", "t@t.t")
    git(fork_w, "config", "user.name", "T")
    commit_file(fork_w, "mine.txt", "x\n", "my change")
    git(fork_w, "push", "-q", "origin", "main")
    before = git(fork, "rev-parse", "main")
    c = gitcache.compare("d", up.as_uri(), "main", fork.as_uri(), "main")
    assert c.state == "diverged"
    res = gitcache.push_fast_forward("d", up.as_uri(), "main", fork.as_uri(), "main")
    assert not res.ok and "needs a merge" in res.detail
    assert git(fork, "rev-parse", "main") == before


def test_git_cache_says_which_side_lacks_the_branch(cache, tmp_path):
    _, up, fork = _bare_pair(tmp_path)
    assert gitcache.compare("m", up.as_uri(), "nope", fork.as_uri(), "main") == "upstream: no branch nope"


def test_git_cache_refuses_when_upstream_moved_since_the_plan(cache, tmp_path):
    up_w, up, fork = _bare_pair(tmp_path)
    commit_file(up_w, "a.txt", "2\n", "up")
    git(up_w, "push", "-q", "bare", "main")
    res = gitcache.push_fast_forward("p", up.as_uri(), "main", fork.as_uri(), "main", expect_sha="deadbeef")
    assert not res.ok and "moved since the plan" in res.detail


# ------------------------------------------------------------------ the CLI and the API
def test_cli_status_and_sync_dry_run(world, monkeypatch, capsys):
    from upstream_upkeep import forges, repos_cli
    monkeypatch.setattr(forges, "configured", lambda refresh=False: world)
    monkeypatch.setattr(inventory, "local_repos", lambda: [])
    assert repos_cli.main(["status", "--needs", "behind"]) == 0
    out = capsys.readouterr().out
    assert "llama.cpp" in out and "PLEX-ANIME" not in out
    assert repos_cli.main(["sync"]) == 0
    out = capsys.readouterr().out
    assert "Dry run: 1 action(s) planned" in out
    assert all(not f.writes for f in world)


def test_api_inventory_and_sync_apply_is_the_users_alone(world, monkeypatch, client):
    from upstream_upkeep import forges
    monkeypatch.setattr(forges, "configured", lambda refresh=False: world)
    monkeypatch.setattr(inventory, "local_repos", lambda: [])
    r = client.get("/api/inventory?refresh=1").get_json()
    assert r["ok"] and r["dry_run"] and {s["key"] for s in r["statuses"]} >= {"llama.cpp", "plex-anime"}
    r = client.post("/api/inventory/sync", json={"apply": True}, headers={"X-Upstream-Client": "agent"})
    assert r.status_code == 403 and all(not f.writes for f in world)
    r = client.post("/api/inventory/sync", json={}).get_json()
    assert r["dry_run"] and r["applied"] == [] and all(not f.writes for f in world)
    r = client.post("/api/inventory/sync", json={"apply": True}).get_json()
    assert not r["dry_run"] and world[0].writes
    page = client.get("/inventory")      # the built React app, with its assets pointed at static/repos-app
    assert page.status_code == 200 and b'<div id="root">' in page.data
    assert b'<base href="/static/repos-app/" />' in page.data
    asset = re.search(rb'src="\./(assets/[^"]+\.js)"', page.data).group(1).decode()
    assert client.get(f"/static/repos-app/{asset}").status_code == 200
    proxied = client.get("/inventory", headers={"X-Upstream-Base": "/upstream"}).data
    assert b'content="/upstream"' in proxied and b'<base href="/upstream/static/repos-app/" />' in proxied


def test_link_fork_parents_adds_the_parent_as_upstream(world, repos, monkeypatch):
    from upstream_upkeep import forges, registry, store
    _, mine = repos
    git(mine, "remote", "set-url", "origin", "https://github.com/me/llama.cpp.git")
    git(mine, "branch", "-m", "master")
    store.upsert_repo({"id": "llama", "name": "llama.cpp", "path": str(mine), "kind": "folder", "focus_branch": "gfx906",
                       "upstreams": [{"name": "origin", "url": "https://github.com/me/llama.cpp.git", "branch": "gfx906"}]})
    monkeypatch.setattr(forges, "configured", lambda refresh=False: world)
    lines = registry.link_fork_parents(apply=False)
    assert lines == ["llama: would add remote upstream -> https://github.com/ggml-org/llama.cpp.git (fork parent), compared on gfx906"]
    assert "upstream" not in git(mine, "remote").split()
    registry.link_fork_parents(apply=True)
    assert "upstream" in git(mine, "remote").split()
    up = next(u for u in store.get_repo("llama")["upstreams"] if u["name"] == "upstream")
    assert up["branch"] == "gfx906"     # the parent has gfx906 too; else it would be its default, master


# ------------------------------------------------------------------ live (opt-in)
@pytest.mark.skipif(not os.environ.get("UPSTREAM_LIVE_GITHUB"), reason="set UPSTREAM_LIVE_GITHUB=1 for a live read-only run")
def test_live_github_status_is_read_only(monkeypatch, tmp_path):
    monkeypatch.setenv("UPSTREAM_FORGE_CACHE", str(tmp_path / "cache"))
    from upstream_upkeep import forges
    gh = forges.GitHub(forges._github_token())
    res = sync.run(dry_run=True, forges=[gh], local=[], branches="default")
    assert res["statuses"] and not res["applied"]
    assert any(s.record.upstream for s in res["statuses"])


@pytest.mark.skipif(not (os.environ.get("FORGE_TEST_URL") and os.environ.get("FORGE_TEST_TOKEN")),
                    reason="set FORGE_TEST_URL and FORGE_TEST_TOKEN for a real Forgejo")
def test_live_forgejo_lists_repos():
    f = Gitea(os.environ["FORGE_TEST_URL"], os.environ["FORGE_TEST_TOKEN"])
    assert f.whoami()
    repos = f.list_repos()
    assert all(r.ref.forge == "forgejo" for r in repos)
    if repos:
        r = repos[0]
        assert f.get_repo(r.ref.owner, r.ref.name).ref == r.ref


# ------------------------------------------------------------------ the sandbox demo, end to end
def test_sandbox_demo_end_to_end(tmp_path):
    """scripts/forge_sandbox.py: two Forgejo-compatible servers over real git repos, the real CLI against them.
    Runs in its own process because it points the app's environment at the sandbox."""
    import subprocess
    import sys
    from pathlib import Path
    script = Path(__file__).resolve().parents[1] / "scripts" / "forge_sandbox.py"
    r = subprocess.run([sys.executable, str(script), "demo", "--dir", str(tmp_path / "sb")],
                       capture_output=True, text=True, timeout=600, encoding="utf-8", errors="replace")
    out = r.stdout
    assert r.returncode == 0, r.stderr[-2000:]
    assert "Dry run: 3 action(s) planned" in out
    assert "Applied 4 of 4 action(s)." in out
    after = out.split("repos status  (afterwards)", 1)[1]
    assert "whisper.cpp" in after and "diverged" in after                 # never touched
    tail = out.split("read with git", 1)[1]
    sha = {}
    for line in tail.splitlines():
        bits = line.split()
        if len(bits) == 3 and ":" in bits[1]:
            sha[f"{bits[0]} {bits[1]}"] = bits[2]
    assert sha["forgejo demo/llama.cpp:main"] == sha["forgejo ggml/llama.cpp:main"]
    assert sha["forgejo demo/whisper.cpp:main"] != sha["forgejo ggerganov/whisper.cpp:main"]
    assert sha["forgejo demo/hermes-agent:main"] == sha["codeberg demo/hermes-agent:main"]
    assert sha["forgejo demo/PLEX-ANIME:main"] == sha["codeberg demo/PLEX-ANIME:main"]
    assert "force" not in out.lower()
