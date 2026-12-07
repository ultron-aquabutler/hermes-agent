"""``hermes memory`` subcommand parser."""

from __future__ import annotations

from typing import Callable

from hermes_cli.subcommands._shared import add_yes_flag


def build_memory_parser(subparsers, *, cmd_memory: Callable) -> None:
    """Attach the ``memory`` subcommand to ``subparsers``."""
    memory_parser = subparsers.add_parser(
        "memory", help="Configure external memory provider",
        description="Set up and manage external memory provider plugins.\n\n"
            "Bundled providers: retaindb, byterover.\n"
            "Catalog providers (e.g. honcho, hindsight, supermemory,\n"
            "mem0, openviking, holographic): hermes plugins install <name>.\n\n"
            "Only one external provider can be active at a time.\n"
            "Built-in memory (MEMORY.md/USER.md) is always active.")
    memory_sub = memory_parser.add_subparsers(dest="memory_command")
    _setup_parser = memory_sub.add_parser(
        "setup", help="Interactive provider selection and configuration")
    _setup_parser.add_argument(
        "provider", nargs="?", default=None,
        help="Provider to configure directly (e.g. honcho), skipping the picker")
    memory_sub.add_parser("status", help="Show current memory provider config")
    memory_sub.add_parser("off", help="Disable external provider (built-in only)")
    _reset_parser = memory_sub.add_parser(
        "reset", help="Erase all built-in memory (MEMORY.md and USER.md)")
    add_yes_flag(_reset_parser)
    _reset_parser.add_argument(
        "--target", choices=["all", "memory", "user"], default="all",
        help="Which store to reset: 'all' (default), 'memory', or 'user'")

    # Feedback verbs — programmatic control over a fact in an agent's
    # built-in memory store. The Telegram button path was removed on
    # 2026-12-07 (Bryan's directive: automate the memory system, no
    # user intervention), so these CLI verbs are now the only way to
    # confirm/remove a fact by hand. They and the report both go through
    # the SAME implementation (tools/memory_feedback.py), so there is
    # still only one index space.
    _feedback_parent = memory_sub.add_parser(
        "feedback", help="Confirm or correct a fact in an agent's built-in memory store")
    _feedback_sub = _feedback_parent.add_subparsers(dest="memory_feedback_command")
    for _verb, _help in (("confirm", "Raise the weight of a fact"),
                         ("correct", "Remove a fact from the store")):
        _verb_parser = _feedback_sub.add_parser(_verb, help=_help)
        _verb_parser.add_argument(
            "fact", help="<target>:<idx>, e.g. memory:0 (target is 'memory' or 'user')")
        _verb_parser.add_argument("--agent", required=True, help="Agent whose store holds the fact")
        _verb_parser.add_argument("--hermes-home", default=None, help="Override HERMES_HOME")

    memory_parser.set_defaults(func=cmd_memory)
