"""LLM chat over any OpenAI-compatible server (llama-swap, llama-server, Argos, ...).

The connection (base URL, model, optional API key) is the app's own setting,
kept in its state file and edited on the Settings page; it is independent of
hermes-agent. UPSTREAM_LLM_BASE_URL / UPSTREAM_LLM_MODEL / UPSTREAM_LLM_API_KEY
override it without touching the state file, which is how a dry run points the
app at a different model.

Every request is assembled from three layers:
  1. live repo facts (path, branches, upstreams, recent commits)
  2. long-term memory: relevant memories of this repo + similar ones from others
  3. the active chat session's recent turns
Starting a new session drops layer 3 only.
"""
from __future__ import annotations

import os
import time

import requests

from pathlib import Path

from . import components, edits, gitops, memory, store, studio, studio_chat, upstream_check

# Rough character budget for replayed session turns (~4 chars per token).
HISTORY_CHARS = 24_000
MAX_TOKENS = 2048
# Seconds to wait for one reply. Local models on a throttled laptop GPU can run
# at a few tokens a second, so the default is generous.
TIMEOUT = int(os.environ.get("UPSTREAM_LLM_TIMEOUT", "900"))


_picked: dict = {"at": 0.0, "key": None, "url": None, "seen": {}}
PICK_SECONDS = 60


def _candidates(local: dict) -> list[str]:
    """The main server URL, then the fallbacks (servers that start models on demand, so a port may be dark)."""
    urls = [os.environ.get("UPSTREAM_LLM_BASE_URL") or local.get("base_url") or ""]
    extra = os.environ.get("UPSTREAM_LLM_FALLBACK_URLS")
    urls += [u for u in (extra.split(",") if extra else local.get("fallback_urls") or []) if isinstance(u, str)]
    out = []
    for u in urls:
        u = u.strip().rstrip("/")
        if u and u not in out:
            out.append(u)
    return out


def _pick(urls: list[str], api_key: str, model: str) -> tuple[str, dict]:
    """The first URL that is up, preferring one that serves `model`. Probed in parallel, cached for a minute."""
    key = (tuple(urls), api_key, model)
    if _picked["key"] == key and time.time() - _picked["at"] < PICK_SECONDS:
        return _picked["url"], _picked["seen"]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=len(urls)) as pool:
        seen = dict(zip(urls, pool.map(lambda u: list_models(u, api_key, timeout=4), urls)))
    up = [u for u in urls if not seen[u][1]]
    serving = [u for u in up if model and model in seen[u][0]]
    url = (serving or up or urls)[0]
    _picked.update(at=time.time(), key=key, url=url,
                   seen={u: {"up": not err, "models": ids[:30], "error": err} for u, (ids, err) in seen.items()})
    return url, _picked["seen"]


MODELS_OFF = "model calls are switched off (Settings → Model calls)"


def models_on() -> bool:
    """The Model calls switch: off stops every model call (chat, memory, day logs) without stopping the app.
    Saved in settings, so it survives a restart; UPSTREAM_MODEL_CALLS=off forces it off."""
    if os.environ.get("UPSTREAM_MODEL_CALLS", "").strip().lower() == "off":
        return False
    return store.settings().get("model_calls", "on") != "off"


def config() -> dict:
    """The LLM connection: env override, then the app's saved settings.

    With fallback URLs, the first server that is up is used, preferring one that
    serves the chosen model. With no model chosen, the first one it lists is used.
    """
    local = store.load_llm_config()
    urls = _candidates(local)
    cfg = {
        "model": os.environ.get("UPSTREAM_LLM_MODEL") or local.get("model") or "",
        "base_url": urls[0] if urls else "",
        "api_key": os.environ.get("UPSTREAM_LLM_API_KEY") or local.get("api_key") or "",
    }
    if len(urls) > 1:
        cfg["base_url"], cfg["servers"] = _pick(urls, cfg["api_key"], cfg["model"])
    if not cfg["model"]:
        models, _ = list_models(cfg["base_url"], cfg["api_key"])
        cfg["model"] = models[0] if models else ""
    return cfg


