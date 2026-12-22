"""Tasks: a piece of work about a repo (fix a commit, a bug, a new change, a merge) and where it lives.

A task is created from anywhere in the UI ("Work on this") or by an agent, and is linked to what it
is about: commits, requests, files, components. It then goes one of these ways:

- here:   worked on in Upstream Manager: a chat about it and, for code, its own change workspace
          (a branch), submitted as an approval request like any other change;
- hermes: handed to a Hermes agent session for longer, bigger problems (see hermes.py);
- wiki:   parked in the LLM wiki's short-term tier, for later (see wiki.park);
- studio_board: a To do card on a Hermes Studio project's board, plus a note in the LLM wiki when it is
          set up: where ideas go, so that Studio picks them up (see studio.add_card);
- orb:    parked as a task in Pondering Orb (see orb.py).

Tasks are kept in state.json next to requests. Nothing here changes the repo by itself."""
from __future__ import annotations

import uuid

from . import config, store, workspaces

KINDS = ("fix", "bug", "feature", "merge", "chore", "idea")
PRIORITIES = ("urgent", "high", "normal", "low")
STATUSES = ("open", "working", "parked", "done", "dropped")
WHERE = ("here", "hermes", "herdr", "studio", "studio_board", "wiki", "orb")
ABOUT_TYPES = ("commit", "request", "file", "component", "pr", "push", "conflict", "issue")
MAX_ABOUT = 12


class TaskError(ValueError):
    pass


def _all() -> list[dict]:
    return store._ensure().setdefault("tasks", [])


def _clean_about(about) -> list[dict]:
    if about is None:
        return []
    if not isinstance(about, list):
        raise TaskError("about must be a list")
    out = []
    for a in about[:MAX_ABOUT]:
        if not isinstance(a, dict) or a.get("type") not in ABOUT_TYPES or not str(a.get("id") or "").strip():
            raise TaskError("each about item needs a type (" + ", ".join(ABOUT_TYPES) + ") and an id")
        item = {"type": a["type"], "id": str(a["id"])[:300], "label": str(a.get("label") or a["id"])[:200]}
        for k in ("repo", "url"):
            if isinstance(a.get(k), str) and a[k]:
                item[k] = a[k][:500]
        out.append(item)
    return out


def _text(v, field: str, limit: int, required: bool = False) -> str:
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise TaskError(f"{field} must be text")
    v = v.strip()
    if required and not v:
        raise TaskError(f"{field} is required")
    return v[:limit]


def list_tasks(repo_id: str | None = None, status: str | None = None) -> list[dict]:
    out = [t for t in _all() if (not repo_id or t["repo_id"] == repo_id) and (not status or t["status"] == status)]
    return sorted(out, key=lambda t: t["updated_at"], reverse=True)


def get(task_id: str) -> dict | None:
    return next((t for t in _all() if t["id"] == task_id), None)


@store._locked
def create(repo_id: str, title, body=None, kind: str = "fix", about=None, by: str = "user", upstream: str | None = None,
           onto: str | None = None, priority: str = "normal") -> dict:
    if repo_id != store.GENERAL and not store.get_repo(repo_id):
        raise TaskError(f"no repo {repo_id}")
    if kind not in KINDS:
        raise TaskError("kind must be one of " + ", ".join(KINDS))
    if priority not in PRIORITIES:
        raise TaskError("priority must be one of " + ", ".join(PRIORITIES))
    now = config.now_iso()
    who = {"agent": "an agent", "user": "you", "overseer": "the Overseer"}.get(by, by)
    t = {"id": uuid.uuid4().hex[:12], "repo_id": repo_id, "title": _text(title, "title", 200, True),
         "body": _text(body, "body", 20000), "kind": kind, "about": _clean_about(about),
         "status": "open", "where": None, "created_at": now, "updated_at": now, "by": by,
         "priority": priority, "rank": None, "claimed_by": None, "comments": [],
         "log": [{"at": now, "text": f"created by {who}"}]}
    if isinstance(onto, str) and onto.strip():
        repo = store.get_repo(repo_id)
        from . import gitops
        if not repo or not gitops.ref_exists(repo["path"], f"refs/heads/{onto.strip()}"):
            raise TaskError(f"no local branch {onto.strip()} to work on")
        t["onto"] = onto.strip()
    if kind == "merge" and isinstance(upstream, str) and upstream.strip():
        t["upstream"] = upstream.strip()[:100]  # a merge task works in a merge workspace for this upstream
    _all().append(t)
    store.save_state()
    return t


