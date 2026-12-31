"""Chats through Hermes Studio, reference repos under a repo, and Test in Workshop, against stand-ins."""
import base64
import io
import json
import subprocess
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from upstream_upkeep import references, registry, repo_refs, store, studio


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, check=True, capture_output=True)


def make_repo(path, name="a.txt", text="hello\n"):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / name).write_text(text)
    git(path, "add", "-A")
    git(path, "commit", "-qm", "first")
    return path


class Fake:
    """One stand-in for Studio's chat-run API and Workshop's /api."""

    def __init__(self):
        self.seen, self.reply, self.on_run = [], (200, {"ok": True, "output": "It greets."}), None
        self.folders = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, data):
                body = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/api/studio/session-categories":
                    return self._send(200, {"categories": fake.folders})
                self._send(200, {"run": {"id": "run123", "state": "passed", "exit_code": 0}, "log_tail": "ok", "link": "/runs/run123"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/api/studio/session-categories":
                    fake.folders.append({"id": 7, "name": body["name"]})
                    return self._send(200, {"category": fake.folders[-1]})
                fake.seen.append((self.path, self.headers.get("Authorization"), body))
                if self.path == "/api/runs":
                    return self._send(200, {"run": {"id": "run123", "state": "queued"}, "log_tail": "", "link": "/runs/run123"})
                if fake.on_run:
                    fake.on_run(body)
                self._send(*fake.reply)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def fake():
    f = Fake()
    yield f
    f.server.shutdown()


@pytest.fixture
def client(tmp_path, monkeypatch, fake):
    from upstream_upkeep import app
    monkeypatch.setenv("UPSTREAM_REFERENCES_DIR", str(tmp_path / "refs"))
    return app.flask_app.test_client()


@pytest.fixture
def repo(tmp_path, client):
    return registry.add_repo(path=str(make_repo(tmp_path / "project")), url=None, name="project")


def with_studio(monkeypatch, fake):
    monkeypatch.setenv("HERMES_STUDIO_URL", fake.url)


def ask(client, repo, text="what does it do?", **extra):
    return client.post(f"/api/repo/{repo['id']}/chat", json={"message": text, **extra}).get_json()


def test_chat_is_answered_by_studio_in_the_repo_folder_and_asks_before_risky_commands(client, repo, fake, monkeypatch):
    with_studio(monkeypatch, fake)
    first = ask(client, repo)
    assert first["ok"] and first["reply"] == "It greets." and first["studio"].startswith(fake.url)
    ask(client, repo, "and then?", session=first["session"])
    (path, _, one), (_, _, two) = fake.seen
    assert path == "/api/studio/chat-run/runs"
    assert one["workspace"] == repo["path"]
    # "chat" + "ask" is what stops Studio running it with full access
    assert one["source"] == "chat" and one["permission_mode"] == "ask"
    assert one["session_id"] == two["session_id"]
    assert one["category_id"] == two["category_id"] == 7 and [f["name"] for f in fake.folders] == ["Upstream"]
    assert "Do not change, create or delete any file" in one["instructions"]
    assert one["input"].endswith("what does it do?")


def test_chat_can_use_its_own_model_and_leaves_studios_default_alone(client, repo, fake, monkeypatch):
    with_studio(monkeypatch, fake)
    ask(client, repo)
    assert "model" not in fake.seen[-1][2] and "provider" not in fake.seen[-1][2]
    monkeypatch.setenv("UPSTREAM_CHAT_MODEL", "fast-model")
    monkeypatch.setenv("UPSTREAM_CHAT_PROVIDER", "argos")
    ask(client, repo)
    assert (fake.seen[-1][2]["model"], fake.seen[-1][2]["provider"]) == ("fast-model", "argos")


def test_chat_says_when_the_agent_changed_files(client, repo, fake, monkeypatch):
    with_studio(monkeypatch, fake)
    fake.on_run = lambda body: (open(body["workspace"] + "/a.txt", "a").write("changed\n"))
    assert "Files changed during this answer" in ask(client, repo)["reply"]


def test_chat_waiting_for_approval_points_to_studio(client, repo, fake, monkeypatch):
    with_studio(monkeypatch, fake)
    fake.reply = (409, {"ok": False, "status": "requires_action", "event": "approval.requested"})
    r = ask(client, repo)
    assert r["ok"] and "waiting for your approval" in r["reply"]


def test_chat_does_not_fall_back_when_studio_fails(client, repo, fake, monkeypatch):
    with_studio(monkeypatch, fake)
    fake.reply = (500, {"ok": False, "status": "failed", "error": "model not loaded"})
    r = ask(client, repo)
    assert not r["ok"] and "model not loaded" in r["error"]
    assert len(fake.seen) == 1


def test_references_are_listed_under_the_repo_and_given_to_the_chat(tmp_path, client, repo, fake, monkeypatch):
    make_repo(references.root() / "tools", name="README.md", text="# tools\n")
    assert client.post(f"/api/repo/{repo['id']}/references", json={"path": "tools"}).get_json()["ok"]
    listed = client.get("/api/repos").get_json()[0]["references"]
    assert [r["path"] for r in listed] == ["tools"]
    with_studio(monkeypatch, fake)
    ask(client, repo)
    assert str(references.root() / "tools") in fake.seen[0][2]["instructions"]
    client.post(f"/api/repo/{repo['id']}/references/remove", json={"path": "tools"})
    assert repo_refs.items(repo["id"]) == [] and (references.root() / "tools").is_dir()


def test_reference_paths_stay_inside_the_library(client, repo):
    r = client.post(f"/api/repo/{repo['id']}/references", json={"path": "../project"})
    assert r.status_code == 400


def test_link_shown_for_a_repo_has_no_login_in_it():
    assert registry._link("https://me:token@example.com/o/r.git") == "https://example.com/o/r.git"


def test_workshop_gets_the_committed_files_with_the_network_off(client, repo, fake, monkeypatch):
    monkeypatch.setenv("UPSTREAM_WORKSHOP_URL", fake.url)
    monkeypatch.setenv("UPSTREAM_WORKSHOP_KEY", "k" * 20)
    r = client.post(f"/api/repo/{repo['id']}/workshop", json={"command": "cat a.txt"}).get_json()
    assert r["ok"] and r["run"] == "run123" and not r["done"]
    path, auth, spec = fake.seen[0]
    assert path == "/api/runs" and auth == "Bearer " + "k" * 20
    assert spec["network"] is False and spec["command"] == "cd /work/repo && cat a.txt"
    tar = tarfile.open(fileobj=io.BytesIO(base64.b64decode(spec["files_b64"]["repo.tar.gz"])))
    assert tar.getnames() == ["a.txt"]
    assert client.get("/api/workshop/runs/run123").get_json()["done"]


def test_only_you_turn_the_workshop_network_on(client, repo, fake, monkeypatch):
    monkeypatch.setenv("UPSTREAM_WORKSHOP_URL", fake.url)
    monkeypatch.setenv("UPSTREAM_WORKSHOP_KEY", "k" * 20)
    r = client.post(f"/api/repo/{repo['id']}/workshop", json={"command": "true", "network": True},
                    headers={"X-Upstream-Client": "agent"})
    assert r.status_code == 403 and fake.seen == []