def _headers(api_key: str, background: bool = False) -> dict:
    """Headers for a model call. Argos shows usage and applies rules per app by
    X-Argos-App; X-Argos-Priority: low tells its scheduler nobody is waiting, so
    it never unloads another app's model for the call (it waits for room).
    Other OpenAI-compatible servers ignore both."""
    h = {"X-Argos-App": "upstream-manager"}
    if background:
        h["X-Argos-Priority"] = "low"
    if api_key:
        h["Authorization"] = f"Bearer {api_key}"
    return h


SYSTEM_PROMPT = """You are the assistant inside Upstream Manager, a web app that watches one git repository and its upstreams.

What you can and cannot do:
- You cannot run commands, open files or browse. You only know what is written in this message: the live repo facts, your memories, and any items the user attached (commits, files).
- Never offer to run git commands and never ask the user to paste output that the repo facts below already give you (ahead/behind counts, conflicting files, recent commits, working-tree state). Read the numbers from the facts and answer.
- If you need a file or commit that is not below, tell the user to attach it with the Tag button (Files and Commits panels next to the chat), then wait. Do not guess its contents.
- If a fact says an upstream is not fetched yet, tell the user to press Fetch on that upstream.
- Answer directly and concretely. Do not end every reply with a question. Ask at most one clarifying question, and only when you truly cannot proceed.
- When something needs doing in git (merge, rebase, resolving conflicts), give the exact commands for the user to run themselves, with the real branch and remote names from the facts.
- Use the memories when they help, and say so when you rely on one."""

SYSTEM_PROMPT += "\n\n" + edits.EDIT_INSTRUCTIONS

ATTACH_CHARS = 8000
MAX_ATTACHMENTS = 6  # keep in step with MAX_TAGS in static/app.js
REF_CHARS = 20000     # a reference (folder overview, PDF text...) may say more than a file


def repo_facts(repo: dict) -> str:
    path = repo.get("path", "")
    st = gitops.status_summary(path)
    focus = repo.get("focus_branch")
    lines = [
        f"Repository: {repo.get('name') or repo.get('id')} (id {repo.get('id')})",
        f"Local path: {path}",
        f"Focus branch: {focus} (checked out: {st['branch']})",
        "Working tree: " + (f"{st['dirty']} changed file(s), e.g. {', '.join(st['changed'][:8])}" if st["dirty"] else "clean"),
    ]
    if repo.get("remote_url"):
        lines.append(f"Origin: {repo['remote_url']}")
    for u in repo.get("upstreams") or []:
        if not u.get("enabled", True):
            lines.append(f"Upstream {u.get('name')}: {u.get('url')} (disabled)")
            continue
        try:
            c = upstream_check.compare_upstream(path, u, focus)
        except Exception as e:  # keep chatting even if one upstream is broken
            lines.append(f"Upstream {u.get('name')}: {u.get('url')} - comparison failed: {e}")
            continue
        if c.missing_ref:
            lines.append(f"Upstream {c.name}: {c.url} branch {c.branch} - NOT FETCHED YET (press Fetch to compare)")
            continue
        line = (f"Upstream {c.name}: {c.url} branch {c.branch} - {focus} is {c.behind} commit(s) BEHIND it "
                f"(it has {c.behind} commits you lack) and {c.ahead} commit(s) AHEAD of it")
        if c.behind and c.ahead:
            line += (f"; a merge would conflict in {len(c.conflict_files)} file(s): {', '.join(c.conflict_files[:15])}"
                     if c.conflict else "; a merge would apply cleanly (no conflicts)")
        elif c.up_to_date:
            line += "; up to date"
        lines.append(line)
        if c.behind:
            missing = gitops.list_commits(path, f"{focus}..refs/remotes/{c.name}/{c.branch}", 0, 8)
            if missing:
                lines.append("  newest commits you are missing: " + "; ".join(f"{m['sha']} {m['subject']}" for m in missing))
    lines += _component_facts(repo)
    try:
        top = sorted(p.name + ("/" if p.is_dir() else "") for p in Path(path).iterdir() if p.name != ".git")
        lines.append("Top-level files: " + ", ".join(top[:60]))
    except OSError:
        pass
    commits = gitops.recent_commits(path, 10)
    if commits:
        lines.append("Recent commits on your branch:")
        lines += [f"  {c['sha']} {c['date'][:10]} {c['subject']}" for c in commits]
    return "\n".join(lines)