@store._locked
def update(task_id: str, **fields) -> dict:
    t = get(task_id)
    if not t:
        raise KeyError(task_id)
    if "title" in fields and fields["title"] is not None:
        t["title"] = _text(fields["title"], "title", 200, True)
    if "body" in fields and fields["body"] is not None:
        t["body"] = _text(fields["body"], "body", 20000)
    if fields.get("kind") is not None:
        if fields["kind"] not in KINDS:
            raise TaskError("kind must be one of " + ", ".join(KINDS))
        t["kind"] = fields["kind"]
    if fields.get("about") is not None:
        t["about"] = _clean_about(fields["about"])
    if fields.get("status") is not None:
        if fields["status"] not in STATUSES:
            raise TaskError("status must be one of " + ", ".join(STATUSES))
        if fields["status"] != t["status"]:
            t["log"].append({"at": config.now_iso(), "text": f"status: {t['status']} → {fields['status']}"})
            if fields["status"] == "done":
                t["_finished"] = True
        t["status"] = fields["status"]
    if fields.get("where") is not None:
        t["where"] = fields["where"]
    if fields.get("priority") is not None:
        if fields["priority"] not in PRIORITIES:
            raise TaskError("priority must be one of " + ", ".join(PRIORITIES))
        if fields["priority"] != t.get("priority", "normal"):
            t["log"].append({"at": config.now_iso(), "text": f"priority: {t.get('priority', 'normal')} → {fields['priority']}"})
        t["priority"] = fields["priority"]
    if fields.get("note"):
        t["log"].append({"at": config.now_iso(), "text": str(fields["note"])[:2000]})
        t["log"] = t["log"][-100:]
    t["updated_at"] = config.now_iso()
    if t.pop("_finished", False):
        finished(t)
    store.save_state()
    return t


def finished(task: dict) -> None:
    """A task became done: hand it to the LLM wiki (in the background; the wiki is optional)."""
    try:
        from . import wiki
        wiki.record_task_done(store.snapshot(task))
    except Exception:
        pass


@store._locked
def delete(task_id: str) -> bool:
    tasks = _all()
    n = len(tasks)
    tasks[:] = [t for t in tasks if t["id"] != task_id]
    store.save_state()
    return len(tasks) != n


def brief(task: dict, repo: dict | None) -> str:
    """The task as Markdown, for a chat's first message, a Hermes session or a parked note."""
    lines = [f"# {task['title']}", "", f"Kind: {task['kind']}"]
    if repo:
        lines.append(f"Repo: {repo.get('name') or repo['id']} at {repo['path']} (focus branch {repo.get('focus_branch') or 'main'})")
    if task["about"]:
        lines.append("About:")
        lines += [f"- {a['type']} {a['label']}" + (f" ({a['id']})" if a["id"] != a["label"] else "") + (f" {a['url']}" if a.get("url") else "")
                  for a in task["about"]]
    if task["body"]:
        lines += ["", task["body"]]
    return "\n".join(lines)


CODE_KINDS = ("fix", "bug", "feature", "chore", "merge")
SESSION_TAG_TYPES = ("commit", "pr", "request", "push")


def _workspace(task: dict, repo: dict) -> dict | None:
    """The task's own change workspace (a branch off the focus branch), made once and reused."""
    if task["kind"] not in CODE_KINDS or repo is None:
        return None
    w = task.get("workspace")
    if w:
        try:
            return workspaces.status(repo, w)
        except Exception:
            pass
    if task.get("upstream"):
        ws = workspaces.open_workspace(repo, upstream=task["upstream"], onto=task.get("onto"))
        _exclude_commit_file(ws["path"])
        return ws
    ws = workspaces.open_workspace(repo, change=f"{task['title']} {task['id'][:4]}", onto=task.get("onto"))
    _exclude_commit_file(ws["path"])
    return ws


COMMIT_FILE = ".upkeep-commit-msg"


def _exclude_commit_file(path: str) -> None:
    """Agents leave their proposed commit message in COMMIT_FILE; git never sees it."""
    from . import gitops
    common = gitops._run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=path).stdout.strip()
    if not common:
        return
    ex = __import__("pathlib").Path(common) / "info" / "exclude"
    ex.parent.mkdir(parents=True, exist_ok=True)
    text = ex.read_text() if ex.exists() else ""
    if COMMIT_FILE not in text.split():
        ex.write_text(text + ("" if text.endswith("\n") or not text else "\n") + COMMIT_FILE + "\n")


