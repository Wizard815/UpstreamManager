"""The upstream watch: one notification per new upstream head, retried when delivery fails."""
from types import SimpleNamespace as NS

import pytest

from upstream_upkeep import notify, store, sync, watch
from upstream_upkeep.forges import RepoRef
from upstream_upkeep.sync import Pair


def status(sha="aaa", behind=3, ahead=0, errors=()):
    rec = NS(name="studio", errors=[], upstream=NS(ref=RepoRef("github", "them", "studio"), url="u"),
             fork_copy=NS(ref=RepoRef("github", "me", "studio")))
    return NS(record=rec, errors=list(errors), pairs=[Pair("main", "main", state="diverged" if ahead else "behind",
                                                           behind=behind, ahead=ahead, upstream_sha=sha)])


@pytest.fixture
def world(monkeypatch):
    w = NS(statuses=[status()], sent=[], ok=True, titles=["fix a security hole", "add thing"])
    monkeypatch.setattr(sync, "run", lambda **kw: {"statuses": w.statuses, "errors": [], "applied": []}
                        if kw["dry_run"] else pytest.fail("the watch must only read"))
    monkeypatch.setattr(watch, "subjects", lambda *a: w.titles)
    monkeypatch.setattr(watch, "summarize", lambda *a: "")

    def deliver(entry, settings):
        w.sent.append(entry)
        entry["sent"] = [{"channel": "webhook", "ok": w.ok}]
    monkeypatch.setattr(notify, "_deliver", deliver)
    return w


def test_tells_once_per_upstream_head(world):
    assert watch.run()["notified"]
    assert "studio: 3 behind, clean" in world.sent[0]["message"]
    assert "fix a security hole" in world.sent[0]["message"]
    assert not watch.run()["notified"]
    assert len(world.sent) == 1
    world.statuses = [status(sha="bbb", behind=5, ahead=2)]
    assert watch.run()["notified"]
    assert "needs a merge" in world.sent[1]["message"]


def test_failed_delivery_is_tried_again(world):
    world.ok = False
    assert not watch.run()["notified"]
    world.ok = True
    assert watch.run()["notified"]
    assert len(world.sent) == 2


def test_errors_are_reported_once(world):
    world.statuses = [status(sha="aaa", errors=["upstream is gone"])]
    watch.run()
    watch.run()
    assert len(world.sent) == 1 and "upstream is gone" in world.sent[0]["message"]
    assert store.settings()["watch"]["errors"] == ["studio: upstream is gone"]


def test_webhook_carries_the_token(monkeypatch):
    calls = []
    monkeypatch.setenv("UPSTREAM_NOTIFY_WEBHOOK", "http://hook.test/x")
    monkeypatch.setenv("UPSTREAM_NOTIFY_WEBHOOK_TOKEN", "s3cret")
    monkeypatch.setattr(notify.requests, "post", lambda url, **kw: calls.append(kw) or NS(status_code=200))
    notify.notify("upstream", "t", "m", wait=True)
    assert calls[0]["headers"] == {"Authorization": "Bearer s3cret"}


def test_api_runs_it(world, client):
    assert client.post("/api/watch/run", json={}).get_json()["ok"]
    assert client.get("/api/watch").get_json()["behind"][0]["repo"] == "studio"


def test_a_long_list_keeps_every_fork(world):
    many = []
    for i in range(20):
        st = status(sha=f"s{i}", behind=1000, ahead=5)
        st.record.name = f"a-rather-long-fork-name-{i:02d}"
        st.record.fork_copy.ref = RepoRef("github", "me", st.record.name)
        many.append(st)
    world.statuses, world.titles = many, ["x" * 120] * 3
    watch.run()
    assert all(f"a-rather-long-fork-name-{i:02d}: 1000 behind" in world.sent[0]["message"] for i in range(20))