def _component_facts(repo: dict) -> list[str]:
    """One line per submodule component, so questions about the parts get real numbers."""
    comps = repo.get("components") or []
    if not comps:
        return []
    states = components.compare_all(repo)
    # Name the exact set first: small models otherwise invent extra apps from commit subjects.
    lagging = [s for s in states if s.get("behind")]
    out = [f"Overall: the upstream lines above are about this repo's own code only. Of its {len(comps)} submodule "
           f"components, {len(lagging)} are behind their upstreams ({sum(s['behind'] for s in lagging)} commits in total)"
           + (", so the repo as a whole is NOT up to date." if lagging else "."),
           f"Submodule components: exactly {len(comps)} ({', '.join(s['name'] for s in states)}). "
           "Each is pinned to one commit and tracks its own upstream:"]
    for s in states:
        head = f"  {s['name']}" + (f" (path {s['path']})" if s["path"] != s["name"] else "") + f" <- {s['url']}"
        if s["status"] == "disabled":
            out.append(head + " (not tracked)")
        elif s["status"] in ("not_checked_out", "not_fetched", "error"):
            out.append(head + f" - {s['detail']}")
        elif s["status"] == "up_to_date":
            rel = (f"up to date with the latest release {s['release']}"
                   + (f" ({s['unreleased']} unreleased commit(s) upstream after it)" if s.get("unreleased") else "")) \
                if s.get("release") else "up to date with upstream"
            out.append(head + f" branch {s['branch']}: pinned {s.get('pin_tag') or s['pin'][:8]}, {rel}")
        else:
            target = f"the release {s['release']}" if s.get("release") else "upstream"
            out.append(head + f" branch {s['branch']}: pinned {s.get('pin_tag') or s['pin'][:8]}, {s['behind']} commit(s) BEHIND {target} "
                       f"{(s.get('upstream') or '')[:8]}"
                       + (f"; WARNING: the pin also has {s['local']} commit(s) of the user's own that are not upstream"
                          if s["local"] else "; no local changes in the pin, so it can move straight to upstream"))
            if s.get("suggest_releases"):
                out.append("    NOTE: " + s["suggest_releases"])
            if s["missing"]:
                out.append("    example upstream changes not in the pin: " + "; ".join(m["subject"] for m in s["missing"][:3]))
            if s["watched_changes"]:
                out.append(f"    WARNING: upstream changed {len(s['watched_changes'])} file(s) this repo copies or depends on: "
                           f"{', '.join(s['watched_changes'][:8])}. Bumping {s['name']} needs follow-up work"
                           + (f": run `{s['after_update']}`" if s["after_update"] else "") + ".")
    behind = [s for s in states if s.get("behind")]
    if behind:
        worst = max(behind, key=lambda s: s["behind"])
        out.append(f"  Most behind: {worst['name']} ({worst['behind']}); least behind: "
                   f"{min(behind, key=lambda s: s['behind'])['name']} ({min(s['behind'] for s in behind)}).")
    out.append("  How updating works in this app: pins never move on their own. 'Request update' at the top of the "
               "Components panel covers every component that is behind; the 'Request update' on one component's row covers "
               "only that one. The user approves it on the Requests page, and the app moves those pins straight to their "
               "upstream's latest commit in ONE local commit. Components whose pin has the user's own commits are skipped. "
               "Nothing is pushed, and follow-up commands are only shown to the user, never run by the app.")
    return out