def agent_instructions(task: dict, repo: dict, workdir: str, review: bool = True, herdr: bool = False) -> str:
    """What every agent (Hermes, a herdr agent, a Studio run) is told about where and how to work."""
    focus = task.get("onto") or repo.get("focus_branch") or "main"
    lines = [
        "You are working on a task handed over from Upstream Manager.",
        f"Work only in this folder: {workdir}" + (" (the task's own branch)." if workdir != repo["path"] else "."),
        f"The repo is {repo.get('name') or repo['id']}; the result goes into its branch {focus} once the user approves.",
        "Never push, force-push or rewrite history, and never switch the folder to another branch.",
        "Stay inside that folder: never change another repo, an upstream, the user's own checkout, or git config outside it.",
        "Code inside a git submodule: commit it inside the submodule (in this folder), then commit the new pin in the repo;"
        " Upstream Manager brings that submodule commit into the user's checkout when they approve. Don't publish it anywhere.",
    ]
    if review:
        lines.append(f"Do not commit. The user reviews every commit message first: when a change is ready, write the commit message"
                     f" you propose (a subject line, a blank line, then the why) into the file {COMMIT_FILE} at the folder's root,"
                     " and say so. Upstream Manager shows your changes and that message; the user edits it and commits.")
    else:
        lines.append("Commit your work with clear messages (a subject line, a blank line, then the why).")
    lines.append(f"If you have Upstream Manager's MCP tools (server 'upstream' or 'upstream-manager'), use them: repo id {repo['id']}, task {task['id']}"
                 " (update_task to report progress).")
    w = task.get("where") or {}
    name = board_name(w) if w.get("type") == "herdr" and w.get("agent") else None
    # Started in herdr (by Upstream or through Studio), the pane isn't known yet when this is written:
    # the agent's own pane id (or herdr:<pane id>) works as its name on the board.
    held = (f", held by you as \"{name}\"" if name else
            ", held by you as herdr:<your herdr pane id> (your pane id alone works too)" if herdr or w.get("type") == "herdr" else "")
    lines.append("This task is on Upstream Manager's board" + held + ". With those tools: "
                 + (f'use agent="{name}" in board calls; ' if name else "")
                 + "comment_task to note findings or ask the user (to=\"user\") or another agent; read_messages for what others "
                 "tell you; overseer_plan for what else matters; when this is done, release_task as done (it waits for the user's "
                 "review until your change goes in) and next_task for more.")
    return "\n".join(lines)


def board_name(where: dict) -> str:
    """How a herdr agent shows on the board: herdr:<its name or pane>, plus the machine when not this one."""
    agent = str(where.get("agent") or "?")
    return f"herdr:{agent}" + (f"@{where['machine']}" if where.get("machine") else "")


def suggest(task: dict, available: dict | None = None) -> dict:
    """Where this task should probably go, and why: the user agrees, or picks another."""
    available = available or {}
    body, kind = task.get("body") or "", task["kind"]
    files = body.count("\n- ")
    big = files >= 8 or len(body) > 2500 or kind == "merge" and files >= 3
    agent = next((w for w in ("herdr", "studio", "hermes") if available.get(w)), None)
    if available.get("studio") and (kind == "idea" or task["repo_id"] == store.GENERAL):
        return {"to": "studio_board", "why": "keep it on a Studio project's board" + (", with a note in the wiki" if available.get("wiki") else "")}
    if task["repo_id"] == store.GENERAL and kind != "idea":
        return {"to": "orb" if available.get("orb") else "wiki", "why": "it isn't about a repo yet: keep it as a to-do"}
    if kind == "idea":
        return {"to": "wiki" if available.get("wiki") else "orb", "why": "an idea to come back to: park it in your notes"}
    if big and agent:
        what = f"{files} files are involved" if files >= 3 else "it's a big job"
        return {"to": agent, "why": f"{what}: a coding agent can take its time on the task's branch"}
    if kind in ("fix", "bug", "chore") and len(task.get("about") or []) <= 2:
        return {"to": "here", "why": "a focused fix: work on it here with the chat, on its own branch"}
    if agent:
        return {"to": agent, "why": "a change that needs several steps: hand it to a coding agent"}
    return {"to": "here", "why": "work on it here, on its own branch"}


