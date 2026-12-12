"""``hermes rollback`` — CLI surface over :mod:`hermes_cli.install_rollback`.

Restore INSTALL state (checkout commit, config files, plugin install metadata,
plugin trees) recorded before a change. This is NOT the conversation
checkpoint system (``hermes checkpoints`` / chat ``/rollback``) — the verbs
and help say so because both stores live under ``~/.hermes``.
"""

from __future__ import annotations

import argparse
import json
import sys


def register_cli(parser: argparse.ArgumentParser) -> None:
    """Wire the ``rollback`` verbs (bare ``hermes rollback`` lists)."""
    parser.set_defaults(func=cmd_list)
    subs = parser.add_subparsers(dest="rollback_command", metavar="COMMAND")

    p_list = subs.add_parser("list", help="List install checkpoints (newest first)")
    p_list.add_argument("--json", action="store_true", help="Machine-readable output")
    p_list.set_defaults(func=cmd_list)

    p_restore = subs.add_parser(
        "restore", help="Restore the INSTALL state (code, config, plugins) recorded by a checkpoint")
    p_restore.add_argument("change_id", help="A change-id from `hermes rollback list`")
    p_restore.add_argument("--restart", dest="restart", action="store_true", default=False,
                           help="Restart the gateway after restoring")
    p_restore.add_argument("--no-restart", dest="restart", action="store_false",
                           help="Leave the gateway running on the restored code (the default)")
    p_restore.add_argument("-y", "--yes", "--interrupt", dest="interrupt", action="store_true",
                           help="With --restart: proceed past live sessions (the gateway verb "
                                "still names what it interrupts)")
    p_restore.add_argument("--json", action="store_true", help="Machine-readable output")
    p_restore.set_defaults(func=cmd_restore)


def cmd_list(args: argparse.Namespace) -> int:
    from hermes_cli.install_rollback import list_checkpoints

    records = list_checkpoints()
    if getattr(args, "json", False):
        print(json.dumps(records, indent=2, default=str))
        return 0
    if not records:
        print("No install checkpoints. Nothing to roll back yet.")
        print("(These are INSTALL checkpoints; conversation checkpoints are `hermes checkpoints`.)")
        return 0
    for rec in records:
        checkout = rec.get("checkout") or {}
        commit = str(checkout.get("commit") or "")[:12] or "-"
        state = rec.get("outcome") or "open"
        actor = str(rec.get("actor") or "-")  # a stray manifest may lack the advisory field
        print(f"{rec.get('change_id')}  {rec.get('created_at')}  {actor:<5}  "
              f"code@{commit}  {state}  {rec.get('name') or ''}".rstrip())
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    from hermes_cli.install_rollback import restore
    from hermes_cli.install_rollback.errors import InstallRollbackError

    try:
        result = restore(args.change_id, restart=args.restart, interrupt=args.interrupt,
                         profile=getattr(args, "profile", None))
    except InstallRollbackError as exc:
        # The downgrade guard's refusal arrives here verbatim, recovery point included.
        print(str(exc), file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, default=str))
    else:
        for step in result["steps"]:
            print(f"  {'✓' if step['ok'] else '✗'} {step['name']}: {step['detail']}")
        print(f"Restored install checkpoint {result['change_id']}"
              + (" and restarted the gateway." if result["restarted"] else "."))
    return 0