def attachments_block(repo: dict, attachments: list[dict]) -> str:
    """Expand the commits/files the user tagged into text the model can read.

    An item may name its own repo (a general chat, or a commit of another repo)."""
    parts = []
    home = repo
    for a in attachments[:MAX_ATTACHMENTS]:
        if a.get("type") == "ref":  # an item of the reference library (a folder, repo, PDF, zip, image...)
            from . import references
            try:
                text, _images = references.for_model(a["id"], REF_CHARS)
                parts.append(text)
            except Exception as e:
                parts.append(f"[Reference {a.get('id')} could not be read: {e}]")
            continue
        repo = store.get_repo(a["repo"]) if a.get("repo") else home
        if not repo or not repo.get("path"):
            continue
        try:
            if a.get("type") == "commit":
                d = gitops.commit_detail(repo["path"], a["id"], ATTACH_CHARS)
                parts.append(f"[Attached commit {d['sha'][:10]} by {d['author']} on {d['date'][:10]}]\n{d['message']}\n{d['stat']}\n"
                             f"{d['patch']}" + ("\n...(patch truncated)" if d["truncated"] else ""))
            elif a.get("type") == "file":
                root = Path(repo["path"]).resolve()
                f = (root / a["id"]).resolve()
                if root not in f.parents or not f.is_file():
                    continue
                text = f.read_text(encoding="utf-8", errors="replace")
                body = text[:ATTACH_CHARS] + ("\n...(file truncated)" if len(text) > ATTACH_CHARS else "")
                parts.append(f"[Attached file {a['id']}]\n{body}")
        except Exception as e:
            parts.append(f"[Attachment {a.get('id')} could not be read: {e}]")
    return "\n\n".join(parts)


# Cut-offs for memories put in the prompt. A score is 1.0 when the memory is
# linked to a file or commit the message names, else the share of the
# message's words it contains. Another repo's memory must be clearly about the
# same thing: a shared file or commit, or most of the same words.
OWN_MIN_SCORE = 0.3
OTHER_REPO_MIN_SCORE = 0.7
# Day logs are long; this much of each goes in the prompt.
DAYLOG_PROMPT_CHARS = 2500


def _relevant(m: dict, minimum: float) -> bool:
    return m.get("score") is None or m["score"] >= minimum


# Memories that describe the user (preferences, rules, decisions, notes) as
# opposed to the repo's history (commits, daily-check events).
USER_KINDS = {"chat", "note", "decision"}


def _memories(repo_id: str, message: str) -> tuple[list[dict], list[dict], list[dict]]:
    """(about the user, about the repo, from other repos) relevant to `message`."""
    # Commits are far more numerous than notes and preferences, so they would crowd
    # the latter out of one shared top-k. Search the two groups separately.
    own = [m for m in memory.search(message, repo_id=repo_id, kind="commit", k=5)
           + memory.search(message, repo_id=repo_id, exclude_kind="commit", k=5) if _relevant(m, OWN_MIN_SCORE)]
    # Other repos' memories only when they are clearly about the same thing;
    # loosely similar ones (another repo's "commits behind" chat) mislead the model.
    other = [m for m in memory.search(message, exclude=repo_id, k=4) if _relevant(m, OTHER_REPO_MIN_SCORE)]
    # "What did we do yesterday?" / "on 2026-11-01": that day's log, whatever its wording.
    logs = memory.day_logs(repo_id, memory.days_mentioned(message))
    own = logs + [m for m in own if m.get("id") not in {d["id"] for d in logs}]
    user = [m for m in own if m["kind"] in USER_KINDS]
    return user, [m for m in own if m["kind"] not in USER_KINDS], other