def _to_board(task: dict, repo: dict | None, project: str) -> dict:
    """A card on a Studio project's board and a note in the wiki. The card is what counts: the wiki being
    down is only noted. Sending again writes a missing wiki note, or a new card if the old one is gone."""
    from . import studio, wiki
    items = studio.projects()
    if not items:
        raise TaskError("Hermes Studio has no projects yet: make one there first")
    prev = task.get("where") or {}
    prev = prev if prev.get("type") == "studio_board" else {}
    pid = project or prev.get("project") or studio.project_for(repo, items)
    proj = next((p for p in items if p["id"] == pid), None)
    if not proj:
        raise TaskError(("no such Studio project" if project else "pick the Studio project it belongs to") + ": " +
                        ", ".join(f"{p['name']} ({p['id']})" for p in items[:20]))
    w = wiki.settings()
    has_wiki = wiki.enabled() or w["enabled"]
    text = brief(task, repo)
    kept = prev.get("project") == pid and prev.get("card") in proj["cards"]
    if kept and (prev.get("note") or not has_wiki):
        raise TaskError(f"it is already on {proj['name']}'s board in Studio")
    if kept:
        where = dict(prev)
    else:
        foot = f"\n\n(From Upstream Manager, task {task['id']}: #/hermes/upstream?path=/work?task={task['id']})"
        card = studio.add_card(pid, task["title"], wiki.redact(text)[:studio.CARD_NOTES_MAX - len(foot)] + foot)
        where = {"type": "studio_board", "project": pid, "name": proj["name"], "card": card,
                 "url": studio.link(proj["chat"]) if proj["chat"] else None, "note": prev.get("note")}
        # saved before the wiki is asked, so a slow or failing wiki can't lead to a second card
        update(task["id"], status="parked", where=where, note=f"on {proj['name']}'s board in Hermes Studio")
    out = {"where": where}
    if has_wiki and not where.get("note"):
        try:
            res = wiki.park(task["title"], text + f"\n\n(On the board of the Hermes Studio project {proj['name']}. From Upstream Manager, task {task['id']}.)")
            where = {**where, "note": res["note"]}
            update(task["id"], where=where, note=f"noted in the LLM wiki: {res['note']}")
            out["where"] = where
        except Exception as e:
            out["warning"] = f"the card is on the board, but the wiki note failed: {e}"
            update(task["id"], note=f"the wiki note failed: {e}")
    return out


def link_chat(task_id: str, chat: str | None) -> dict:
    """Link a Studio chat you already have to a task ({id, title}); an empty chat takes the link away.
    It is only a link: who works on the task and its status stay as they are."""
    from . import studio
    task = get(task_id)
    if not task:
        raise KeyError(task_id)
    if not (chat or "").strip():
        task.pop("studio_chat", None)
        return update(task_id, note="Studio chat unlinked")
    sid = studio.chat_id(chat)
    if not sid:
        raise TaskError("that isn't a Studio chat: paste its address (.../#/hermes/session/...) or pick one from the list")
    title = next((c["title"] for c in studio.chats(2000) if c["id"] == sid), None)
    if title is None:
        raise TaskError("Hermes Studio has no such chat")
    task["studio_chat"] = {"id": sid, "title": title}
    return update(task_id, note=f"linked to the Studio chat “{title}”")


