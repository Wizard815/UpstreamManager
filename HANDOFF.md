# Handoff: UpstreamManager

For any model or person picking this repo up without the earlier chats. Written 2026-12-24. Code and docs in this repo win over this page when they differ.

Tracks the upstream projects behind Wizard's forks.

## Read first
- `README.md`, `docs/`.
- Handoff share: `threads/upstream-manager-ideas.md`.

## Where things stand
- PR 3 (send an idea to Studio) is merged and live.
- PR 2 (one interface for GitHub and Forgejo) is open and old.

## Next steps
- Wizard links Studio once; then test one idea from end to end.
- Decide PR 2.

## Build and check
- `pytest`.

## Don't
- Don't add more chat or agent features. Wizard wants it to stay about upstreams.
- Don't open its port to more machines: it has no login.
- Don't put addresses, hostnames, logins, people's names or keys in this repo. Secrets live in environment files on the servers; docs name the variable only.
- Don't deploy, restart or change live settings without Wizard's OK. Tag the running image first so there is a way back.

## The rest of the notes
The full handoff (all systems, live paths, per-topic notes, project memory) is on the homelab NAS share: `HomeLab/handoff/START-HERE.md`. It isn't in this repo because it holds private details.