def _memory_block(repo_mem: list[dict], other: list[dict]) -> str:
    """Repo-history memories for the system prompt (user preferences go next to the question)."""
    parts = []
    if repo_mem:
        parts.append("What you remember about this repo:\n" + "\n".join(f"- [{m['kind']}] {_clip(m)}" for m in repo_mem))
    if other:
        parts.append("Possibly related, from other watched repos:\n" + "\n".join(
            f"- ({m['repo']}, {m['kind']}) {m['memory']}" for m in other))
    return "\n\n".join(parts)


def _clip(m: dict) -> str:
    text = m["memory"]
    if m.get("kind") == "daylog" and len(text) > DAYLOG_PROMPT_CHARS:
        text = text[:DAYLOG_PROMPT_CHARS] + " ...(rest of the log left out)"
    return text


def _preferences_block(user: list[dict]) -> str:
    """The user's own preferences and notes that bear on this message."""
    seen, lines = set(), []
    for m in user:
        if m["memory"] not in seen:
            seen.add(m["memory"])
            lines.append(f"- {m['memory']}")
    return ("What you know about me (follow these in your answer):\n" + "\n".join(lines)) if lines else ""


def _history(session: dict) -> list[dict]:
    """Most recent turns of the session that fit the character budget."""
    out, used = [], 0
    for m in reversed(session.get("messages", [])):
        if m.get("error"):
            continue
        used += len(m["content"])
        if used > HISTORY_CHARS:
            break
        if m["role"] == "agent":  # a coding agent's note: the model sees it as said in this chat
            out.append({"role": "assistant", "content": f"[Note from the coding agent] {m['content']}"})
        else:
            out.append({"role": m["role"], "content": m["content"]})
    return list(reversed(out))


GENERAL_PROMPT = """You are the assistant inside Upstream Manager, a web app that watches the user's git
repositories and their upstreams. This chat is not about one repository: below is a short overview of
every watched repo. You cannot run commands or open files; you only know what is in this message.
Answer from these facts, say when you would need more (the user can open the repo's own chat or tag
a commit), and never claim to have merged, pushed or changed anything."""


def general_facts() -> str:
    """A line or two per watched repo, for chats that are not about one repo."""
    lines = []
    for r in store.snapshot(store.all_repos()):
        focus = r.get("focus_branch")
        bits = []
        for u in r.get("upstreams") or []:
            if not u.get("enabled", True):
                continue
            try:
                c = upstream_check.compare_upstream(r["path"], u, focus)
            except Exception:
                continue
            bits.append(f"{c.name}/{c.branch}: " + (c.conflict_detail or "not compared") if c.missing_ref else
                        f"{c.name}/{c.branch}: {c.behind} behind, {c.ahead} ahead"
                        + (f", conflicts in {', '.join(c.conflict_files[:5])}" if c.conflict else ""))
        lines.append(f"- {r.get('name') or r['id']} (id {r['id']}, {r.get('path')}), focus {focus}: "
                     + ("; ".join(bits) or "no upstreams"))
    from . import services
    try:
        ints = "\n\n" + services.for_agents(live=False)
    except Exception:
        ints = ""
    return "Watched repositories:\n" + ("\n".join(lines) or "- none yet") + ints


def session_tags_block(repo: dict, session: dict) -> str:
    """What this chat is about (its tags), expanded for the model."""
    tags = session.get("tags") or []
    if not tags:
        return ""
    parts = []
    commits = [{"type": "commit", "id": t["id"], "repo": t.get("repo")} for t in tags if t["type"] == "commit"]
    for t in tags:
        if t["type"] in ("request", "push"):
            r = store.get_request(t["id"])
            if r:
                ups = "; ".join(f"{u.get('name')}/{u.get('branch')}: {u.get('behind')} commit(s) ({u.get('reason', '')})"
                                for u in r.get("upstreams") or [])
                what = r.get("type") or "merge"
                extra = (f" branch {r.get('branch')} to {r.get('remote')}" if what == "push" else "")
                parts.append(f"[Request {r['id']}: {what}{extra}, {r.get('status')}] {ups}"
                             + (f"\nResult: {'; '.join(o.get('detail', '') for o in r.get('result') or [])}" if r.get("result") else "")
                             + (f"\nAgent's summary: {r['summary']}" if r.get("summary") else ""))
            else:
                parts.append(f"[Request {t['id']}: no longer exists]")
        elif t["type"] == "pr":
            parts.append(f"[Pull request {t.get('label')}: {t.get('url') or t['id']}]")
    if commits:
        parts.append(attachments_block(repo, commits))
    return "This chat is about:\n\n" + "\n\n".join(p for p in parts if p)


