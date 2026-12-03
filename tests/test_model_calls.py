"""The Model calls switch: off stops every model call (chat, memory, day logs) without stopping the app, and is saved."""
import pytest

from upstream_upkeep import llm, memory, registry, store


def test_model_calls_switch_stops_chat_before_anything_is_sent(client, repos, monkeypatch):
    _, mine = repos
    registry.add_repo(str(mine), None, "mine")
    sent = []
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: sent.append(a) or (_ for _ in ()).throw(AssertionError("no model call")))
    assert client.get("/api/model-calls").get_json()["on"] is True
    assert client.put("/api/model-calls", json={"on": False}, headers={"X-Upstream-Client": "agent"}).status_code == 403
    assert client.put("/api/model-calls", json={"on": False}).get_json()["on"] is False
    r = client.post("/api/repo/mine/chat", json={"message": "what changed upstream?"}).get_json()
    assert r["ok"] is False and "switched off" in r["error"] and sent == []
    with pytest.raises(RuntimeError, match="switched off"):
        memory._complete("s", "u", 10)
    assert store.settings()["model_calls"] == "off"          # saved with the other settings, so a restart keeps it
    assert client.put("/api/model-calls", json={"on": True}).get_json()["on"] is True


def test_model_calls_env_forces_it_off(client, monkeypatch):
    monkeypatch.setenv("UPSTREAM_MODEL_CALLS", "off")
    assert client.get("/api/model-calls").get_json() == {"ok": True, "on": False, "forced_off": True}