def send_to(task_id: str, to: str, message: str | None = None, opts: dict | None = None) -> dict:
    """Send a task where it will be worked on or kept. Returns what the UI needs to follow it."""
    from . import hermes, orb, wiki  # integrations, loaded when used
    task = get(task_id)
    if not task:
        raise KeyError(task_id)
    if to not in WHERE:
        raise TaskError("to must be one of " + ", ".join(WHERE))
    repo = store.get_repo(task["repo_id"])
    if repo is None and task["repo_id"] != store.GENERAL and to not in ("wiki", "orb", "studio_board"):
        raise TaskError("this task's repo was removed from Upstream Manager: add it again, or park the task")
    if to == "here":
        ws = _workspace(task, repo)
        session = store.new_session(task["repo_id"])
        tags = [{k: a[k] for k in ("type", "id", "label", "repo", "url") if k in a}
                for a in task["about"] if a["type"] in SESSION_TAG_TYPES]
        if tags:
            store.set_session_tags(task["repo_id"], session["id"], tags)
        store.mark_task_session(task["repo_id"], session["id"], task["title"], task_id)
        where = {"type": "here", "session": session["id"], "workspace": ws and ws["name"]}
        task["workspace"] = ws and ws["name"]
        update(task_id, status="working", where=where, note="working on it here" + (f" in workspace {ws['name']}" if ws else ""))
        draft = brief(task, repo) + ("\n\nWork in the workspace " + ws["path"] + " (its own branch)." if ws else "")
        return {"where": where, "draft": draft}
    if to == "hermes":
        if repo is None:
            raise TaskError("Hermes works on a repo: this task is not about one")
        ws = _workspace(task, repo)
        workdir = ws["path"] if ws else repo["path"]
        sid = (task.get("where") or {}).get("hermes")
        if sid and hermes.run_state(sid).get("running"):
            raise TaskError("Hermes is still working on this task")
        if not sid:
            sid = hermes.start(task["title"], agent_instructions(task, repo, workdir))
        def done(err, tid=task_id):
            try:
                update(tid, note=f"Hermes failed: {err}" if err else "Hermes replied")
            except KeyError:
                pass
        hermes.send(sid, message or brief(task, repo), on_done=done)
        where = {"type": "hermes", "hermes": sid, "workspace": ws and ws["name"], "workdir": workdir}
        task["workspace"] = ws and ws["name"]
        update(task_id, status="working", where=where, note="handed to Hermes")
        return {"where": where}
    if to in ("herdr", "studio"):
        from . import herdr, studio
        if repo is None:
            raise TaskError("a coding agent works on a repo: this task is not about one")
        ws = _workspace(task, repo)
        workdir = ws["path"] if ws else repo["path"]
        task["workspace"] = ws and ws["name"]
        prev = task.get("where") or {}
        def done(err, tid=task_id, who=to):
            try:
                update(tid, note=f"{who} failed: {err}" if err else f"{who} finished a run")
            except KeyError:
                pass
        if to == "herdr":
            opts = opts or {}
            text = message or brief(task, repo)
            first = agent_instructions(task, repo, workdir, herdr=True) + "\n\n" + text
            env = {"UPSTREAM_TASK_ID": task_id, "UPSTREAM_REPO_ID": repo["id"],
                   **({"UPSTREAM_APP_URL": __import__("os").environ["UPSTREAM_APP_URL"]} if __import__("os").environ.get("UPSTREAM_APP_URL") else {})}
            where = None
            machine = opts.get("machine")  # None: wherever Settings says; "": this machine; else a saved herdr machine
            if opts.get("agent"):  # herdr to herdr: give it to an agent that is already running
                m = machine if machine is not None else herdr.settings()["machine"]
                if m:  # it works where it lives: tell it the folder as that machine sees it
                    first = first.replace(workdir, herdr.remote_path(workdir, m))
                herdr.prompt(opts["agent"], first, m)
                kind = next((a["kind"] for a in herdr.agents(m or None) if a["name"] == opts["agent"]), None)
                where = {"type": "herdr", "agent": opts["agent"], "kind": kind, "ours": False, "pending": None, "machine": m or "",
                         "attempt": int(prev.get("attempt") or 0) if prev.get("type") == "herdr" else 0}
            elif prev.get("type") == "herdr" and prev.get("agent") and not opts.get("kind") and machine in (None, prev.get("machine", "")):
                try:
                    herdr.prompt(prev["agent"], text, prev.get("machine"))
                    where = prev
                except herdr.HerdrError as e:
                    if e.code == "agent_blocked":  # it is asking something: keep the message until it is answered
                        where = {**prev, "pending": ((prev.get("pending") or "") + "\n\n" + text).strip()}
                    elif e.code != "agent_not_found":  # gone (its pane was closed): start a fresh one below
                        raise
            if where is None:  # a new agent (the first time, a different kind, or the old one is gone)
                m = machine if machine is not None else herdr.settings()["machine"]
                if m:
                    first = first.replace(workdir, herdr.remote_path(workdir, m))
                kind = (opts.get("kind") or herdr.settings()["kind"] or "hermes").strip()
                if not m and studio.herdr_via_studio():
                    # This machine, with Studio: the agent becomes a Studio chat in its herdr space,
                    # and Studio reports back how it is doing. Upstream's own herdr is the fallback.
                    try:
                        info = studio.herdr_launch(kind, workdir, task["title"], first, task_id, repo.get("name") or repo["id"])
                        where = {"type": "herdr", "via": "studio", "agent": info["pane_id"], "kind": kind, "ours": False,
                                 "pending": None, "machine": "", "workspace_id": info.get("workspace_id"),
                                 "attempt": int(prev.get("attempt") or 0) + 1 if prev.get("type") == "herdr" else 1}
                    except studio.StudioError as e:
                        where = None
                        update(task_id, note=f"Studio couldn't start the agent ({e}); started it in herdr directly")
            if where is None:
                info = herdr.start(task_id, task["title"], workdir, first, kind=opts.get("kind"), env=env, machine=m,
                                   attempt=int(prev.get("attempt") or 0) + 1 if prev.get("type") == "herdr" else 1)
                where = {"type": "herdr", **info}
            where = {**where, "workspace": ws and ws["name"], "workdir": workdir}
        else:
            sid = prev.get("studio") if prev.get("type") == "studio" else None
            sid = studio.run(message or brief(task, repo), workdir, agent_instructions(task, repo, workdir), sid, on_done=done)
            where = {"type": "studio", "studio": sid, "url": studio.link(sid), "workspace": ws and ws["name"], "workdir": workdir}
        update(task_id, status="working", where=where, note=f"handed to {'herdr' if to == 'herdr' else 'Hermes Studio'}")
        if to == "herdr" and where.get("agent"):
            from . import board   # on the board it shows as held by that agent; its status reports keep it held
            board.hold(task_id, board_name(where))
        return {"where": where}
    if to == "studio_board":
        return _to_board(task, repo, str((opts or {}).get("project") or ""))
    if to == "wiki":
        res = wiki.park(task["title"], brief(task, repo) + f"\n\n(Parked from Upstream Manager, task {task['id']}.)")
        where = {"type": "wiki", **res}
        update(task_id, status="parked", where=where, note=f"parked in the LLM wiki: {res['note']}")
        return {"where": where}
    res = orb.add_task(task["title"], brief(task, repo) + f"\n\n(From Upstream Manager, task {task['id']}.)",
                       priority={"bug": 6, "fix": 5}.get(task["kind"], 3))
    where = {"type": "orb", **res}
    update(task_id, status="parked", where=where, note=f"parked in Pondering Orb ({res['list']})")
    return {"where": where}