def task_repo(repo: dict, session: dict) -> dict:
    """In a chat that works on a task, the repo is the task's branch folder (edits land there)."""
    from . import tasks, workspaces
    t = tasks.get(session.get("task")) if session.get("task") else None
    ws = t and ((t.get("where") or {}).get("workspace") or t.get("workspace"))
    if not ws or not repo.get("path"):
        return repo
    try:
        st = workspaces.status(repo, ws)
    except workspaces.WorkspaceError:
        return repo
    return {**repo, "path": st["path"], "task": {"title": t["title"], "branch": st["branch"], "onto": st["focus_branch"],
                                                  "commits": st["commits_beyond_focus"], "uncommitted": st["uncommitted"][:20]}}


def build_messages(repo: dict, session: dict, message: str, attachments: list[dict] | None = None,
                   prompts: tuple[str, str] | None = None) -> list[dict]:
    repo_prompt, general_prompt = prompts or (SYSTEM_PROMPT, GENERAL_PROMPT)
    if repo["id"] == store.GENERAL:
        system = general_prompt + "\n\n" + general_facts()
    else:
        system = repo_prompt + "\n\n" + repo_facts(repo)
    if repo.get("task"):
        tk = repo["task"]
        system += (f"\n\nThis chat works on the task \"{tk['title']}\" on its own branch {tk['branch']}"
                   f" (it goes into {tk['onto']} when the user approves). Your edits apply there, not to {tk['onto']}."
                   f" Commits on it so far: {tk['commits']}. Uncommitted files: {', '.join(tk['uncommitted']) or 'none'}."
                   " When a change is done, propose a commit message (subject line, blank line, why) for the user to edit.")
    about = session_tags_block(repo, session)
    if about:
        system += "\n\n" + about
    if repo["id"] != store.GENERAL:
        from . import wiki
        noted = wiki.about_text(repo)
        if noted:
            system += "\n\n" + noted
    user_mem, repo_mem, other_mem = _memories(repo["id"], message)  # one search per message
    if repo["id"] != store.GENERAL:
        from . import repo_refs
        listed = repo_refs.prompt_block(repo["id"])
        if listed:
            system += "\n\n" + listed
    mem = _memory_block(repo_mem, other_mem)
    if mem:
        system += "\n\n" + mem
    # Attachments go in the user's turn, right before the request: small models
    # ground on the latest user message far better than on a long system prompt.
    # Preferences go there too, for the same reason: a 4B model ignored "User
    # prefers small PRs" when it sat in the system prompt.
    att = attachments_block(repo, attachments or [])
    prefs = _preferences_block(user_mem)
    head = []
    if att:
        head.append(f"Attached files and commits (current contents, exactly as they are on disk):\n\n{att}")
    if prefs:
        head.append(prefs)
    user = "\n\n".join(head) + f"\n\n---\n\n{message}" if head else message
    images = _images(attachments or [])
    if images:  # a model that can see gets the pictures themselves (OpenAI-style content parts)
        user = [{"type": "text", "text": user}] + [{"type": "image_url", "image_url": {"url": i["url"]}} for i in images]
    return [{"role": "system", "content": system}, *_history(session), {"role": "user", "content": user}]


def _images(attachments: list[dict]) -> list[dict]:
    if not store.load_llm_config().get("vision"):
        return []
    from . import references
    out = []
    for a in attachments[:MAX_ATTACHMENTS]:
        if a.get("type") == "ref":
            try:
                out += references.for_model(a["id"])[1]
            except Exception:
                pass
    return out[:4]


