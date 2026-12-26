"""`upstream-manager repos ...`: every repo on GitHub and Forgejo, its upstream, and keeping forks level.

    upstream-manager repos forges                       which forges are set up, and who the tokens belong to
    upstream-manager repos status [-v] [--json]         one row per repo; -v explains every repo that needs something
            [--forge github|forgejo] [--needs ok|behind|diverged|differs|attention|errors]
            [--branches default|shared] [--owner NAME] [REPO ...]
    upstream-manager repos sync [--apply] [REPO ...]    the plan (dry run); --apply fast-forwards forks that are only
                                                        behind and runs stale mirrors. Never merges, deletes or force-pushes.
    upstream-manager repos link-parents [--apply]       give tracked clones of forks an `upstream` remote for the fork's
                                                        parent, compared on the parent's default branch

Same as `uv run python -m upstream_upkeep.repos_cli ...`.
"""
from __future__ import annotations

import argparse
import json
import sys


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="upstream-manager repos", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("forges", help="the forges set up, and the account each token belongs to")
    for name in ("status", "sync"):
        s = sub.add_parser(name)
        s.add_argument("repos", nargs="*", help="only these (name, owner/name or forge:owner/name)")
        s.add_argument("--forge", help="only repos with a copy on this forge (github, forgejo, ...)")
        s.add_argument("--needs", choices=["ok", "behind", "diverged", "differs", "attention", "errors"])
        s.add_argument("--branches", choices=["default", "shared"], default="shared",
                       help="compare only default branches, or also every branch the upstream shares (default)")
        s.add_argument("--owner", help="list this user's or org's repos instead of your own")
        s.add_argument("--json", action="store_true")
        s.add_argument("-v", "--verbose", action="store_true")
        if name == "sync":
            s.add_argument("--apply", action="store_true", help="carry out the fast-forwards and mirror syncs")
    lp = sub.add_parser("link-parents")
    lp.add_argument("--apply", action="store_true")
    return p


def _forges_cmd() -> int:
    from . import forges
    rc = 0
    for f in forges.configured():
        try:
            who = f.whoami()
            extra = ""
            if f.kind == "gitea":
                extra = f"  version {f.version()}"
            print(f"{f.id:10} {f.kind:7} {f.web_url}  as {who}{extra}")
        except forges.ForgeAPIError as e:
            print(f"{f.id:10} {f.kind:7} {f.web_url}  ERROR: {e}")
            rc = 1
    return rc


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.cmd == "forges":
        return _forges_cmd()
    if args.cmd == "link-parents":
        from . import registry
        out = registry.link_fork_parents(apply=args.apply)
        for line in out:
            print(line)
        if not args.apply and any(line.startswith("would") for line in out):
            print("\n(dry run: add --apply to make these changes)")
        return 0
    from . import sync
    res = sync.run(dry_run=not getattr(args, "apply", False), names=args.repos or None, needs=args.needs,
                   forge=args.forge, branches=args.branches, owner=args.owner)
    if args.json:
        print(json.dumps({**res, "statuses": [s.to_dict() for s in res["statuses"]]}, indent=2, default=str))
        return 0
    print(sync.render(res["statuses"], verbose=args.verbose or args.cmd == "sync"))
    for e in res["errors"]:
        print(f"error: {e}", file=sys.stderr)
    if args.cmd == "sync":
        if res["dry_run"]:
            n = sum(1 for s in res["statuses"] for a in s.actions if a["action"] in sync.SAFE_ACTIONS)
            print(f"\nDry run: {n} action(s) planned. Run again with --apply to carry them out.")
        else:
            ok = sum(1 for a in res["applied"] if a["result"]["ok"])
            print(f"\nApplied {ok} of {len(res['applied'])} action(s).")
            for a in res["applied"]:
                r = a["result"]
                print(f"  {'ok ' if r['ok'] else 'NO '} {a['repo']}: {a['detail']} -> {r['action']}: {r['detail']}")
    print(f"\n{len(res['statuses'])} repo(s) in {res['seconds']}s", file=sys.stderr)
    return 1 if res["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