def herdr_sync(task: dict, info: dict) -> dict:
    """Keep a herdr task in step with its agent: send a held prompt once the agent is ready, and note
    in the task's history when the agent starts waiting for the user or finishes. Returns the task."""
    from . import herdr
    where = dict(task.get("where") or {})
    status, changed, note = info.get("status"), False, None
    if where.get("pending") and status in ("idle", "done"):
        try:
            herdr.prompt(where["agent"], where["pending"], where.get("machine"))
            where["pending"], changed, note = None, True, "the agent is ready: sent it the task"
            status = "working"
        except herdr.HerdrError as e:
            if e.code != "agent_blocked":
                raise
    last = where.get("status")
    if status != last:
        where["status"], changed = status, True
        from . import notify
        if status == "blocked":
            note = note or "the agent is asking you something"
            notify.notify("agent_waiting", f"An agent waits for you: {task['title'][:80]}",
                          f"{where.get('agent') or 'the agent'} on {task['repo_id']} is asking something",
                          level="high", path=f"/work?task={task['id']}", key=f"blocked:{task['id']}:{where.get('agent')}", repo=task["repo_id"])
        elif status in ("done", "idle") and last == "working":
            note = note or "the agent finished: review its changes"
            notify.notify("task_done", f"Done: {task['title'][:80]}", "the agent finished: review its changes",
                          level="info", path=f"/work?task={task['id']}", repo=task["repo_id"])
    if where.get("agent"):
        from . import board
        if status in ("working", "blocked"):
            board.hold(task["id"], board_name(where))
        elif status in ("done", "idle", "gone") and last in ("working", "blocked"):
            board.let_go(task["id"], board_name(where))   # finished (for review) or gone: nobody holds it now
    if info.get("session") and info.get("session") != where.get("session"):
        where["session"], where["session_agent"], changed = info["session"], info.get("session_agent"), True
    if changed:
        return update(task["id"], where=where, note=note)
    return task