def chat_via() -> str:
    """Who answers chats: "studio" (Hermes Studio's agent, which can read files) when Studio is set up,
    else "model" (one call to the app's own model). UPSTREAM_CHAT=studio|model forces it. There is no
    silent fallback: a chat set to Studio fails plainly when Studio is down."""
    forced = os.environ.get("UPSTREAM_CHAT", "").strip().lower()
    if forced in ("studio", "model"):
        return forced
    return "studio" if studio.settings()["enabled"] else "model"


def chat(repo_id: str, message: str, session_id: str | None = None, attachments: list[dict] | None = None) -> dict:
    """Send a chat message and return {ok, reply, error, session}."""
    repo = store.chat_owner(repo_id)
    if not repo:
        return {"ok": False, "error": "repo not found"}
    if not models_on():
        return {"ok": False, "error": MODELS_OFF, "reply": ""}
    session = store.get_session(repo_id, session_id)
    if chat_via() == "studio":
        return studio_chat.answer(repo_id, task_repo(repo, session), session, message, attachments)
    cfg = config()
    repo = task_repo(repo, session)
    messages = build_messages(repo, session, message, attachments)
    sent = store.add_chat_message(repo_id, session["id"], "user", message, attachments=attachments or None)
    memory.record_message(repo_id, session["id"], "user", message, sent["timestamp"])
    try:
        resp = requests.post(
            f"{cfg['base_url']}/chat/completions",
            json={
                "model": cfg["model"], "messages": messages, "max_tokens": MAX_TOKENS, "temperature": 0.5,
                # Reasoning models (Gemma 4, Qwen3.5) otherwise spend the whole budget
                # thinking; llama-server honours this per request, others ignore it.
                "chat_template_kwargs": {"enable_thinking": False},
            },
            headers=_headers(cfg["api_key"]), timeout=TIMEOUT,
        )
        resp.raise_for_status()
        choice = resp.json()["choices"][0]
        reply = (choice["message"].get("content") or "").strip()
        if not reply:
            raise ValueError(f"model returned no answer (finish_reason={choice.get('finish_reason')}); "
                             "it may have used all tokens on reasoning")
    except Exception as e:  # network / parse / API error / empty answer
        store.add_chat_message(repo_id, session["id"], "assistant", f"[LLM error: {e}]", error=True)
        return {"ok": False, "error": str(e), "reply": "", "session": session["id"]}

    proposed = [{k: v for k, v in edits.preview(repo["path"], e).items() if k != "_new"}
                for e in edits.parse(reply)] if repo.get("path") else []
    msg = store.add_chat_message(repo_id, session["id"], "assistant", reply, extra={"edits": proposed} if proposed else None)
    memory.record_message(repo_id, session["id"], "assistant", reply, msg["timestamp"])
    memory.learn_from_chat(repo_id, message, reply)
    index = len(store.get_session(repo_id, session["id"])["messages"]) - 1
    return {"ok": True, "reply": reply, "session": session["id"], "edits": msg.get("edits", []), "index": index}


def list_models(base_url: str | None = None, api_key: str | None = None, timeout: int = 10) -> tuple[list[str], str | None]:
    """Model ids the server offers, as (ids, error). Defaults to the saved connection."""
    if base_url is None:
        local = store.load_llm_config()
        base_url = os.environ.get("UPSTREAM_LLM_BASE_URL") or local.get("base_url") or ""
        api_key = os.environ.get("UPSTREAM_LLM_API_KEY") or local.get("api_key") or ""
    try:
        resp = requests.get(f"{base_url.rstrip('/')}/models", headers=_headers(api_key or ""), timeout=timeout)
        resp.raise_for_status()
        return [m["id"] for m in resp.json().get("data", []) if m.get("id")], None
    except Exception as e:
        return [], str(e)
