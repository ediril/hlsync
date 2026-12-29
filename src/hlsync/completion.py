"""Tab completion candidate resolution for HLSync commands, profiles, and paths."""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from hlsync.config import ApplicationConfiguration, ConfigurationError

CompletionMode = Literal["candidates", "files", "directories"]

PROFILE_NAME_COMMANDS = frozenset(
    {"cd", "connect", "profile", "remove", "root", "update"}
)
PATH_COMMANDS = frozenset({"diff", "exclude", "include", "list", "pull", "push"})
FILE_EXIT_STATUS = 2
DIRECTORY_EXIT_STATUS = 3


@dataclass(frozen=True)
class CompletionResult:
    """Outcome of a tab-completion query.

    In 'candidates' mode, ``items`` are literal completion words (exit 0).
    In 'files' (exit 2) or 'directories' (exit 3) mode, the shell completes
    filesystem entries relative to ``base_directory`` (or cwd when None).
    """

    mode: CompletionMode = "candidates"
    items: tuple[str, ...] = ()
    base_directory: str | None = None

    @property
    def exit_status(self) -> int:
        if self.mode == "files":
            return FILE_EXIT_STATUS
        if self.mode == "directories":
            return DIRECTORY_EXIT_STATUS
        return 0


def _subparsers_map(
    parser: argparse.ArgumentParser,
) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _option_actions(parser: argparse.ArgumentParser) -> dict[str, argparse.Action]:
    mapping: dict[str, argparse.Action] = {}
    for action in parser._actions:
        for option in action.option_strings:
            mapping[option] = action
    return mapping


def _all_option_strings(
    parser: argparse.ArgumentParser,
    *,
    exclude_dests: frozenset[str] = frozenset(),
) -> list[str]:
    options: list[str] = []
    for action in parser._actions:
        if action.dest in exclude_dests:
            continue
        options.extend(action.option_strings)
    return sorted(options)


def _filter_prefix(candidates: Iterable[str], prefix: str) -> CompletionResult:
    matched = tuple(
        sorted({item for item in candidates if item.startswith(prefix)})
    )
    return CompletionResult("candidates", matched)


def _scan_subcommand_args(
    rest: list[str],
    option_actions: dict[str, argparse.Action],
) -> tuple[argparse.Action | None, int, set[str], bool]:
    """Scan already-typed arguments after a resolved command name."""
    expecting: argparse.Action | None = None
    positional_count = 0
    seen_flags: set[str] = set()
    after_double_dash = False

    for word in rest:
        if expecting is not None:
            expecting = None
            continue
        if after_double_dash:
            positional_count += 1
            continue
        if word == "--":
            after_double_dash = True
            continue
        if word.startswith("--"):
            option_name, sep, _ = word.partition("=")
            action = option_actions.get(option_name)
            if action is not None:
                seen_flags.add(action.dest)
                if not sep and action.nargs != 0:
                    expecting = action
            continue
        if word.startswith("-") and len(word) > 1:
            action = option_actions.get(word)
            if action is not None:
                seen_flags.add(action.dest)
                if action.nargs != 0:
                    expecting = action
                continue
            # Short option cluster such as -pr or -j4.
            for index, char in enumerate(word[1:]):
                short_action = option_actions.get(f"-{char}")
                if short_action is None:
                    break
                seen_flags.add(short_action.dest)
                if short_action.nargs != 0:
                    if index == len(word) - 2:
                        expecting = short_action
                    break
            continue
        positional_count += 1

    return expecting, positional_count, seen_flags, after_double_dash


def _active_profile_root(
    configuration: ApplicationConfiguration,
    prefix: str | None,
    cwd: Path | None,
) -> str | None:
    if prefix is not None:
        profile = configuration.profiles.get(prefix)
        root = profile.local_root if profile is not None else None
    elif cwd is None:
        return None
    else:
        try:
            resolved = cwd.resolve()
        except OSError:
            return None
        active = configuration.profile_for_path(resolved)
        root = active[1].local_root if active is not None else None
    if root is None or not os.path.isdir(root):
        return None
    return root


def complete_words(
    words: list[str],
    configuration: ApplicationConfiguration,
    parser: argparse.ArgumentParser,
    *,
    canonical_commands: tuple[str, ...],
    command_aliases: dict[str, str],
    profile_aware_commands: frozenset[str],
    max_upload_jobs: int,
    resolve_invocation: Callable[[list[str]], tuple[list[str], str | None]],
    cwd: Path | None = None,
) -> CompletionResult:
    """Resolve tab-completion results for the partial command line ``words``.

    ``words`` contains the arguments after ``hlsync`` up to and including the
    word currently being completed (which may be empty). Completion is strictly
    local and read-only.
    """
    *done, current = words or [""]
    profiles = sorted(configuration.profiles)

    if not done:
        if current.startswith("-"):
            return _filter_prefix(_all_option_strings(parser), current)
        return _filter_prefix((*canonical_commands, *profiles), current)

    if (
        len(done) == 1
        and done[0] in configuration.profiles
        and done[0] not in canonical_commands
        and done[0] not in command_aliases
    ):
        if current.startswith("-"):
            return CompletionResult()
        return _filter_prefix(profile_aware_commands, current)

    try:
        resolved, prefix = resolve_invocation(list(done))
    except ConfigurationError:
        return CompletionResult()

    if not resolved:
        return CompletionResult()
    command, *rest = resolved
    if prefix is not None and command not in profile_aware_commands:
        return CompletionResult()

    subparser = _subparsers_map(parser).get(command)
    if subparser is None:
        return CompletionResult()

    option_actions = _option_actions(subparser)
    expecting, positional_count, seen_flags, after_double_dash = _scan_subcommand_args(
        rest, option_actions
    )

    if expecting is not None:
        if expecting.choices is not None:
            return _filter_prefix(
                (str(choice) for choice in expecting.choices), current
            )
        if expecting.dest == "local_root":
            return CompletionResult("directories")
        if expecting.dest == "resume":
            root = _active_profile_root(configuration, prefix, cwd)
            if root is None:
                return CompletionResult()
            return CompletionResult("directories", base_directory=root)
        if expecting.dest == "jobs":
            return _filter_prefix(
                (str(number) for number in range(1, max_upload_jobs + 1)), current
            )
        return CompletionResult()

    if not after_double_dash and current.startswith("-"):
        if current.startswith("--") and "=" in current:
            option_name, _, value = current.partition("=")
            action = option_actions.get(option_name)
            if action is not None and action.choices is not None:
                return _filter_prefix(
                    (f"{option_name}={choice}" for choice in action.choices),
                    current,
                )
            return CompletionResult()
        excluded = frozenset({"common_rules"}) if prefix is not None else frozenset()
        return _filter_prefix(
            _all_option_strings(subparser, exclude_dests=excluded),
            current,
        )

    if command in PROFILE_NAME_COMMANDS:
        if prefix is None and positional_count == 0:
            return _filter_prefix(profiles, current)
        return CompletionResult()

    if command == "help":
        if positional_count == 0:
            return _filter_prefix(canonical_commands, current)
        return CompletionResult()

    if command in PATH_COMMANDS:
        if "remote" in seen_flags or "common_rules" in seen_flags:
            return CompletionResult()
        if prefix is None:
            return CompletionResult("files")
        profile = configuration.profiles.get(prefix)
        if profile is None or profile.local_root is None:
            return CompletionResult()
        if not os.path.isdir(profile.local_root):
            return CompletionResult()
        return CompletionResult("files", base_directory=profile.local_root)

    return CompletionResult()
