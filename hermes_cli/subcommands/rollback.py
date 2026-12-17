"""``hermes rollback`` subcommand parser (install-state checkpoints)."""

from __future__ import annotations


def build_rollback_parser(subparsers) -> None:
    """Attach the ``rollback`` subcommand to ``subparsers``."""
    rollback_parser = subparsers.add_parser(
        "rollback", help="Roll the INSTALL (code/config/plugins) back to a checkpoint",
        description="Restore a recorded install checkpoint: the checkout commit, config files, "
        "plugin install metadata, and plugin trees captured before a change. This restores "
        "INSTALL state only — session and kanban databases are never touched. Conversation "
        "checkpoints are a different feature: see 'hermes checkpoints' and the chat /rollback "
        "command.")
    from hermes_cli.install_rollback import register_cli as _register_rollback_cli
    _register_rollback_cli(rollback_parser)
