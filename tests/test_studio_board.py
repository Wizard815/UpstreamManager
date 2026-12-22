"""Ideas sent to a Studio project's board (plus a wiki note), and linking a Studio chat to a task."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from upstream_upkeep import credentials, store, studio, tasks, wiki

from test_tasks import repo  # noqa: F401  (fixture reuse)

AGENT = {"X-Upstream-Client": "agent"}


@pytest.fixture
def board(monkeypatch):
    """A stand-in Studio with two projects and one chat."""
    projects = [{"id": "p1", "name": "Something else", "repo": "", "folder": "", "coordinatorSessionId": "coord-1", "tasks": []},
                {"id": "p2", "name": "House", "repo": "", "folder": "", "coordinatorSessionId": "", "tasks": []}]

    class H(BaseHTTPRequestHandler):
        def out(self, code, body):
            self.send_response(code); self.end_headers(); self.wfile.write(json.dumps(body).encode())

        def do_GET(self):
            path = self.path.split("?")[0]
            self.out(200, {"projects": projects} if path == "/api/studio/projects" else
                     {"sessions": [{"id": "chat-1", "title": "Fetch cache talk"}]} if path == "/api/studio/sessions" else {})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            p = next((p for p in projects if self.path == f"/api/studio/projects/{p['id']}/tasks"), None)
            if not p:
                return self.out(404, {"error": "Project not found"})
            card = {"id": f"c{len(p['tasks']) + 1}", **body}
            p["tasks"].append(card)
            self.out(201, {"task": card})

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("HERMES_STUDIO_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setenv("UPSTREAM_STUDIO_TOKEN", "t")
    yield projects
    srv.shutdown(); srv.server_close()


def idea(client, repo_id, **kw):
    return client.post("/api/tasks", json={"repo": repo_id, "title": "Cache fetch results", "kind": "idea", **kw}).get_json()["task"]


def send(client, t, **kw):
    r = client.post(f"/api/tasks/{t['id']}/send", json={"to": "studio_board", **kw})
    return r.status_code, r.get_json()


def test_an_idea_lands_on_the_matching_board_and_in_the_wiki(client, repo, board, monkeypatch):
    board[0]["folder"] = repo["path"]
    seen = []
    monkeypatch.setenv("LLMWIKI_MCP_URL", "http://wiki/mcp")
    monkeypatch.setattr(wiki, "call_tool", lambda name, args: seen.append((name, args)) or "inbox/x.md")
    t = idea(client, repo["id"], body="key sk-abcdefghijklmnopqrstuv " + "x" * 6000)
    assert client.get(f"/api/studio/projects?repo={repo['id']}").get_json()["suggested"] == "p1"
    code, r = send(client, t)
    card = board[0]["tasks"][0]
    assert code == 200 and r["task"]["status"] == "parked" and r["where"]["card"] == "c1" and r["where"]["note"] == "inbox/x.md"
    assert card["title"] == "Cache fetch results" and "sk-abcdef" not in card["notes"]
    assert len(card["notes"]) <= studio.CARD_NOTES_MAX and t["id"] in card["notes"][-120:]
    assert [n for n, _ in seen] == ["memory_capture"]
    code, r = send(client, t)   # a second press makes no second card or note
    assert code == 400 and "already" in r["error"] and len(board[0]["tasks"]) == 1 and len(seen) == 1


def test_a_failing_wiki_keeps_the_card_and_is_retried(client, repo, board, monkeypatch):
    monkeypatch.setenv("LLMWIKI_MCP_URL", "http://wiki/mcp")

    def down(name, args):
        raise wiki.WikiError("vault is down")
    monkeypatch.setattr(wiki, "call_tool", down)
    t = idea(client, repo["id"])
    code, r = send(client, t, project="p2")
    assert code == 200 and "vault is down" in r["warning"] and len(board[1]["tasks"]) == 1
    monkeypatch.setattr(wiki, "call_tool", lambda name, args: "inbox/y.md")
    code, r = send(client, t)
    assert code == 200 and r["where"]["note"] == "inbox/y.md" and len(board[1]["tasks"]) == 1


def test_no_repo_needs_a_project_and_a_removed_card_can_be_sent_again(client, board):
    t = idea(client, store.GENERAL)
    code, r = send(client, t)
    assert code == 400 and "pick the Studio project" in r["error"] and "House (p2)" in r["error"]
    assert send(client, t, project="nope")[0] == 400 and not board[1]["tasks"]
    assert send(client, t, project="p2")[0] == 200
    board[1]["tasks"].clear()
    assert send(client, t)[0] == 200 and len(board[1]["tasks"]) == 1


def test_matching_is_by_folder_then_url_then_name_and_never_a_guess(repo, monkeypatch):
    monkeypatch.setattr(studio.gitops, "remotes", lambda path: {"origin": "git@github.com:Me/App.git"})
    p = lambda i, **k: {"id": i, "name": i, "repo": "", "folder": "", **k}
    r = {**repo, "name": "My-App"}
    by_url, by_name = p("u", repo="https://github.com/me/app"), p("n", name="my app")
    assert studio.project_for(r, [by_name, by_url, p("f", folder=repo["path"] + "/")]) == "f"
    assert studio.project_for(r, [by_name, by_url]) == "u"
    assert studio.project_for(r, [by_name, p("x")]) == "n"
    assert studio.project_for(r, [by_url, p("u2", repo="ssh://git@github.com:22/me/app.git")]) is None
    assert studio.project_for(None, [by_name]) is None


def test_link_and_unlink_a_studio_chat(client, repo, board):
    t = idea(client, repo["id"])
    link = lambda chat, **kw: client.post(f"/api/tasks/{t['id']}/studio-chat", json={"chat": chat}, **kw)
    out = link("http://studio.lan/#/hermes/session/chat-1?x=1").get_json()["task"]
    assert out["studio_chat"]["title"] == "Fetch cache talk" and out["studio_chat"]["url"].endswith("/#/hermes/session/chat-1")
    assert out["status"] == "open" and out["where"] is None   # only a link
    assert link("chat-9").status_code == 400 and link("javascript:alert(1)").status_code == 400
    assert link("chat-1", headers=AGENT).status_code == 403 and client.get("/api/studio/chats", headers=AGENT).status_code == 403
    assert "studio_chat" not in link("").get_json()["task"]


def test_ideas_are_suggested_for_the_board_when_studio_answers():
    t = {"repo_id": store.GENERAL, "kind": "idea", "body": ""}
    assert tasks.suggest(t, {"studio": True, "wiki": True})["to"] == "studio_board"
    assert tasks.suggest(t, {"wiki": True})["to"] == "wiki"
