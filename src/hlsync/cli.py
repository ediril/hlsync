from __future__ import annotations

import argparse
import os
import select
import shlex
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TextIO, TypeVar

from hlsync import __version__
from hlsync.comparison import (
    ComparisonEntry,
    ComparisonPlan,
    build_comparison,
    mark_untraversed_directories,
)
from hlsync.completion import complete_words
from hlsync.config import (
    PROTOCOLS,
    ApplicationConfiguration,
    CommonRuleStore,
    ConfigurationError,
    ConfigurationStore,
    ProfileConfiguration,
    RuleUpdate,
    canonical_local_root,
    validate_profile_name,
)
from hlsync.gitignore import GitIgnores
from hlsync.pattern_operands import (
    PatternOperandError,
    add_pattern_operands,
    normalize_pattern_operands,
)
from hlsync.progress import DirectoryReadProgress
from hlsync.rules import (
    RuleError,
    RuleSet,
    SyncRule,
    patterns_from_common_operands,
    patterns_from_operands,
    patterns_from_remote_operands,
)
from hlsync.selection import (
    DirectoryContentsSelection,
    FileSelection,
    FileSelector,
    FileSelectorSet,
    SelectionError,
)
from hlsync.sftp import SFTPTransport
from hlsync.shell import (
    ShellSetupError,
    display_path,
    install_shell_function,
    login_shell,
    startup_file,
)
from hlsync.snapshot import (
    SnapshotError,
    TreeEntry,
    TreeSnapshot,
    list_local_directory,
    local_directory_exists,
    snapshot_local,
)
from hlsync.transfer import (
    TransferError,
    TransferIssue,
    TransferOperation,
    TransferResult,
    execute_transfer,
    planned_transfer_operations,
    preflight_transfer,
)
from hlsync.transport import (
    ExplicitFTPSTransport,
    PathOperationError,
    RemoteTransport,
    TransportError,
)

_EntryT = TypeVar("_EntryT")

_RESET = "\033[0m"
_PROMPT_COLOR = "\033[1;36m"
_SUCCESS_COLOR = "\033[1;32m"
_WARNING_COLOR = "\033[1;33m"
_ERROR_COLOR = "\033[1;31m"
_DIRECTORY_COLOR = "\033[38;5;75m"
_EXCLUDED_DIRECTORY_COLOR = "\033[38;5;24m"
_COLLAPSED_DIRECTORY_COLOR = "\033[3;38;5;24m"
_DIFF_MARKER_COLORS = {
    "+": "\033[38;5;82m",
    "~": "\033[33m",
    "-": "\033[31m",
    "?": "\033[35m",
    "x": "\033[90m",
    "#": "\033[90m",
    "r": "\033[38;5;30m",
    "l": "\033[38;5;51m",
}
_TRANSFER_MARKERS = {
    "add": "+",
    "update": "~",
    "delete": "-",
    "create": "+",
}


@dataclass(frozen=True)
class _TraversalRoot:
    path: PurePosixPath
    include_container: bool = False


@dataclass(frozen=True)
class _PendingDiffDirectory:
    path: PurePosixPath
    has_local: bool
    has_remote: bool
    include_container: bool
    is_root: bool
    display_root: PurePosixPath | None
    display_anchor: bool


@dataclass(frozen=True)
class _PendingDiffOutput:
    entry: ComparisonEntry
    collapsed_paths: frozenset[str]
    display_root: PurePosixPath | None


CANONICAL_COMMANDS = (
    "create",
    "connect",
    "update",
    "remove",
    "root",
    "cd",
    "profile",
    "profiles",
    "list",
    "diff",
    "push",
    "pull",
    "rules",
    "exclude",
    "include",
    "setup",
    "help",
    "version",
)
COMMAND_ALIASES = {"ls": "list", "lsr": "list"}
PROFILE_AWARE_COMMANDS = frozenset(
    {
        "connect",
        "update",
        "remove",
        "root",
        "profile",
        "list",
        "diff",
        "push",
        "pull",
        "rules",
        "exclude",
        "include",
    }
)
COMPLETE = "__complete"
"""The hidden command the shell completion function calls."""


def _add_included_only_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-i",
        "--inc",
        "--included-only",
        dest="included_only",
        action="store_true",
        help="show only included paths",
    )


def _add_yes_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="answer yes to confirmation prompts",
    )


def _active_options(arguments: argparse.Namespace) -> str | None:
    options: list[str] = []
    if getattr(arguments, "remote", False):
        options.append("remote (--remote)")
    if getattr(arguments, "pull", False):
        options.append("pull perspective (--pull)")
    if getattr(arguments, "recursive", False):
        options.append("recursive (-r)")
    if getattr(arguments, "shallow", False):
        options.append("shallow (-s)")
    if getattr(arguments, "show_all", False):
        options.append("all entries (-a)")
    if getattr(arguments, "included_only", False):
        options.append("included paths only (-i)")
    if getattr(arguments, "include_excluded", False):
        options.append("include excluded paths (-x)")
    if getattr(arguments, "prune", False):
        options.append("prune remote-only paths (-p)")
    if getattr(arguments, "force", False):
        options.append("overwrite newer destinations (--force)")
    if getattr(arguments, "paged", False):
        options.append("paged output (--paged)")
    if getattr(arguments, "resume", None) is not None:
        options.append(f"resume at {arguments.resume!r} (--resume)")
    if not options:
        return None
    return f"Options: {'; '.join(options)}."


def _add_recursive_depth_arguments(parser: argparse.ArgumentParser) -> None:
    depth = parser.add_mutually_exclusive_group()
    depth.add_argument(
        "-r", "--recursive", action="store_true",
        help="recurse into selected directories (default)",
    )
    depth.add_argument(
        "-s", "--shallow", action="store_true",
        help="process immediate contents without entering child directories",
    )


DEFAULT_UPLOAD_JOBS = 4
MAX_UPLOAD_JOBS = 10


def _upload_job_count(value: str) -> int:
    if not value.isdigit() or not 1 <= int(value) <= MAX_UPLOAD_JOBS:
        raise argparse.ArgumentTypeError(
            f"must be a whole number from 1 to {MAX_UPLOAD_JOBS}"
        )
    return int(value)


def _open_upload_sessions(
    profile: ProfileConfiguration,
    jobs: int,
    files: int,
    sessions: ExitStack,
    progress: TextIO,
) -> tuple[RemoteTransport, ...]:
    wanted = min(jobs, files)
    opened: list[RemoteTransport] = []
    refusal: TransportError | None = None
    for _ in range(wanted - 1):
        try:
            opened.append(sessions.enter_context(_open_transport(profile)))
        except TransportError as error:
            refusal = error
            break
    connections = len(opened) + 1
    noun = "connection" if connections == 1 else "connections"
    if refusal is not None:
        message = (
            f"Using {connections} of {wanted} connections; "
            f"the server refused more: {refusal}"
        )
    elif wanted < jobs:
        message = f"Using {connections} {noun}, one per file."
    else:
        message = f"Using {connections} {noun}."
    print(message, file=progress, flush=True)
    return tuple(opened)


def _add_profile_options(parser: argparse.ArgumentParser, *, creating: bool) -> None:
    """The profile settings that create records and update changes."""

    def default(text: str) -> str:
        return f"default: {text}" if creating else "default: unchanged"

    parser.add_argument(
        "--protocol",
        choices=tuple(PROTOCOLS),
        default="ftps" if creating else None,
        help=f"transfer protocol ({default('ftps')})",
    )
    parser.add_argument(
        "--host", help=f"server host ({default(_protocol_defaults('host_env'))})"
    )
    parser.add_argument(
        "--port", type=int, help=f"server port ({default(_protocol_defaults('port'))})"
    )
    parser.add_argument(
        "--username-env",
        help=(
            "username environment variable "
            f"({default(_protocol_defaults('username_env'))})"
        ),
    )
    parser.add_argument(
        "--password-env",
        help=(
            "password environment variable "
            f"({default(_protocol_defaults('password_env'))})"
        ),
    )
    parser.add_argument(
        "-r",
        "--remote-root",
        metavar="PATH",
        help=(
            "server folder; a relative path starts at the login folder "
            f"({default('the profile name')})"
        ),
    )
    parser.add_argument(
        "--local-root",
        metavar="PATH",
        help=(
            "local profile directory; when omitted, offer the current "
            "directory and prompt for another if declined"
            if creating
            else "local profile directory, such as . for the current one"
        ),
    )


def _protocol_defaults(field: str) -> str:
    return ", ".join(
        f"{getattr(defaults, field)} for {protocol.upper()}"
        for protocol, defaults in PROTOCOLS.items()
    )


def _open_transport(profile: ProfileConfiguration) -> RemoteTransport:
    if profile.type == "sftp":
        return SFTPTransport(profile)
    return ExplicitFTPSTransport(profile)


def _connecting(profile: ProfileConfiguration) -> str:
    return f"Connecting securely over {profile.type.upper()}..."


def _add_include_excluded_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-x", "--include-excluded", action="store_true",
        help="treat locally excluded paths as included for this command",
    )


def _resolve_command_name(
    value: str,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> str:
    if value in CANONICAL_COMMANDS:
        return value
    if value in COMMAND_ALIASES:
        return COMMAND_ALIASES[value]
    matches = tuple(
        command for command in CANONICAL_COMMANDS if command.startswith(value)
    )
    if not matches:
        raise ConfigurationError(f"unknown command '{value}'")
    if len(matches) > 1:
        is_terminal = getattr(stdin, "isatty", None)
        if stdin is not None and stdout is not None and is_terminal and is_terminal():
            print(f"'{value}' matches multiple commands:\n", file=stdout)
            for index, command in enumerate(matches, start=1):
                print(f"  {index}. {command}", file=stdout)
            while True:
                print(
                    _style_prompt(f"\nChoose a command [1-{len(matches)}]: ", stdout),
                    end="",
                    file=stdout,
                    flush=True,
                )
                answer = stdin.readline()
                if answer == "":
                    raise ConfigurationError("command selection cancelled")
                try:
                    selection = int(answer.strip())
                except ValueError:
                    selection = 0
                if 1 <= selection <= len(matches):
                    return matches[selection - 1]
                print("Enter one of the listed numbers.", file=stdout)
        raise ConfigurationError(
            f"ambiguous command '{value}': {', '.join(matches)}"
        )
    return matches[0]


def _could_be_command(value: str) -> bool:
    return value in COMMAND_ALIASES or any(
        command.startswith(value) for command in CANONICAL_COMMANDS
    )


def _resolve_invocation(
    raw_arguments: list[str],
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> tuple[list[str], str | None]:
    if not raw_arguments or raw_arguments[0].startswith("-"):
        return raw_arguments, None
    first = raw_arguments[0]
    if (
        first not in CANONICAL_COMMANDS
        and first not in COMMAND_ALIASES
        and len(raw_arguments) > 1
        and not raw_arguments[1].startswith("-")
        and _could_be_command(raw_arguments[1])
    ):
        profile_name = validate_profile_name(first)
        raw_arguments = raw_arguments[1:]
        remote_list_alias = raw_arguments[0] == "lsr"
        raw_arguments[0] = _resolve_command_name(
            raw_arguments[0], stdin=stdin, stdout=stdout
        )
        if remote_list_alias:
            raw_arguments.insert(1, "--remote")
        return raw_arguments, profile_name
    remote_list_alias = first == "lsr"
    raw_arguments[0] = _resolve_command_name(first, stdin=stdin, stdout=stdout)
    if remote_list_alias:
        raw_arguments.insert(1, "--remote")
    return raw_arguments, None


def _validate_profile_prefix(arguments: argparse.Namespace) -> None:
    profile_name = getattr(arguments, "profile_prefix", None)
    if profile_name is not None and getattr(arguments, "common_rules", False):
        raise ConfigurationError("a profile prefix cannot be combined with --common")
    if profile_name is not None and arguments.command not in PROFILE_AWARE_COMMANDS:
        raise ConfigurationError(
            f"profile prefix '{profile_name}' cannot be used with "
            f"'{arguments.command}'"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hlsync",
        description=(
            "Transfer mapped files over FTPS or SFTP. Run commands "
            "inside a mapped profile; prefix a command with a profile only for "
            "a one-command override. Commands may be shortened to any unique "
            "prefix."
        ),
    )
    parser.add_argument("-v", "--version", action="version", version=__version__)
    parser.add_argument(
        "--legend",
        action="store_true",
        help="show diff symbols and exit",
    )
    subparsers = parser.add_subparsers(dest="command")

    create_parser = subparsers.add_parser(
        "create",
        help="create an FTPS or SFTP profile with a mapped local root",
        usage="hlsync create PROFILE [-r PATH] [OPTIONS]",
        description=(
            "Create a profile using environment-variable credentials; SFTP "
            "also uses your SSH keys. Without --local-root, choose the current "
            "or another directory."
        ),
    )
    create_parser.add_argument(
        "profile_name", metavar="PROFILE", help="new profile name"
    )
    _add_profile_options(create_parser, creating=True)
    _add_yes_argument(create_parser)

    connect_parser = subparsers.add_parser(
        "connect",
        help="verify a profile's connection",
        usage="hlsync connect [PROFILE]\n       hlsync PROFILE connect",
        description=(
            "Check the secure connection, then disconnect. Infer the profile "
            "from the current directory unless named."
        ),
    )
    connect_parser.add_argument(
        "profile_name",
        nargs="?",
        metavar="PROFILE",
        help="profile name; inferred from the current directory when omitted",
    )

    update_parser = subparsers.add_parser(
        "update",
        help="change a profile's connection or roots",
        usage=(
            "hlsync update [PROFILE] [OPTIONS]\n"
            "       hlsync PROFILE update [OPTIONS]"
        ),
        description=(
            "Change the given settings after a [y/N] confirmation; others stay "
            "unchanged, and rules are kept. Changing the protocol also moves "
            "the host, port, and credential variables that are still on the "
            "old protocol's defaults to the new protocol's defaults."
        ),
    )
    update_parser.add_argument(
        "profile_name",
        nargs="?",
        metavar="PROFILE",
        help="profile name; inferred from the current directory when omitted",
    )
    _add_profile_options(update_parser, creating=False)
    _add_yes_argument(update_parser)

    rule_change_help = {
        "exclude": "exclude paths from synchronization",
        "include": "include paths, overriding broader exclusions",
    }
    for command in ("exclude", "include"):
        rule_parser = subparsers.add_parser(
            command,
            help=rule_change_help[command],
            usage=(
                f"hlsync [PROFILE] {command} [--remote] "
                "[--anywhere | --shallow] [--ext EXT] [-m] PATH\n"
                f"       hlsync {command} -c [--remote] "
                "[--anywhere | --shallow] [--ext EXT] [-m] PATH"
            ),
            description=(
                f"Record {command} rules for the current profile, or for every "
                "profile with -c. List or remove rules with 'hlsync rules'."
            ),
        )
        add_pattern_operands(
            rule_parser,
            required=False,
            metavar="PATH",
            help_text=(
                "a path, a quoted wildcard, or comma-separated paths; "
                "wildcards also match in subfolders"
            ),
        )
        rule_parser.add_argument(
            "--remote",
            action="store_true",
            help="apply to protected remote paths",
        )
        rule_matching = rule_parser.add_mutually_exclusive_group()
        rule_matching.add_argument(
            "-s",
            "--shallow",
            action="store_true",
            help="match wildcards in the named folder only, not its subfolders",
        )
        rule_matching.add_argument(
            "--anywhere",
            action="store_true",
            help=(
                "match names at any depth below the current directory; "
                "-c: every profile"
            ),
        )
        rule_parser.add_argument(
            "-c",
            "--common",
            dest="common_rules",
            action="store_true",
            help="record a rule shared by every profile",
        )
        rule_parser.add_argument(
            "--ext",
            metavar="EXT",
            help="match these comma-separated file extensions inside PATH",
        )
        rule_parser.add_argument(
            "-m",
            "--multiple",
            action="store_true",
            help="accept several space-separated paths",
        )
        _add_yes_argument(rule_parser)

    rules_parser = subparsers.add_parser(
        "rules",
        help="list or remove synchronization rules",
        usage=(
            "hlsync [PROFILE] rules [-c]\n"
            "       hlsync [PROFILE] rules -d RULE_ID ..."
        ),
        description=(
            "List the .gitignore patterns HLSync applies, then common and "
            "profile rules, from lowest to highest precedence. Use -c for "
            "common rules only. Remove rules by their IDs with -d. Add rules "
            "with 'hlsync exclude' and 'hlsync include'."
        ),
    )
    rules_parser.add_argument("rule_ids", nargs="*", metavar="RULE_ID")
    rules_parser.add_argument(
        "-d",
        "--drop",
        action="store_true",
        help="remove the rules with these IDs (c-prefixed IDs are common rules)",
    )
    rules_parser.add_argument(
        "-c",
        "--common",
        dest="common_rules",
        action="store_true",
        help="list only the rules shared by every profile",
    )
    remove_parser = subparsers.add_parser(
        "remove",
        help="remove a profile",
        usage="hlsync remove [PROFILE]\n       hlsync PROFILE remove",
        description=(
            "Remove local profile configuration only; remote files stay "
            "unchanged. Infer the profile when omitted."
        ),
    )
    remove_parser.add_argument(
        "profile_name",
        nargs="?",
        metavar="PROFILE",
        help="profile name; inferred from the current directory when omitted",
    )

    root_parser = subparsers.add_parser(
        "root",
        help="print a profile's mapped local root",
        usage="hlsync root [PROFILE]\n       hlsync PROFILE root",
        description=(
            "Print only the canonical local root, suitable for "
            "cd \"$(hlsync root PROFILE)\"."
        ),
    )
    root_parser.add_argument(
        "profile_name",
        nargs="?",
        metavar="PROFILE",
        help="profile name; inferred from the current directory when omitted",
    )

    cd_parser = subparsers.add_parser(
        "cd",
        help="change to a profile's local root (needs 'hlsync setup')",
        usage="hlsync cd [PROFILE]",
        description=(
            "Change the shell's directory to a profile's local root. A program "
            "cannot change its shell's directory, so this works through the "
            "shell function that 'hlsync setup' installs."
        ),
    )
    cd_parser.add_argument(
        "profile_name",
        nargs="?",
        metavar="PROFILE",
        help="profile name; inferred from the current directory when omitted",
    )

    profile_parser = subparsers.add_parser(
        "profile",
        help="show the current profile or detailed profile information",
        usage=(
            "hlsync profile [PROFILE] [--details]\n"
            "       hlsync PROFILE profile [--details]"
        ),
        description=(
            "Print the inferred or named profile. --details adds its "
            "connection, mapping, credentials, and rules."
        ),
    )
    profile_parser.add_argument(
        "profile_name",
        nargs="?",
        metavar="PROFILE",
        help="profile name; inferred from the current directory when omitted",
    )
    profile_parser.add_argument(
        "--details",
        dest="profile_details",
        action="store_true",
        help="show endpoint, mapping, credentials, and rule count",
    )

    subparsers.add_parser(
        "profiles",
        help="list configured profiles",
        description="List profiles; * marks the one containing this directory.",
    )

    list_parser = subparsers.add_parser(
        "list",
        aliases=("lsr",),
        help="list the current local or remote directory",
        usage=(
            "hlsync [PROFILE] list [--remote] [-r] [-i] [PATH ...]\n"
            "       hlsync [PROFILE] lsr [-r] [-i] [PATH ...]"
        ),
        description=(
            "With no PATH, list the current directory one level. A directory "
            "PATH is also shallow unless -r. Use --remote/lsr for remote and "
            "-i to hide exclusions."
        ),
    )
    add_pattern_operands(
        list_parser,
        required=False,
        metavar="PATH",
        help_text=(
            "relative paths or wildcards; default: current directory"
        ),
    )
    list_parser.add_argument(
        "--remote",
        action="store_true",
        help="list the mapped remote directory",
    )
    list_parser.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="include descendants of the selected directories",
    )
    _add_included_only_argument(list_parser)
    _add_yes_argument(list_parser)

    diff_parser = subparsers.add_parser(
        "diff",
        help="preview file changes without modifying anything",
        usage=(
            "hlsync [PROFILE] diff [PATH ...]\n"
            "       [--pull | --prune] [-r | -s] [-a] [-x] [--paged]\n"
            "       [--resume DIRECTORY]"
        ),
        description=(
            "With no PATH, preview the current subtree recursively. Directory "
            "PATHs are also recursive; use -s for immediate contents only. "
            "Use --pull to reverse direction, "
            "-x to include locally excluded paths, and -a to show everything."
        ),
    )
    add_pattern_operands(
        diff_parser,
        required=False,
        metavar="PATH",
        help_text=(
            "relative paths or wildcards; default: current directory"
        ),
    )
    diff_direction = diff_parser.add_mutually_exclusive_group()
    diff_direction.add_argument(
        "--pull",
        action="store_true",
        help="show changes from the remote perspective without remote deletion",
    )
    _add_recursive_depth_arguments(diff_parser)
    _add_include_excluded_argument(diff_parser)
    diff_parser.add_argument(
        "-a",
        "--all",
        dest="show_all",
        action="store_true",
        help="show every compared path, including unchanged and kept ones",
    )
    diff_parser.add_argument(
        "--paged",
        action="store_true",
        help="show one directory, then exit with a resume command",
    )
    diff_parser.add_argument(
        "--resume",
        metavar="DIRECTORY",
        help="resume a paged diff at a profile-relative directory",
    )
    diff_direction.add_argument(
        "-p",
        "--prune",
        action="store_true",
        help="show remote-only paths as deleted, as push --prune would",
    )
    _add_yes_argument(diff_parser)
    transfer_help = {
        "push": "upload local changes to the remote profile",
        "pull": "replace changed local files from the remote profile",
    }
    transfer_description = {
        "push": (
            "Push local changes. With no PATH, push the current subtree "
            "recursively. Directory PATHs are also recursive; use -s for "
            "immediate contents only. Remote-only paths are kept unless "
            "-p is given, and a remote file is replaced only when the local "
            "copy is newer unless --force is given. Push previews the "
            "planned changes and asks for confirmation unless -y/--yes is "
            "given."
        ),
        "pull": (
            "Pull requires a PATH. A directory PATH is shallow unless -r; "
            "missing local paths stay missing. A local file is replaced only "
            "when the remote copy is newer unless --force is given."
        ),
    }
    for command in ("push", "pull"):
        transfer_parser = subparsers.add_parser(
            command,
            help=transfer_help[command],
            description=transfer_description[command],
            usage=(
                (
                    "hlsync [PROFILE] pull PATH [PATH ...] [-r] [-x] [--force]"
                    if command == "pull"
                    else "hlsync [PROFILE] push [PATH ...] [-r | -s] [-x]"
                )
                + (" [-p] [--force] [-j N] [-y]" if command == "push" else "")
            ),
        )
        _add_include_excluded_argument(transfer_parser)
        add_pattern_operands(
            transfer_parser,
            required=command == "pull",
            metavar="PATH",
            help_text=(
                "relative paths or wildcards; default: current subtree"
                if command == "push"
                else "relative paths or wildcards"
            ),
        )
        if command == "push":
            _add_recursive_depth_arguments(transfer_parser)
            transfer_parser.add_argument(
                "-p",
                "--prune",
                action="store_true",
                help="delete selected remote-only paths",
            )
            transfer_parser.add_argument(
                "-j",
                "--jobs",
                type=_upload_job_count,
                default=DEFAULT_UPLOAD_JOBS,
                metavar="N",
                help=(
                    "upload N files at once over separate connections "
                    f"(1-{MAX_UPLOAD_JOBS}, default {DEFAULT_UPLOAD_JOBS})"
                ),
            )
        else:
            transfer_parser.add_argument(
                "-r", "--recursive", action="store_true",
                help="recurse into selected directories",
            )
        transfer_parser.add_argument(
            "--force",
            action="store_true",
            help="overwrite destination files that are not older than the source",
        )
        _add_yes_argument(transfer_parser)

    subparsers.add_parser(
        "setup",
        help="enable 'hlsync cd' and tab completion in zsh or bash",
        description=(
            "Add the hlsync shell function and tab completion to ~/.zshrc or "
            "~/.bashrc, chosen from $SHELL, so 'hlsync cd PROFILE' changes "
            "directory and Tab completes commands, profiles, options, and "
            "paths. Running it again updates the block in place."
        ),
    )
    help_parser = subparsers.add_parser("help", help="show command help")
    help_parser.add_argument("topic", nargs="?")

    subparsers.add_parser("version", help="show the installed version")
    return parser


def _terminal_fd(stdin: TextIO) -> int | None:
    is_terminal = getattr(stdin, "isatty", None)
    if not callable(is_terminal) or not is_terminal():
        return None
    fileno = getattr(stdin, "fileno", None)
    if not callable(fileno):
        return None
    try:
        return fileno()
    except (OSError, ValueError):
        return None


def _confirm_single_key(
    prompt: str,
    stdin: TextIO,
    stdout: TextIO,
    *,
    default: bool,
    eof_message: str,
) -> bool | None:
    """Read a single y/n/Enter keypress on an interactive terminal.

    Returns None when stdin is not a controllable terminal so the caller can
    fall back to line-based input.
    """
    if sys.platform == "win32":
        if stdin is not sys.stdin or _terminal_fd(stdin) is None:
            return None
        try:
            import msvcrt
        except ImportError:
            return None
        print(prompt, end="", file=stdout, flush=True)
        while True:
            key = msvcrt.getwch()
            if key in {"\x00", "\xe0"}:
                msvcrt.getwch()
                continue
            if key == "\x03":
                print(file=stdout, flush=True)
                raise KeyboardInterrupt
            if key in {"\x04", "\x1a"}:
                print(file=stdout, flush=True)
                raise ConfigurationError(eof_message)
            lowered = key.lower()
            if lowered == "y":
                print("y", file=stdout, flush=True)
                return True
            if lowered == "n":
                print("n", file=stdout, flush=True)
                return False
            if key in {"\r", "\n"}:
                print(file=stdout, flush=True)
                return default

    fd = _terminal_fd(stdin)
    if fd is None:
        return None
    try:
        import termios
        import tty
    except ImportError:
        return None
    try:
        previous = termios.tcgetattr(fd)
    except (OSError, termios.error):
        return None

    try:
        tty.setcbreak(fd)
        print(prompt, end="", file=stdout, flush=True)
        while True:
            chunk = os.read(fd, 1)
            if chunk in {b"", b"\x04"}:
                print(file=stdout, flush=True)
                raise ConfigurationError(eof_message)
            if chunk == b"\x1b":
                # Consume an ANSI CSI/SS3/Alt escape sequence without eating
                # a subsequent keypress.
                if select.select([fd], [], [], 0.02)[0]:
                    second = os.read(fd, 1)
                    if second == b"[":
                        while select.select([fd], [], [], 0.02)[0]:
                            byte = os.read(fd, 1)
                            if not byte or 0x40 <= byte[0] <= 0x7E:
                                break
                    elif second == b"O" and select.select([fd], [], [], 0.02)[0]:
                        os.read(fd, 1)
                continue
            if chunk in {b"y", b"Y"}:
                print("y", file=stdout, flush=True)
                return True
            if chunk in {b"n", b"N"}:
                print("n", file=stdout, flush=True)
                return False
            if chunk in {b"\r", b"\n"}:
                print(file=stdout, flush=True)
                return default
    except KeyboardInterrupt:
        print(file=stdout, flush=True)
        raise
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, previous)


def _style_line(text: str, style: str, output: TextIO | None) -> str:
    """Apply an ANSI style to text when color output is enabled."""
    if output is None or not _use_color(output):
        return text
    return f"{style}{text}{_RESET}"


def _style_first_line(text: str, style: str, output: TextIO) -> str:
    """Style only the first line of a multi-line outcome message."""
    if not _use_color(output):
        return text
    head, sep, tail = text.partition("\n")
    return f"{style}{head}{_RESET}{sep}{tail}"


def _style_prompt(prompt: str, output: TextIO) -> str:
    """Highlight the question line of an interactive prompt when color is enabled."""
    if not _use_color(output):
        return prompt
    head, sep, tail = prompt.rpartition("\n")
    return f"{head}{sep}{_PROMPT_COLOR}{tail}{_RESET}"


def _confirm(
    prompt: str,
    stdin: TextIO,
    stdout: TextIO,
    *,
    default: bool,
    eof_message: str = "confirmation requires yes or no",
    single_key: bool = False,
) -> bool:
    rendered = _style_prompt(prompt, stdout)
    if single_key:
        decision = _confirm_single_key(
            rendered, stdin, stdout, default=default, eof_message=eof_message
        )
        if decision is not None:
            return decision
    while True:
        print(rendered, end="", file=stdout, flush=True)
        answer = stdin.readline()
        if answer == "":
            raise ConfigurationError(eof_message)
        normalized = answer.strip().lower()
        if normalized in {"y", "yes"}:
            return True
        if normalized in {"n", "no"}:
            return False
        if normalized == "":
            return default
        print("Please answer yes or no.", file=stdout)


def _create_profile(
    arguments: argparse.Namespace,
    store: ConfigurationStore,
    stdin: TextIO,
    stdout: TextIO,
) -> str:
    name = validate_profile_name(arguments.profile_name)
    configuration = store.load()
    if name in configuration.profiles:
        raise ConfigurationError(f"profile '{name}' already exists")
    host_env = PROTOCOLS[arguments.protocol].host_env
    host = arguments.host or os.environ.get(host_env, "").strip()
    if not host:
        raise ConfigurationError(f"create requires --host or {host_env}")
    profile = ProfileConfiguration(
        type=arguments.protocol,
        host=host,
        remote_root=arguments.remote_root or name,
        port=arguments.port,
        username_env=arguments.username_env,
        password_env=arguments.password_env,
    )
    if arguments.local_root is not None:
        local_root = canonical_local_root(arguments.local_root)
    else:
        current_root = canonical_local_root(
            _require_current_directory(
                "Pass --local-root PATH or change to an existing directory."
            )
        )
        prompt = (
            f"Map current directory '{current_root}' to folder "
            f"'{profile.remote_root}' on {profile.host}? [Y/n] "
        )
        if arguments.yes or _confirm(prompt, stdin, stdout, default=True):
            local_root = current_root
        else:
            print(
                _style_prompt(
                    "What local folder should be mapped instead? ", stdout
                ),
                end="",
                file=stdout,
                flush=True,
            )
            supplied_root = stdin.readline()
            if supplied_root == "" or not supplied_root.strip():
                raise ConfigurationError("a local folder is required")
            local_root = canonical_local_root(supplied_root.strip())
    configuration.set_profile(name, replace(profile, local_root=local_root))
    source = "" if arguments.host else f" on {host} (from {host_env})"
    message = (
        f"Created {profile.type.upper()} profile '{name}'{source}.\n"
        f"Mapped '{local_root}' to folder '{profile.remote_root}' on "
        f"{profile.host}."
    )
    _common_rule_store(store).load()
    store.save(configuration)
    return message


def _common_rule_store(store: ConfigurationStore) -> CommonRuleStore:
    return CommonRuleStore(store.path.with_name("rules.json"))


def _effective_rules(
    store: ConfigurationStore,
    profile: ProfileConfiguration,
) -> RuleSet:
    common_rules = _common_rule_store(store).load().rules
    return RuleSet.layered(
        common_rules,
        profile.rules,
        gitignores=GitIgnores(Path(profile.local_root)) if profile.local_root else None,
    )


def _command_rules(
    arguments: argparse.Namespace,
    store: ConfigurationStore,
    profile: ProfileConfiguration,
) -> RuleSet:
    rules = _effective_rules(store, profile)
    if not arguments.include_excluded:
        return rules
    return replace(
        rules,
        rules=tuple(rule for rule in rules.rules if rule.target == "remote"),
        gitignores=None,
    )


def _current_directory() -> Path | None:
    try:
        return Path.cwd().resolve(strict=True)
    except OSError:
        return None


def _require_current_directory(guidance: str | None = None) -> Path:
    try:
        return Path.cwd().resolve(strict=True)
    except OSError as error:
        reason = (
            "current directory no longer exists"
            if isinstance(error, FileNotFoundError)
            else f"current directory is not accessible: {error}"
        )
        if guidance is not None:
            raise ConfigurationError(f"{reason}\n  {guidance}") from error
        raise ConfigurationError(reason) from error


def _active_profile(
    configuration: ApplicationConfiguration,
) -> tuple[str, ProfileConfiguration] | None:
    current = _current_directory()
    return configuration.profile_for_path(current) if current is not None else None


def _resolve_profile(
    arguments: argparse.Namespace, store: ConfigurationStore
) -> tuple[ApplicationConfiguration, str, ProfileConfiguration]:
    configuration = store.load()
    prefix_name = getattr(arguments, "profile_prefix", None)
    positional_name = getattr(arguments, "profile_name", None)
    if prefix_name is not None and positional_name is not None:
        raise ConfigurationError(
            "profile was specified both before the command and as an argument"
        )
    supplied_name = prefix_name or positional_name
    if supplied_name is None:
        current = _require_current_directory(
            "Change to an existing directory or prefix the command with a "
            "profile (hlsync PROFILE COMMAND)."
        )
        active = configuration.profile_for_path(current)
        if active is None:
            raise ConfigurationError(
                "current directory is not inside a mapped profile\n"
                "  Prefix the command with a profile: hlsync PROFILE COMMAND"
            )
        name, profile = active
        return configuration, name, profile
    name = validate_profile_name(supplied_name)
    if name not in configuration.profiles:
        raise ConfigurationError(f"profile '{name}' does not exist")
    return configuration, name, configuration.profiles[name]


def _effective_current_directory(
    arguments: argparse.Namespace,
    profile_root: Path,
) -> Path:
    if getattr(arguments, "profile_prefix", None) is not None:
        try:
            resolved = profile_root.resolve(strict=True)
        except OSError as error:
            raise ConfigurationError(
                f"local root is not an accessible directory: {profile_root}"
            ) from error
        if not resolved.is_dir():
            raise ConfigurationError(
                f"local root is not an accessible directory: {profile_root}"
            )
        return resolved
    return _require_current_directory()


def _connect(arguments: argparse.Namespace, store: ConfigurationStore) -> str:
    _, name, profile = _resolve_profile(arguments, store)
    with _open_transport(profile) as transport:
        notes = _connection_notes(transport, profile)
    return "\n".join(
        (f"Verified secure connectivity to profile '{name}'.", *notes)
    )


def _connection_notes(
    transport: RemoteTransport, profile: ProfileConfiguration
) -> tuple[str, ...]:
    notes = []
    if transport.missing_remote_root:
        notes.append(
            f"Remote root {transport.remote_root} does not exist yet; "
            "push will create it."
        )
    slow = _slow_listing_note(transport)
    if slow is not None:
        notes.append(slow)
    return tuple(notes)


def _slow_listing_note(transport: RemoteTransport) -> str | None:
    if not transport.reads_file_metadata_separately:
        return None
    if transport.server_software is not None:
        return (
            f"Your FTP server ({transport.server_software}) lists large folders "
            "slowly because it has no MLSD.\n"
            "  Consider a host running ProFTPD or Pure-FTPd, which list "
            "whole folders at once."
        )
    return (
        "Your FTP server lists large folders slowly because it has no MLSD.\n"
        "  Ask your host to enable MLSD, which lists whole folders at once."
    )


def _report_connection(
    transport: RemoteTransport,
    profile: ProfileConfiguration,
    progress: TextIO,
) -> None:
    for note in _connection_notes(transport, profile):
        print(note, file=progress, flush=True)


_UPDATE_OPTIONS = (
    "protocol",
    "host",
    "port",
    "username_env",
    "password_env",
    "remote_root",
    "local_root",
)


def _update_profile(
    arguments: argparse.Namespace,
    store: ConfigurationStore,
    stdin: TextIO,
    stdout: TextIO,
) -> str:
    configuration, name, profile = _resolve_profile(arguments, store)
    if all(getattr(arguments, option) is None for option in _UPDATE_OPTIONS):
        raise ConfigurationError(
            "update needs a setting to change "
            "(such as --protocol sftp or --local-root .)\n"
            "  See 'hlsync help update'."
        )
    old = PROTOCOLS[profile.type]
    new = PROTOCOLS[arguments.protocol or profile.type]

    def carried(field: str, given: object) -> object:
        """A given value wins; an old-protocol default moves to the new default."""
        if given is not None:
            return given
        current = getattr(profile, field)
        return getattr(new, field) if current == getattr(old, field) else current

    host, host_source = arguments.host, ""
    if host is None:
        old_host = os.environ.get(old.host_env, "").strip()
        new_host = os.environ.get(new.host_env, "").strip()
        host = profile.host
        if new is not old and new_host and profile.host == old_host:
            host, host_source = new_host, f" (from {new.host_env})"
    candidate = replace(
        profile,
        type=arguments.protocol or profile.type,
        host=host,
        port=carried("port", arguments.port),
        username_env=carried("username_env", arguments.username_env),
        password_env=carried("password_env", arguments.password_env),
        remote_root=(
            profile.remote_root
            if arguments.remote_root is None
            else arguments.remote_root
        ),
        local_root=(
            profile.local_root
            if arguments.local_root is None
            else canonical_local_root(arguments.local_root)
        ),
    )
    labels = (
        ("Protocol", lambda p: p.type.upper(), ""),
        ("Host", lambda p: p.host, host_source),
        ("Port", lambda p: p.port, ""),
        ("Username variable", lambda p: p.username_env, ""),
        ("Password variable", lambda p: p.password_env, ""),
        ("Remote root", lambda p: p.remote_root, ""),
        ("Local root", lambda p: p.local_root or "not mapped", ""),
    )
    changes = [
        f"  {label}: {value(profile)} → {value(candidate)}{source}"
        for label, value, source in labels
        if value(profile) != value(candidate)
    ]
    if not changes:
        return f"Profile '{name}' is unchanged."

    configuration.set_profile(name, candidate)
    prompt = "\n".join((f"Update profile '{name}'?", *changes, "Continue? [y/N] "))
    if not arguments.yes and not _confirm(prompt, stdin, stdout, default=False):
        return f"Kept profile '{name}' unchanged."
    store.save(configuration)
    return "\n".join((f"Updated profile '{name}':", *changes))


def _format_rules(
    name: str,
    rules: tuple[SyncRule, ...],
    *,
    heading: str,
    common_scope: bool = False,
) -> str:
    scope_heading = (
        f"Common {heading.lower()}"
        if common_scope
        else f"{heading} for profile '{name}'"
    )
    if not rules:
        return f"No {scope_heading.lower()}."
    identifiers = {
        rule.id: _format_rule_id(rule, common_scope=common_scope) for rule in rules
    }
    width = max(len(identifier) for identifier in identifiers.values())
    return "\n".join(
        (
            f"{scope_heading}:",
            *(
                f"  {identifiers[rule.id]:>{width}}  {rule.action:<7} "
                f"{_format_rule_expression(rule)}"
                for rule in rules
            ),
        )
    )


COMMON_RULES_HEADING = "Common rules (all profiles):"


def _format_rule_sections(
    sections: tuple[tuple[str, tuple[SyncRule, ...], bool], ...],
) -> str:
    width = max(
        (
            len(_format_rule_id(rule, common_scope=common_scope))
            for _, rules, common_scope in sections
            for rule in rules
        ),
        default=0,
    )
    return "\n\n".join(
        _format_rule_section(heading, rules, common_scope=common_scope, width=width)
        for heading, rules, common_scope in sections
    )


def _format_rule_section(
    heading: str,
    rules: tuple[SyncRule, ...],
    *,
    common_scope: bool,
    width: int,
) -> str:
    if not rules:
        return f"{heading}\n  (none)"
    populated_targets = tuple(
        (label, tuple(rule for rule in rules if rule.target == target))
        for label, target in (("Local paths", "local"), ("Remote paths", "remote"))
        if any(rule.target == target for rule in rules)
    )
    show_target_headings = len(populated_targets) > 1 or (
        populated_targets[0][0] == "Remote paths"
    )
    lines = [heading]
    for target_heading, target_rules in populated_targets:
        group_indent = "  "
        if show_target_headings:
            lines.append(f"  {target_heading}:")
            group_indent = "    "
        groups: dict[str, list[tuple[SyncRule, str]]] = {}
        for rule in target_rules:
            group, expression = _rule_display_location(rule)
            groups.setdefault(group, []).append((rule, expression))
        for group in sorted(groups, key=_rule_group_key):
            lines.append(f"{group_indent}{group}")
            for rule, expression in sorted(
                groups[group],
                key=lambda item: (item[1].casefold(), item[1], item[0].id),
            ):
                identifier = _format_rule_id(rule, common_scope=common_scope)
                lines.append(
                    f"{group_indent}  {identifier:>{width}}  "
                    f"{rule.action:<7} {expression}"
                )
    return "\n".join(lines)


def _rule_display_location(rule: SyncRule) -> tuple[str, str]:
    parts = PurePosixPath(rule.pattern).parts
    wildcard_index = next(
        (index for index, part in enumerate(parts) if "*" in part),
        None,
    )
    if wildcard_index is None:
        return _rule_group_label(parts[:-1]), parts[-1]
    if parts[0] == "**":
        return "Everywhere", _describe_wildcards(parts, everywhere=True)
    return _rule_group_label(parts[:wildcard_index]), _describe_wildcards(
        parts[wildcard_index:], everywhere=False
    )


def _describe_wildcards(parts: tuple[str, ...], *, everywhere: bool) -> str:
    if parts == ("**",):
        return "all contents"
    deep = parts[0] == "**"
    body = parts[1:] if deep else parts
    tree = len(body) > 1 and body[-1] == "**"
    if tree:
        body = body[:-1]
    text = "/".join(body) + ("/" if tree else "")
    if everywhere or "**" in body:
        return text
    return f"{text} (all subfolders)" if deep else f"{text} (this folder only)"


def _rule_group_label(parts: tuple[str, ...]) -> str:
    return "./" if not parts else f"{PurePosixPath(*parts).as_posix()}/"


def _rule_group_key(group: str) -> tuple[int, str, str]:
    if group == "./":
        return (0, "", "")
    if group == "Everywhere":
        return (2, "", "")
    return (1, group.casefold(), group)


def _rules_need_precedence_note(rules: tuple[SyncRule, ...]) -> bool:
    return any(
        len({rule.action for rule in rules if rule.target == target}) > 1
        for target in ("local", "remote")
    )


def _format_rule_expression(rule: SyncRule) -> str:
    if "*" not in rule.pattern:
        return f"./{rule.pattern}"
    group, expression = _rule_display_location(rule)
    if group == "Everywhere":
        return f"{expression} (everywhere)"
    if expression == "all contents":
        return f"{group} (all contents)"
    return f"{group}{expression}"


def _format_rule_id(rule: SyncRule, *, common_scope: bool) -> str:
    return f"c{rule.id}" if common_scope else str(rule.id)


def _parse_rule_id(value: str, *, common_scope: bool) -> int:
    identifier = value[1:] if common_scope and value.startswith("c") else value
    valid_prefix = not common_scope or value.startswith("c")
    if not valid_prefix or not identifier.isdigit() or int(identifier) < 1:
        expected = "c-prefixed (for example c3)" if common_scope else "numeric"
        raise ConfigurationError(f"rule id must be {expected} in this scope")
    return int(identifier)


def _change_rules(
    arguments: argparse.Namespace,
    store: ConfigurationStore,
    *,
    include: bool,
) -> str:
    if len(arguments.pattern_operands) > 1 and not arguments.multiple:
        raise ConfigurationError("got multiple paths; quote wildcards or add -m")
    patterns = normalize_pattern_operands(arguments)
    if arguments.ext is not None:
        patterns = _extension_patterns(patterns or (".",), arguments.ext)
    target = "remote" if arguments.remote else "local"
    if not patterns:
        raise ConfigurationError(f"{arguments.command} requires at least one path")
    if not arguments.anywhere and not arguments.shallow:
        patterns = tuple(_reach_subfolders(pattern) for pattern in patterns)
    if arguments.anywhere:
        for pattern in patterns:
            path = PurePosixPath(pattern)
            if path.is_absolute() or ".." in path.parts or not path.parts:
                raise ConfigurationError(
                    "--anywhere requires relative names or patterns"
                )
        patterns = tuple(f"**/{pattern}" for pattern in patterns)
    if arguments.common_rules:
        common_store = _common_rule_store(store)
        configuration = common_store.load()
        normalized = patterns_from_common_operands(
            patterns,
            trailing_slash_tree=not arguments.remote,
        )
        configuration, update = configuration.with_appended_rules(
            "include" if include else "exclude",
            normalized,
            target=target,
        )
        common_store.save(configuration)
        return _format_rule_update(
            "",
            update,
            include=include,
            common_scope=True,
            target=target,
        )
    configuration, name, profile = _resolve_profile(arguments, store)
    root = _require_local_root(name, profile)
    current_directory = _effective_current_directory(arguments, root)
    normalizer = (
        patterns_from_remote_operands
        if arguments.remote
        else patterns_from_operands
    )
    normalized = normalizer(
        patterns, profile_root=root, current_directory=current_directory
    )
    update = configuration.append_rules(
        name,
        "include" if include else "exclude",
        normalized,
        target=target,
        base_rules=_common_rule_store(store).load().rules,
    )
    store.save(configuration)
    return _format_rule_update(name, update, include=include, target=target)


def _extension_patterns(
    folders: tuple[str, ...], extensions: str
) -> tuple[str, ...]:
    names = tuple(extension.strip().lstrip(".") for extension in extensions.split(","))
    if any(not name or "/" in name or "*" in name for name in names):
        raise ConfigurationError("--ext takes extensions such as jpg,png,webp")
    if any("*" in folder for folder in folders):
        raise ConfigurationError("--ext takes a folder, not a wildcard")
    return tuple(
        f"{folder.rstrip('/') or '.'}/*.{name}" for folder in folders for name in names
    )


def _reach_subfolders(pattern: str) -> str:
    path = PurePosixPath(pattern)
    if "*" not in pattern or "**" in path.parts or not path.parts:
        return pattern
    tree = "/" if pattern.endswith("/") else ""
    return PurePosixPath(*path.parts[:-1], "**", path.parts[-1]).as_posix() + tree


def _format_rule_update(
    name: str,
    update: RuleUpdate,
    *,
    include: bool,
    common_scope: bool = False,
    target: str = "local",
) -> str:
    scope = "common synchronization policy" if common_scope else f"profile '{name}'"
    if update.added and update.removed:
        lines = [f"Updated synchronization rules for {scope}:"]
        lines.extend(
            f"  added    {_format_rule_id(rule, common_scope=common_scope)}  "
            f"{rule.action:<7} {_format_rule_expression(rule)}"
            for rule in update.added
        )
        lines.extend(
            f"  removed  {_format_rule_id(rule, common_scope=common_scope)}  "
            f"{rule.action:<7} {_format_rule_expression(rule)}"
            for rule in update.removed
        )
        return "\n".join(lines)
    if update.added:
        action = "Inclusion" if include else "Exclusion"
        if target == "remote":
            action = f"Remote {action.lower()}"
        if common_scope:
            identifiers = tuple(
                _format_rule_id(rule, common_scope=True) for rule in update.added
            )
            width = max(len(identifier) for identifier in identifiers)
            return "\n".join(
                (
                    f"Recorded common {action.lower()} rules:",
                    *(
                        f"  {identifier:>{width}}  {rule.action:<7} "
                        f"{_format_rule_expression(rule)}"
                        for rule, identifier in zip(
                            update.added, identifiers, strict=True
                        )
                    ),
                )
            )
        return _format_rules(
            name,
            update.added,
            heading=f"Recorded {action.lower()} rules",
        )
    if update.removed:
        result = "included" if include else "excluded"
        if target == "remote":
            result = f"remotely {result}"
        remaining_scope = (
            "common synchronization policy"
            if common_scope
            else f"policy for profile '{name}'"
        )
        lines = [
            f"Paths are {result} by the remaining {remaining_scope};",
            "removed the unnecessary rules:",
        ]
        identifiers = tuple(
            _format_rule_id(rule, common_scope=common_scope)
            for rule in update.removed
        )
        width = max(len(identifier) for identifier in identifiers)
        lines.extend(
            f"  {identifier:>{width}}  {rule.action:<7} "
            f"{_format_rule_expression(rule)}"
            for rule, identifier in zip(update.removed, identifiers, strict=True)
        )
        return "\n".join(lines)
    return f"Synchronization rules for {scope} are unchanged."


def _drop_rules(arguments: argparse.Namespace, store: ConfigurationStore) -> str:
    identifiers = tuple(
        dict.fromkeys(
            value.strip()
            for operand in arguments.rule_ids
            for value in operand.split(",")
        )
    )
    if not identifiers:
        raise ConfigurationError("--drop requires a RULE_ID")
    if "" in identifiers:
        raise ConfigurationError("rule ids cannot be empty")
    common_ids = tuple(
        _parse_rule_id(value, common_scope=True)
        for value in identifiers
        if arguments.common_rules or value.startswith("c")
    )
    profile_ids = tuple(
        _parse_rule_id(value, common_scope=False)
        for value in identifiers
        if not (arguments.common_rules or value.startswith("c"))
    )
    common_store = _common_rule_store(store)
    common_configuration = common_store.load()
    profile_target = _resolve_profile(arguments, store) if profile_ids else None
    reports = []
    if common_ids:
        common_configuration, removed = common_configuration.without_rules(common_ids)
        reports.append(
            _format_rules("", removed, heading="Rules removed", common_scope=True)
        )
    if profile_target is not None:
        configuration, name, _ = profile_target
        removed = configuration.remove_rules(name, profile_ids)
        reports.append(_format_rules(name, removed, heading="Rules removed"))
        store.save(configuration)
    if common_ids:
        common_store.save(common_configuration)
    return "\n".join(reports)


def _list_rules(arguments: argparse.Namespace, store: ConfigurationStore) -> str:
    if arguments.rule_ids:
        raise ConfigurationError("rule IDs need -d, as in 'hlsync rules -d 3'")
    common_rules = _common_rule_store(store).load().rules
    if arguments.common_rules:
        formatted = _format_rule_sections(((COMMON_RULES_HEADING, common_rules, True),))
        if _rules_need_precedence_note(common_rules):
            return f"{formatted}\nLater rules win."
        return formatted
    _, name, profile = _resolve_profile(arguments, store)
    overview = _format_rule_sections(
        (
            (COMMON_RULES_HEADING, common_rules, True),
            (f"Profile rules ('{name}' only):", profile.rules, False),
        )
    )
    return (
        f"{_format_gitignore_section(store, profile)}\n\n{overview}\n\n"
        "Rules override .gitignore; profile rules override common rules; "
        "later matching rules win."
    )


def _format_gitignore_section(
    store: ConfigurationStore, profile: ProfileConfiguration
) -> str:
    heading = ".gitignore patterns (lowest precedence):"
    rules = _effective_rules(store, profile)
    if rules.gitignores is None:
        return f"{heading}\n  (no local root)"
    # The walk enters every folder whose .gitignore can still decide a path.
    local = snapshot_local(Path(profile.local_root), rules)
    nested = tuple(
        PurePosixPath(entry.path).parent.as_posix()
        for entry in local.entries
        if entry.kind == "file" and entry.path.endswith("/.gitignore")
    )
    sources = rules.gitignores.sources(("", *nested))
    if not sources:
        return f"{heading}\n  (none)"
    lines = [heading]
    for source, patterns in sources:
        lines.append(f"  {source}")
        lines.extend(f"    {pattern}" for pattern in patterns)
    return "\n".join(lines)


def _remove(arguments: argparse.Namespace, store: ConfigurationStore) -> str:
    configuration, name, _ = _resolve_profile(arguments, store)
    del configuration.profiles[name]
    store.save(configuration)
    return f"Removed profile '{name}'."


def _list_profiles(store: ConfigurationStore) -> str:
    configuration = store.load()
    if not configuration.profiles:
        return "No profiles configured."

    active = _active_profile(configuration)
    active_name = active[0] if active is not None else None
    return "\n".join(
        f"{'*' if name == active_name else ' '} {name}"
        for name in sorted(configuration.profiles)
    )


def _show_profile(
    arguments: argparse.Namespace,
    store: ConfigurationStore,
) -> str:
    implicit = (
        getattr(arguments, "profile_prefix", None) is None
        and arguments.profile_name is None
    )
    if implicit:
        configuration = store.load()
        active = _active_profile(configuration)
        if active is None:
            return "No active profile. Use hlsync PROFILE COMMAND."
        name, profile = active
    else:
        _, name, profile = _resolve_profile(arguments, store)
    if not arguments.profile_details:
        return name
    return "\n".join(
        (
            f"Profile '{name}':",
            f"  Protocol: {profile.type.upper()}",
            f"  Host: {profile.host}:{profile.port}",
            f"  Remote root: {profile.remote_root}",
            f"  Local root: {profile.local_root or 'not mapped'}",
            f"  Username env: {profile.username_env}",
            f"  Password env: {profile.password_env}",
            f"  Rules: {len(profile.rules)}",
        )
    )


def _setup_shell() -> str:
    try:
        shell = login_shell()
        path = startup_file()
        replaced = install_shell_function(path, shell)
    except ShellSetupError as error:
        raise ConfigurationError(str(error)) from error
    except OSError as error:
        raise ConfigurationError(f"could not update {path}: {error}") from error
    shown = display_path(path)
    action = "Updated" if replaced else "Added"
    return (
        f"{action} the hlsync shell setup in {shown}.\n"
        f"Open a new terminal, or run: source {shown}\n"
        "Then 'hlsync cd PROFILE' changes to that profile's local root, "
        "and Tab completes commands, profiles, options, and paths."
    )


def _show_root(
    arguments: argparse.Namespace,
    store: ConfigurationStore,
) -> str:
    _, name, profile = _resolve_profile(arguments, store)
    return os.fspath(_require_local_root(name, profile))


def _require_local_root(name: str, profile: ProfileConfiguration) -> Path:
    if profile.local_root is None:
        raise ConfigurationError(f"profile '{name}' has not been mapped")
    return Path(profile.local_root)


def _format_tree_listing(
    arguments: argparse.Namespace,
    snapshot: TreeSnapshot,
    *,
    heading: str,
    empty_message: str,
    display_base: PurePosixPath,
    output: TextIO,
    status_for: Callable[
        [TreeEntry], tuple[str, str | None, bool, str | None]
    ],
) -> str:
    if not snapshot.entries:
        return empty_message
    lines = [heading]
    options = _active_options(arguments)
    if options is not None:
        lines.append(options)
    color = _use_color(output)
    emitted_directories: set[str] = set()
    for entry in _file_browser_order(
        snapshot.entries,
        path_of=lambda item: item.path,
        directory_of=lambda item: item.kind == "directory",
    ):
        profile_path = PurePosixPath(entry.path)
        try:
            relative = profile_path.relative_to(display_base)
        except ValueError as error:
            raise SelectionError(
                f"selected path '{entry.path}' is outside the display scope"
            ) from error
        for index, part in enumerate(relative.parts[:-1]):
            ancestor = display_base / PurePosixPath(*relative.parts[: index + 1])
            ancestor_path = ancestor.as_posix()
            if ancestor_path in emitted_directories:
                continue
            lines.append(
                _format_path_line(
                    " ",
                    directory=True,
                    path=part,
                    depth=index,
                    color=color,
                    marker_color=None,
                    excluded=False,
                )
            )
            emitted_directories.add(ancestor_path)
        marker, marker_color, excluded, path_color = status_for(entry)
        lines.append(
            _format_path_line(
                marker,
                directory=entry.kind == "directory",
                path=relative.name,
                depth=max(len(relative.parts) - 1, 0),
                color=color,
                marker_color=marker_color,
                excluded=excluded,
                path_color=path_color,
            )
        )
        if entry.kind == "directory":
            emitted_directories.add(entry.path)
    return "\n".join(lines)


def _strip_repeated_prefix(operand: str, cwd: Path) -> tuple[str, str] | None:
    """Return (stripped, repeated) if operand repeats trailing cwd folder(s)."""
    if not operand or operand == "." or operand.startswith("/"):
        return None
    parts = PurePosixPath(operand).parts
    if not parts or ".." in parts:
        return None
    wildcard_index = next(
        (index for index, part in enumerate(parts) if "*" in part),
        len(parts),
    )
    fixed_parts = parts[:wildcard_index]
    if not fixed_parts:
        return None
    has_wildcard = wildcard_index < len(parts)
    if has_wildcard:
        if cwd.joinpath(*fixed_parts).is_dir():
            return None
    elif cwd.joinpath(*fixed_parts).exists():
        return None
    cwd_parts = tuple(part for part in cwd.parts if part not in {"/", "\\"})
    max_overlap = min(len(fixed_parts), len(cwd_parts))
    for overlap in range(max_overlap, 0, -1):
        if fixed_parts[:overlap] != cwd_parts[-overlap:]:
            continue
        remainder_fixed = fixed_parts[overlap:]
        candidate_path = cwd.joinpath(*remainder_fixed) if remainder_fixed else cwd
        exists = candidate_path.is_dir() if has_wildcard else candidate_path.exists()
        if exists:
            remainder = parts[overlap:]
            suggestion = PurePosixPath(*remainder).as_posix() if remainder else "."
            repeated = PurePosixPath(*fixed_parts[:overlap]).as_posix()
            return suggestion, repeated
    return None


def _confirm_stripped_operands(
    arguments: argparse.Namespace,
    store: ConfigurationStore,
    stdin: TextIO,
    progress: TextIO,
) -> bool:
    """Prompt on a TTY to strip a repeated cwd prefix before running the command.

    Returns False when the user declines (cancelling the command). Non-TTY
    callers skip prompting and receive the existing error hint if nothing matches.
    """
    raw_operands = getattr(arguments, "pattern_operands", None)
    if not raw_operands:
        return True
    if (
        getattr(arguments, "common_rules", False)
        or getattr(arguments, "anywhere", False)
        or (
            arguments.command in {"exclude", "include"}
            and getattr(arguments, "remote", False)
        )
    ):
        return True
    yes = getattr(arguments, "yes", False)
    is_terminal = getattr(stdin, "isatty", None)
    if not yes and (not callable(is_terminal) or not is_terminal()):
        return True

    _, name, profile = _resolve_profile(arguments, store)
    root = _require_local_root(name, profile)
    cwd = _effective_current_directory(arguments, root)

    rewritten_tokens: list[str] = []
    rewrites: list[tuple[str, str]] = []
    seen: set[str] = set()
    for token in raw_operands:
        parts_out: list[str] = []
        for item in token.split(","):
            normalized = item.strip()
            match = _strip_repeated_prefix(normalized, cwd)
            if match is None:
                parts_out.append(item)
                continue
            suggestion, repeated = match
            parts_out.append(suggestion)
            if suggestion not in seen:
                seen.add(suggestion)
                rewrites.append((suggestion, repeated))
        rewritten_tokens.append(",".join(parts_out))

    if not rewrites:
        return True

    repeated_prefixes = {repeated for _, repeated in rewrites}
    if yes:
        if len(rewrites) == 1:
            suggestion, repeated = rewrites[0]
            print(
                f"Already inside '{repeated}'; using '{suggestion}'.",
                file=progress,
                flush=True,
            )
        else:
            joined = ", ".join(f"'{suggestion}'" for suggestion, _ in rewrites)
            print(f"Using stripped paths: {joined}.", file=progress, flush=True)
        arguments.pattern_operands = rewritten_tokens
        return True

    lines: list[str] = []
    if len(repeated_prefixes) == 1:
        repeated = next(iter(repeated_prefixes))
        lines.append(f"Already inside '{repeated}'.")
    lines.append("Did you mean:")
    lines.extend(f"  {suggestion}" for suggestion, _ in rewrites)
    noun = "this path" if len(rewrites) == 1 else "these paths"
    lines.append(f"Use {noun} instead? [y/N] ")
    if not _confirm(
        "\n".join(lines),
        stdin,
        progress,
        default=False,
        single_key=True,
    ):
        return False
    arguments.pattern_operands = rewritten_tokens
    return True


def _no_matches_error(
    arguments: argparse.Namespace,
    root: Path,
    selector: FileSelection,
) -> SelectionError:
    operands = (
        normalize_pattern_operands(arguments)
        if getattr(arguments, "pattern_operands", None)
        else ()
    )
    shown = ", ".join(operands) if operands else selector.pattern
    base = f"no matching paths: {shown}"
    if not operands:
        return SelectionError(base)
    cwd = _effective_current_directory(arguments, root)
    suggestions: list[tuple[str, str]] = []
    seen: set[str] = set()
    for operand in operands:
        match = _strip_repeated_prefix(operand, cwd)
        if match is None:
            continue
        suggestion, repeated = match
        if suggestion not in seen:
            seen.add(suggestion)
            suggestions.append((suggestion, repeated))
    if len(suggestions) == 1:
        suggestion, repeated = suggestions[0]
        return SelectionError(
            f"{base}\n"
            f"  Already inside '{repeated}'.\n"
            "  Did you mean:\n"
            f"    {suggestion}"
        )
    if suggestions:
        lines = "\n".join(f"    {suggestion}" for suggestion, _ in suggestions)
        return SelectionError(f"{base}\n  Did you mean:\n{lines}")
    return SelectionError(base)


def _list_local(
    arguments: argparse.Namespace,
    store: ConfigurationStore,
    output: TextIO,
) -> str:
    _, name, profile = _resolve_profile(arguments, store)
    root = _require_local_root(name, profile)
    selector = _list_selection(arguments, root)
    raw_snapshot = snapshot_local(
        root,
        _effective_rules(store, profile),
        selector,
        traverse_excluded=True,
    )
    if not raw_snapshot.entries:
        raise _no_matches_error(arguments, root, selector)
    snapshot = TreeSnapshot(
        tuple(
            entry
            for entry in raw_snapshot.entries
            if selector.includes_result(
                entry.path,
                directory=entry.kind == "directory",
            )
            and (not arguments.included_only or not entry.excluded)
        )
    )
    display_base = _profile_relative_current_directory(arguments, root)
    return _format_tree_listing(
        arguments,
        snapshot,
        heading=f"Local tree for profile '{name}':",
        empty_message=f"Local tree for profile '{name}' is empty.",
        display_base=display_base,
        output=output,
        status_for=lambda entry: (
            "x" if entry.excluded else " ",
            "\033[90m" if entry.excluded else None,
            entry.excluded,
            None,
        ),
    )


def _list_remote(
    arguments: argparse.Namespace,
    store: ConfigurationStore,
    progress: TextIO,
    output: TextIO,
) -> str:
    _, name, profile = _resolve_profile(arguments, store)
    root = _require_local_root(name, profile)
    selector = _list_selection(arguments, root)
    rules = _effective_rules(store, profile)
    print(f"Listing remote files for profile '{name}'...", file=progress, flush=True)
    print(_connecting(profile), file=progress, flush=True)
    with _open_transport(profile) as transport:
        _report_connection(transport, profile, progress)
        print("Reading remote files...", file=progress, flush=True)
        with DirectoryReadProgress(progress, transient=True) as reading:
            raw_snapshot = transport.snapshot(
                rules,
                selector,
                traverse_excluded=True,
                directory_progress=reading.reading,
                directory_counts=reading.counts,
                file_progress=reading.file_read,
            )
    if not raw_snapshot.entries:
        raise _no_matches_error(arguments, root, selector)
    snapshot = TreeSnapshot(
        tuple(
            entry
            for entry in raw_snapshot.entries
            if selector.includes_result(
                entry.path,
                directory=entry.kind == "directory",
            )
            and (
                not arguments.included_only
                or (not entry.excluded and not entry.remote_excluded)
            )
        )
    )
    display_base = _profile_relative_current_directory(arguments, root)

    def remote_status(
        entry: TreeEntry,
    ) -> tuple[str, str | None, bool, str | None]:
        if entry.remote_excluded or entry.excluded:
            marker = "#" if entry.remote_excluded else "x"
            return marker, _DIFF_MARKER_COLORS[marker], True, None
        return " ", None, False, None

    return _format_tree_listing(
        arguments,
        snapshot,
        heading=f"Remote tree for profile '{name}':",
        empty_message=f"Remote tree for profile '{name}' is empty.",
        display_base=display_base,
        output=output,
        status_for=remote_status,
    )


def _comparison_kind(entry: ComparisonEntry) -> str:
    if (
        entry.local_kind is not None
        and entry.remote_kind is not None
        and entry.local_kind != entry.remote_kind
    ):
        return f"{entry.local_kind}->{entry.remote_kind}"
    return entry.local_kind or entry.remote_kind or "unknown"


def _comparison_marker(entry: ComparisonEntry) -> str:
    side = (
        "r" if entry.local_kind is None
        else "l" if entry.remote_kind is None
        else " "
    )
    exclusion = (
        "#" if entry.state == "remote-excluded"
        else "x" if entry.state == "excluded"
        else " "
    )
    action = {
        "excluded": " ",
        "conflict": "?",
        "unchanged": "=",
        "untraversed": " ",
        "skip": " ",
        "create-remote": "+",
        "upload": "+",
        "replace-remote": "~",
        "replace-local": "~",
        "delete-remote": "-",
    }[entry.action]
    return f"{action}{exclusion} {side}"


def _comparison_marker_color(marker: str) -> str | None:
    action, exclusion, side = marker[0], marker[1], marker[3]
    return (
        _DIFF_MARKER_COLORS.get(action)
        or _DIFF_MARKER_COLORS.get(exclusion)
        or _DIFF_MARKER_COLORS.get(side)
    )


def _comparison_entry_kind(entry: ComparisonEntry, direction: str) -> str:
    selected = entry.local_kind if direction == "push" else entry.remote_kind
    return selected or entry.remote_kind or entry.local_kind or "unknown"


def _use_color(output: TextIO) -> bool:
    if "NO_COLOR" in os.environ:
        return False
    is_terminal = getattr(output, "isatty", None)
    return bool(is_terminal and is_terminal())


def _format_legend(output: TextIO) -> str:
    color = _use_color(output)
    entries = (
        ("+  l", "local-only; upload", _DIFF_MARKER_COLORS["+"]),
        ("~   ", "present on both sides; update", _DIFF_MARKER_COLORS["~"]),
        ("   r", "remote-only; retain", _DIFF_MARKER_COLORS["r"]),
        ("-  r", "remote-only; delete with --prune", _DIFF_MARKER_COLORS["-"]),
        ("l", "local only", _DIFF_MARKER_COLORS["l"]),
        ("r", "remote only", _DIFF_MARKER_COLORS["r"]),
        (" ", "blank side column: present on both sides", None),
        (
            "?",
            "conflict; destination not older, or type mismatch",
            _DIFF_MARKER_COLORS["?"],
        ),
        ("=", "unchanged file", None),
        ("x", "locally excluded; leave untouched unless -x", _DIFF_MARKER_COLORS["x"]),
        ("#", "remotely excluded; leave untouched", _DIFF_MARKER_COLORS["#"]),
        ("/", "directory", _DIRECTORY_COLOR),
        ("▸", "contents not inspected", _COLLAPSED_DIRECTORY_COLOR),
    )
    lines = ["Diff legend:"]
    for marker, meaning, style in entries:
        rendered = f"{style}{marker}{_RESET}" if color and style else marker
        lines.append(f"  {rendered}  {meaning}")
    return "\n".join(lines)


def _format_path_line(
    marker: str,
    *,
    directory: bool,
    path: str,
    depth: int = 0,
    color: bool,
    marker_color: str | None,
    excluded: bool,
    collapsed: bool = False,
    path_color: str | None = None,
) -> str:
    indent = "  " * depth
    label = f"{path}/" if directory else path
    traversal = " ▸" if collapsed else ""
    body = f"{marker} {indent}{label}{traversal}"
    if not color:
        return body
    if len(marker) == 4:
        action, exclusion, side = marker[0], marker[1], marker[3]
        side_color = _DIFF_MARKER_COLORS.get(side)
        exclusion_color = _DIFF_MARKER_COLORS.get(exclusion)
        rendered_side = (
            f"{side_color}{side}{_RESET}" if side_color and side != " " else side
        )
        rendered_exclusion = (
            f"{exclusion_color}{exclusion}{_RESET}"
            if exclusion_color and exclusion != " "
            else exclusion
        )
        rendered_action = (
            f"{marker_color}{action}{_RESET}"
            if marker_color and action != " "
            else action
        )
        rendered_status = f"{rendered_action}{rendered_exclusion} {rendered_side}"
        if directory:
            directory_color = (
                _COLLAPSED_DIRECTORY_COLOR
                if collapsed and not marker.strip()
                else path_color
                or (_EXCLUDED_DIRECTORY_COLOR if excluded else _DIRECTORY_COLOR)
            )
            suffix = " ▸" if collapsed else ""
            return (
                f"{rendered_status} {indent}"
                f"{directory_color}{path}/{suffix}{_RESET}"
            )
        path_style = marker_color or side_color
        rendered_path = (
            f"{path_style}{label}{traversal}{_RESET}"
            if path_style
            else f"{label}{traversal}"
        )
        return f"{rendered_status} {indent}{rendered_path}"
    if directory:
        if collapsed:
            colored_marker = (
                f"{marker_color}{marker}{_RESET}" if marker_color else marker
            )
            return (
                f"{colored_marker} {indent}"
                f"{_COLLAPSED_DIRECTORY_COLOR}{path}/ ▸{_RESET}"
            )
        directory_color = path_color or (
            _EXCLUDED_DIRECTORY_COLOR if excluded else _DIRECTORY_COLOR
        )
        colored_marker = (
            f"{marker_color}{marker}{_RESET}" if marker_color else marker
        )
        return f"{colored_marker} {indent}{directory_color}{path}/{_RESET}"
    if marker_color:
        return f"{marker_color}{body}{_RESET}"
    return body


def _file_browser_order(
    entries: Sequence[_EntryT],
    *,
    path_of: Callable[[_EntryT], str],
    directory_of: Callable[[_EntryT], bool],
) -> tuple[_EntryT, ...]:
    directory_paths = {
        path_of(entry) for entry in entries if directory_of(entry)
    }
    for entry in entries:
        parts = PurePosixPath(path_of(entry)).parts
        directory_paths.update(
            PurePosixPath(*parts[:index]).as_posix()
            for index in range(1, len(parts))
        )

    def order_key(entry: _EntryT) -> tuple[tuple[int, str, str], ...]:
        parts = PurePosixPath(path_of(entry)).parts
        return tuple(
            (
                0
                if PurePosixPath(*parts[: index + 1]).as_posix()
                in directory_paths
                else 1,
                part.casefold(),
                part,
            )
            for index, part in enumerate(parts)
        )

    return tuple(sorted(entries, key=order_key))


def _format_comparison_entries(
    entries: Sequence[ComparisonEntry],
    direction: str,
    *,
    color: bool,
    collapsed_paths: frozenset[str] = frozenset(),
    display_path: Callable[[str], tuple[int, str]] | None = None,
) -> tuple[str, ...]:
    lines: list[str] = []
    for entry in _file_browser_order(
        entries,
        path_of=lambda item: item.path,
        directory_of=lambda item: _comparison_entry_kind(item, direction)
        == "directory",
    ):
        collapsed = entry.path in collapsed_paths
        directory = _comparison_entry_kind(entry, direction) == "directory"
        marker = (
            "    "
            if directory and entry.action == "unchanged"
            else _comparison_marker(entry)
        )
        depth, path = display_path(entry.path) if display_path else (0, entry.path)
        lines.append(
            _format_path_line(
                marker,
                directory=directory,
                path=path,
                depth=depth,
                color=color,
                marker_color=_comparison_marker_color(marker),
                excluded=entry.action == "excluded",
                collapsed=collapsed,
            )
        )
    return tuple(lines)


def _scoped_display_path(
    path: str,
    *,
    display_root: PurePosixPath | None,
) -> tuple[int, str]:
    profile_path = PurePosixPath(path)
    if display_root is None:
        return 0, profile_path.as_posix()
    if profile_path == display_root and display_root.parts:
        return 0, display_root.as_posix()
    relative = (
        profile_path.relative_to(display_root)
        if display_root.parts
        else profile_path
    )
    depth = len(relative.parts) if display_root.parts else max(
        len(relative.parts) - 1,
        0,
    )
    return depth, relative.name


def _comparison_ancestors(
    path: str,
    *,
    display_root: PurePosixPath | None,
) -> tuple[PurePosixPath, ...]:
    profile_path = PurePosixPath(path)
    start = len(display_root.parts) if display_root is not None else 1
    start = max(start, 1)
    return tuple(
        PurePosixPath(*profile_path.parts[:length])
        for length in range(start, len(profile_path.parts))
        if display_root is None
        or profile_path.parts[: len(display_root.parts)] == display_root.parts
    )


def _format_compact_comparison_entry(
    entry: ComparisonEntry,
    direction: str,
    *,
    color: bool,
    collapsed: bool,
    display_root: PurePosixPath | None,
    emitted_directories: set[str],
) -> tuple[str, ...]:
    lines: list[str] = []
    for ancestor in _comparison_ancestors(
        entry.path,
        display_root=display_root,
    ):
        ancestor_path = ancestor.as_posix()
        if ancestor_path in emitted_directories:
            continue
        depth, label = _scoped_display_path(
            ancestor_path,
            display_root=display_root,
        )
        lines.append(
            _format_path_line(
                "    ",
                directory=True,
                path=label,
                depth=depth,
                color=color,
                marker_color=None,
                excluded=False,
            )
        )
        emitted_directories.add(ancestor_path)
    lines.extend(
        _format_comparison_entries(
            (entry,),
            direction,
            color=color,
            collapsed_paths=frozenset((entry.path,)) if collapsed else frozenset(),
            display_path=lambda path: _scoped_display_path(
                path,
                display_root=display_root,
            ),
        )
    )
    if _comparison_entry_kind(entry, direction) == "directory":
        emitted_directories.add(entry.path)
    return tuple(lines)


def _scope_header_lines(
    display_root: PurePosixPath | None,
    *,
    anchored: bool,
    color: bool,
) -> tuple[str, ...]:
    if display_root is None:
        return ()
    if anchored or not display_root.parts:
        return ()
    return (
        _format_path_line(
            "    ",
            directory=True,
            path=display_root.as_posix(),
            color=color,
            marker_color=None,
            excluded=False,
        ),
    )


def _file_selection(arguments: argparse.Namespace, root: Path) -> FileSelection:
    operands = list(normalize_pattern_operands(arguments))
    current_directory = _effective_current_directory(arguments, root)
    recursive = arguments.recursive or (
        arguments.command in {"diff", "push"} and not arguments.shallow
    )
    if not operands:
        return _current_directory_selection(
            root,
            current_directory=current_directory,
            recursive=recursive,
        )
    return _directory_contents_selection(
        operands,
        root,
        current_directory=current_directory,
        recursive=recursive,
    )



def _push_comparison_selection(
    arguments: argparse.Namespace,
    root: Path,
    local: TreeSnapshot,
    selection: DirectoryContentsSelection,
) -> FileSelection:
    """Keep explicitly selected remote-only directories as deletion targets."""
    local_entries = {entry.path: entry for entry in local.entries}
    for operand in normalize_pattern_operands(arguments):
        if operand == "." or any(character in operand for character in "*?["):
            continue
        path = FileSelector.from_argument(
            operand.rstrip("/"), profile_root=root,
            current_directory=_effective_current_directory(arguments, root),
        ).pattern
        entry = local_entries.get(path)
        if entry is None or (entry.excluded and entry.kind == "directory"):
            return selection.traversal
    return selection


def _selection_from_values(
    values: Sequence[str],
    root: Path,
    current_directory: Path,
) -> FileSelection:
    selectors = tuple(
        FileSelector.from_argument(
            value,
            profile_root=root,
            current_directory=current_directory,
        )
        for value in values
    )
    if len(selectors) == 1:
        return selectors[0]
    return FileSelectorSet(selectors)


def _list_selection(
    arguments: argparse.Namespace,
    root: Path,
) -> DirectoryContentsSelection:
    operands = list(normalize_pattern_operands(arguments))
    current_directory = _effective_current_directory(arguments, root)
    if not operands:
        return _current_directory_selection(
            root,
            current_directory=current_directory,
            recursive=arguments.recursive,
        )
    return _directory_contents_selection(
        operands,
        root,
        current_directory=current_directory,
        recursive=arguments.recursive,
    )


def _current_directory_selection(
    root: Path,
    *,
    current_directory: Path,
    recursive: bool,
) -> DirectoryContentsSelection:
    pattern = "**" if recursive else "*"
    return DirectoryContentsSelection(
        _selection_from_values(
            (pattern,),
            root,
            current_directory,
        )
    )


def _directory_contents_selection(
    operands: Sequence[str],
    root: Path,
    *,
    current_directory: Path,
    recursive: bool,
) -> DirectoryContentsSelection:
    traversal_patterns: list[str] = []
    container_patterns: list[str] = []
    for operand in operands:
        if operand == ".":
            traversal_patterns.append("**" if recursive else "*")
            continue
        normalized = operand.rstrip("/")
        container_patterns.append(normalized)
        traversal_patterns.extend(
            (
                normalized,
                f"{normalized}/{'**' if recursive else '*'}",
            )
        )
    traversal = _selection_from_values(
        traversal_patterns,
        root,
        current_directory,
    )
    containers = (
        _selection_from_values(container_patterns, root, current_directory)
        if container_patterns
        else None
    )
    return DirectoryContentsSelection(traversal, containers)


def _filtered_listing(
    listing: TreeSnapshot,
    selector: FileSelection | None,
) -> TreeSnapshot:
    return TreeSnapshot(
        tuple(
            entry
            for entry in listing.entries
            if selector is None or selector.matches(entry.path)
        )
    )


def _descendant_directories(
    local: TreeSnapshot,
    remote: TreeSnapshot,
    rules: RuleSet,
    selector: FileSelection | None,
    *,
    descend_remote_only: bool,
) -> tuple[tuple[PurePosixPath, bool, bool], ...]:
    local_directories = {
        entry.path: entry for entry in local.entries if entry.kind == "directory"
    }
    remote_directories = {
        entry.path: entry for entry in remote.entries if entry.kind == "directory"
    }
    paths = sorted(local_directories.keys() | remote_directories.keys())
    descendants: list[tuple[PurePosixPath, bool, bool]] = []
    for path in paths:
        local_entry = local_directories.get(path)
        remote_entry = remote_directories.get(path)
        if local_entry is None and not descend_remote_only:
            continue
        if selector is not None and not selector.may_match_descendant(path):
            continue
        if (
            any(
                entry is not None and entry.excluded
                for entry in (local_entry, remote_entry)
            )
            and not rules.may_include_descendant(path, target="local")
        ):
            continue
        if any(
            entry is not None and entry.remote_excluded
            for entry in (local_entry, remote_entry)
        ):
            continue
        descendants.append(
            (PurePosixPath(path), local_entry is not None, remote_entry is not None)
        )
    return tuple(descendants)


def _profile_relative_current_directory(
    arguments: argparse.Namespace,
    root: Path,
) -> PurePosixPath:
    current = _effective_current_directory(arguments, root)
    try:
        relative = current.relative_to(root)
    except ValueError:
        return PurePosixPath()
    return PurePosixPath(*relative.parts)


def _traversal_roots(
    arguments: argparse.Namespace,
    root: Path,
) -> tuple[_TraversalRoot, ...]:
    """Find the narrowest folders to start from; diff, push and pull share them.

    Starting at a named folder reaches it even inside an excluded folder.
    """
    base = _profile_relative_current_directory(arguments, root)
    operands = normalize_pattern_operands(arguments)
    if not operands:
        return (_TraversalRoot(base),)

    candidates: list[_TraversalRoot] = []
    for operand in operands:
        profile_path = base / PurePosixPath(operand)
        if operand == ".":
            candidates.append(_TraversalRoot(base))
            continue

        wildcard_index = next(
            (
                index
                for index, part in enumerate(profile_path.parts)
                if "*" in part
            ),
            None,
        )
        if wildcard_index is not None:
            fixed_parts = profile_path.parts[:wildcard_index]
            fixed = PurePosixPath(*fixed_parts) if fixed_parts else PurePosixPath()
            candidates.append(_TraversalRoot(fixed))
            continue

        local_path = root.joinpath(*profile_path.parts)
        if local_path.is_dir() and not local_path.is_symlink():
            candidates.append(_TraversalRoot(profile_path, include_container=True))
        else:
            candidates.append(_TraversalRoot(profile_path.parent))

    ordered = sorted(
        candidates,
        key=lambda item: (item.path.parts, item.include_container),
    )
    roots: list[_TraversalRoot] = []
    for candidate in ordered:
        covering = next(
            (
                existing
                for existing in roots
                if candidate.path.parts[: len(existing.path.parts)]
                == existing.path.parts
            ),
            None,
        )
        if covering is None:
            roots.append(candidate)
        elif covering.path == candidate.path and candidate.include_container:
            roots[roots.index(covering)] = candidate
    return tuple(roots)


def _resume_directory(value: str | None) -> PurePosixPath | None:
    if value is None:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise SelectionError(
            "resume directory must be a profile-relative directory"
        )
    if any(character in value for character in "*?["):
        raise SelectionError("resume directory cannot contain wildcards")
    return path


def _resume_command(arguments: argparse.Namespace, directory: PurePosixPath) -> str:
    command = ["hlsync"]
    if arguments.profile_prefix is not None:
        command.append(arguments.profile_prefix)
    command.extend(("diff", *arguments.pattern_operands))
    if arguments.pull:
        command.append("--pull")
    if arguments.prune:
        command.append("--prune")
    if arguments.recursive:
        command.append("--recursive")
    if arguments.shallow:
        command.append("--shallow")
    if arguments.include_excluded:
        command.append("--include-excluded")
    if arguments.show_all:
        command.append("--all")
    command.extend(("--paged", "--resume", directory.as_posix()))
    return shlex.join(command)


def _build_plan(
    arguments: argparse.Namespace,
    root: Path,
    transport: RemoteTransport,
    rules: RuleSet,
    *,
    direction: str,
    progress: TextIO,
) -> tuple[TreeSnapshot, TreeSnapshot, ComparisonPlan]:
    selector = _file_selection(arguments, root)
    prune_remote = direction == "push" and getattr(arguments, "prune", False)
    print("Scanning local files...", file=progress, flush=True)

    def report_local_directory(directory: PurePosixPath) -> None:
        print(f"  Scanning {directory.as_posix()}", file=progress, flush=True)

    starts = tuple(start.path for start in _traversal_roots(arguments, root))
    local = snapshot_local(
        root,
        rules,
        selector,
        starts=starts,
        traverse_excluded=False,
        respect_remote_boundaries=True,
        directory_progress=report_local_directory,
    )
    print("Reading remote files...", file=progress, flush=True)

    with DirectoryReadProgress(progress) as reading:
        remote = transport.snapshot(
            rules,
            selector,
            starts=starts,
            traverse_excluded=False,
            artifact_recovery=reading.message if direction == "push" else None,
            directory_progress=reading.reading,
            directory_counts=reading.counts,
            file_progress=reading.file_read,
        )
    print("Comparing local and remote files...", file=progress, flush=True)
    comparison_selection = (
        _push_comparison_selection(arguments, root, local, selector)
        if direction == "push" and prune_remote
        else selector
    )
    try:
        plan = build_comparison(
            local,
            remote,
            direction=direction,
            prune_remote=prune_remote,
            force=getattr(arguments, "force", False),
            selector=comparison_selection if arguments.pattern_operands else None,
        )
    except SelectionError as error:
        raise _no_matches_error(arguments, root, comparison_selection) from error
    untraversed_directories = frozenset(
        entry.path
        for entry in plan.entries
        if _comparison_entry_kind(entry, direction) == "directory"
        and not selector.may_match_descendant(entry.path)
        and entry.action != "excluded"
    )
    plan = mark_untraversed_directories(plan, untraversed_directories)
    return local, remote, plan


def _diff(
    arguments: argparse.Namespace,
    store: ConfigurationStore,
    progress: TextIO,
    output: TextIO,
) -> None:
    _, name, profile = _resolve_profile(arguments, store)
    root = _require_local_root(name, profile)
    if arguments.resume is not None and not arguments.paged:
        raise ConfigurationError("--resume requires --paged")
    resume = _resume_directory(arguments.resume)
    selector = _file_selection(arguments, root)
    rules = _command_rules(arguments, store, profile)
    direction = "pull" if arguments.pull else "push"
    prune_remote = direction == "push" and arguments.prune
    color = _use_color(output)
    print(f"Checking differences for profile '{name}'...", file=progress, flush=True)
    options = _active_options(arguments)
    if options is not None:
        print(options, file=progress, flush=True)
    print(_connecting(profile), file=progress, flush=True)
    traversal_roots = _traversal_roots(arguments, root)
    if resume is not None:
        root_index = next(
            (
                index
                for index, traversal_root in enumerate(traversal_roots)
                if resume.parts[: len(traversal_root.path.parts)]
                == traversal_root.path.parts
            ),
            None,
        )
        if root_index is None:
            raise SelectionError(f"resume directory '{resume}' is not reachable")
        traversal_roots = traversal_roots[root_index:]
    pending: list[_PendingDiffDirectory | _PendingDiffOutput] = [
        _PendingDiffDirectory(
            path=traversal_root.path,
            has_local=local_directory_exists(root, traversal_root.path),
            has_remote=True,
            include_container=traversal_root.include_container,
            is_root=True,
            display_root=(
                traversal_root.path if len(traversal_roots) == 1 else None
            ),
            display_anchor=traversal_root.include_container,
        )
        for traversal_root in reversed(traversal_roots)
    ]
    seeking = resume is not None
    selected_count = 0
    displayed_count = 0
    hidden: dict[str, int] = {}
    emitted_directories: set[str] = set()

    def format_entries(
        entries: Sequence[ComparisonEntry],
        collapsed_paths: frozenset[str],
        display_root: PurePosixPath | None,
    ) -> tuple[str, ...]:
        if not arguments.show_all:
            return tuple(
                line
                for entry in entries
                for line in _format_compact_comparison_entry(
                    entry,
                    direction,
                    color=color,
                    collapsed=entry.path in collapsed_paths,
                    display_root=display_root,
                    emitted_directories=emitted_directories,
                )
            )
        return _format_comparison_entries(
            entries,
            direction,
            color=color,
            collapsed_paths=collapsed_paths,
            display_path=lambda path: _scoped_display_path(
                path, display_root=display_root,
            ),
        )

    with (
        _open_transport(profile) as transport,
        DirectoryReadProgress(progress, transient=True) as reading,
    ):
        _report_connection(transport, profile, progress)
        print("Comparing local and remote folders...", file=progress, flush=True)
        if pending and arguments.show_all:
            for line in _scope_header_lines(
                pending[-1].display_root,
                anchored=pending[-1].display_anchor,
                color=color,
            ):
                print(line, file=output, flush=True)
                displayed_count += 1
        while pending:
            current = pending.pop()
            if isinstance(current, _PendingDiffOutput):
                lines = format_entries(
                    (current.entry,), current.collapsed_paths, current.display_root,
                )
                for line in lines:
                    print(line, file=output, flush=True)
                displayed_count += len(lines)
                continue
            directory = current.path
            display_directory = directory.as_posix()
            local_listing = (
                list_local_directory(root, directory, rules)
                if current.has_local
                else TreeSnapshot()
            )
            remote_directory_exists = current.has_remote
            reading.reading(directory)
            try:
                remote_listing = (
                    transport.list_directory(
                        directory, rules, file_progress=reading.file_read
                    )
                    if current.has_remote
                    else TreeSnapshot()
                )
            except PathOperationError:
                if not current.is_root or not directory.parts:
                    raise
                remote_directory_exists = False
                remote_listing = TreeSnapshot()
            finally:
                reading.clear()
            descendants = _descendant_directories(
                local_listing,
                remote_listing,
                rules,
                selector,
                descend_remote_only=prune_remote,
            )
            pending_descendants = tuple(
                _PendingDiffDirectory(
                    path=path,
                    has_local=local_exists,
                    has_remote=remote_exists,
                    include_container=False,
                    is_root=False,
                    display_root=current.display_root,
                    display_anchor=current.display_anchor,
                )
                for path, local_exists, remote_exists in descendants
            )

            if seeking and directory != resume:
                assert resume is not None
                current_parts = directory.parts
                if resume.parts[: len(current_parts)] != current_parts:
                    raise SelectionError(
                        f"resume directory '{resume}' is not reachable"
                    )
                branch_length = len(current_parts) + 1
                branch = PurePosixPath(*resume.parts[:branch_length])
                matching_branch = next(
                    (
                        candidate
                        for candidate in pending_descendants
                        if candidate.path == branch
                    ),
                    None,
                )
                if matching_branch is None:
                    raise SelectionError(
                        f"resume directory '{resume}' is not reachable"
                    )
                later = tuple(
                    candidate
                    for candidate in pending_descendants
                    if candidate.path > branch
                )
                pending.extend(reversed(later))
                pending.append(matching_branch)
                continue

            seeking = False
            local = _filtered_listing(
                local_listing,
                selector,
            )
            remote = _filtered_listing(
                remote_listing,
                selector,
            )
            if current.include_container and directory.parts:
                container_path = directory.as_posix()
                excluded = rules.excludes(
                    container_path, target="local", is_directory=True
                )
                remote_excluded = rules.excludes(
                    container_path, target="remote", is_directory=True
                )
                if current.has_local:
                    local = TreeSnapshot(
                        local.entries
                        + (
                            TreeEntry(
                                container_path,
                                "directory",
                                excluded=excluded,
                                remote_excluded=remote_excluded,
                            ),
                        )
                    )
                if remote_directory_exists:
                    remote = TreeSnapshot(
                        remote.entries
                        + (
                            TreeEntry(
                                container_path,
                                "directory",
                                excluded=excluded,
                                remote_excluded=remote_excluded,
                            ),
                        )
                    )
            selected_count += len(local.entries) + len(remote.entries)
            plan = build_comparison(
                local,
                remote,
                direction=direction,
                prune_remote=prune_remote,
            )
            descended_paths = frozenset(
                path.as_posix() for path, _, _ in descendants
            )
            collapsed_paths = frozenset(
                entry.path
                for entry in plan.entries
                if _comparison_entry_kind(entry, direction) == "directory"
                and entry.path not in descended_paths
                and entry.path != directory.as_posix()
            )
            plan = mark_untraversed_directories(plan, collapsed_paths)
            shown = tuple(
                entry
                for entry in plan.entries
                if _diff_entry_visible(entry, direction, arguments)
            )
            for entry in plan.entries:
                if entry not in shown and entry.path != directory.as_posix():
                    category = _hidden_diff_category(entry)
                    if category is not None:
                        hidden[category] = hidden.get(category, 0) + 1

            if arguments.paged:
                pending.extend(reversed(pending_descendants))
                lines = format_entries(shown, collapsed_paths, current.display_root)
                for line in lines:
                    print(line, file=output, flush=True)
                displayed_count += len(lines)
                if not lines:
                    print(
                        _style_line(
                            f"  nothing to {direction} in {display_directory}",
                            _SUCCESS_COLOR,
                            output,
                        ),
                        file=output,
                        flush=True,
                    )
                for line in _hidden_summary(hidden, arguments, direction):
                    print(line, file=output, flush=True)
                if pending:
                    print(
                        f"Resume: {_resume_command(arguments, pending[-1].path)}",
                        file=output,
                        flush=True,
                    )
                return

            descendants_by_path = {
                descendant.path.as_posix(): descendant
                for descendant in pending_descendants
            }
            events: list[_PendingDiffDirectory | _PendingDiffOutput] = []
            ordered_entries = _file_browser_order(
                plan.entries,
                path_of=lambda item: item.path,
                directory_of=lambda item: (
                    _comparison_entry_kind(item, direction) == "directory"
                ),
            )
            directory_entries = tuple(
                entry
                for entry in ordered_entries
                if _comparison_entry_kind(entry, direction) == "directory"
            )
            file_entries = tuple(
                entry
                for entry in ordered_entries
                if _comparison_entry_kind(entry, direction) != "directory"
                and entry in shown
            )
            for entry in directory_entries:
                if entry in shown:
                    events.append(_PendingDiffOutput(
                        entry, collapsed_paths, current.display_root,
                    ))
                descendant = descendants_by_path.get(entry.path)
                if descendant is not None:
                    events.append(descendant)
            events.extend(
                _PendingDiffOutput(entry, collapsed_paths, current.display_root)
                for entry in file_entries
            )
            scheduled_paths = {
                event.path.as_posix()
                for event in events
                if isinstance(event, _PendingDiffDirectory)
            }
            events.extend(
                descendant
                for descendant in pending_descendants
                if descendant.path.as_posix() not in scheduled_paths
            )
            pending.extend(reversed(events))

    if seeking:
        assert resume is not None
        raise SelectionError(f"resume directory '{resume}' is not reachable")
    if arguments.pattern_operands and selected_count == 0:
        raise _no_matches_error(arguments, root, selector)
    if displayed_count == 0:
        print(
            _style_line(f"  nothing to {direction}", _SUCCESS_COLOR, output),
            file=output,
            flush=True,
        )
    for line in _hidden_summary(hidden, arguments, direction):
        print(line, file=output, flush=True)


_HIDDEN_DIFF_CATEGORIES = ("excluded", "remote-excluded", "remote-only", "local-only")


def _diff_entry_visible(
    entry: ComparisonEntry,
    direction: str,
    arguments: argparse.Namespace,
) -> bool:
    """Show what the transfer would do; -a shows everything."""
    return arguments.show_all or _shown_by_default(entry, direction)


def _shown_by_default(entry: ComparisonEntry, direction: str) -> bool:
    if entry.action == "excluded":
        return False
    if entry.action == "untraversed":
        # An unentered folder matters only if it could still hold changes.
        if direction == "push":
            return entry.local_kind is not None
        return entry.local_kind is not None and entry.remote_kind is not None
    return entry.action not in {"unchanged", "skip"}


def _hidden_diff_category(entry: ComparisonEntry) -> str | None:
    if entry.action == "excluded":
        return entry.state
    if entry.action in {"skip", "untraversed"}:
        if entry.local_kind is None:
            return "remote-only"
        if entry.remote_kind is None:
            return "local-only"
    return None


def _hidden_summary(
    hidden: dict[str, int],
    arguments: argparse.Namespace,
    direction: str,
) -> tuple[str, ...]:
    """Count the rows left out, then name each option that would include some.

    Diff hides rows; push and pull skip paths. Each names only its own options.
    """
    if not hidden:
        return ()
    counts = ", ".join(
        f"{hidden[category]} {category}"
        for category in _HIDDEN_DIFF_CATEGORIES
        if category in hidden
    )
    diff = arguments.command == "diff"
    hints = []
    # Offered only for named paths: a bare -x would take in every excluded file.
    if "excluded" in hidden and arguments.pattern_operands:
        hints.append("Use -x to include local exclusions")
    if "remote-only" in hidden and direction == "push" and not arguments.prune:
        hints.append(
            "Use -p to preview deleting remote-only"
            if diff
            else "Use -p to delete remote-only"
        )
    if diff:
        hints.append("Use -a to show everything")
    lines = [f"{'Not shown' if diff else 'Skipped'}: {counts}"]
    lines.extend(f"  {hint}" for hint in hints)
    return tuple(lines)


def _skipped_paths(
    plan: ComparisonPlan,
    named_folders: frozenset[str],
) -> dict[str, int]:
    """Count the paths a transfer leaves alone, as diff counts hidden rows.

    Like diff, the count leaves out the folders named on the command line.
    """
    skipped: dict[str, int] = {}
    for entry in plan.entries:
        if entry.path in named_folders or _shown_by_default(entry, plan.direction):
            continue
        category = _hidden_diff_category(entry)
        if category is not None:
            skipped[category] = skipped.get(category, 0) + 1
    return skipped


def _format_transfer(
    name: str,
    result: TransferResult,
    *,
    connections: int = 0,
    output: TextIO | None = None,
) -> str:
    direction = result.plan.direction.capitalize()
    if not result.succeeded:
        return _style_line(
            f"{direction} stopped after a failure for profile '{name}': "
            f"{result.changed_count} completed, {result.failed_count} failed, "
            f"{result.not_started_count} not started.",
            _ERROR_COLOR,
            output,
        )
    count = result.changed_count
    if count == 0:
        nothing = f"  Nothing to {result.plan.direction}"
        if result.plan.direction == "push" and result.unchanged_file_count:
            files = result.unchanged_file_count
            noun = "file is" if files == 1 else "files are"
            nothing += f"; {files} {noun} up to date in this scope"
        lines = [_style_line(f"{nothing}.", _SUCCESS_COLOR, output)]
    else:
        changes = f"{count} change{'s' if count != 1 else ''}"
        over = (
            f" over {connections} connection{'s' if connections != 1 else ''}"
            if connections
            else ""
        )
        lines = [
            _style_line(
                f"{direction} complete: {changes}{over}.",
                _SUCCESS_COLOR,
                output,
            )
        ]
    if result.plan.direction == "pull":
        skipped = [entry for entry in result.plan.entries if entry.action == "skip"]
        if skipped:
            lines.append("Remote-only paths not restored:")
            lines.extend(f"  {entry.path}" for entry in skipped)
    return "\n".join(lines)


def _report_transfer_operation(
    operation: TransferOperation | TransferIssue,
    progress: TextIO,
) -> None:
    if isinstance(operation, TransferIssue):
        line = f"failed  {operation.path}: {operation.reason}"
        if _use_color(progress):
            line = f"\033[31m{line}{_RESET}"
        print(f"  {line}", file=progress, flush=True)
        return
    marker = _TRANSFER_MARKERS[operation.action]
    print(
        "  " + _format_path_line(
            marker,
            directory=operation.kind == "directory",
            path=operation.path,
            color=_use_color(progress),
            marker_color=_DIFF_MARKER_COLORS[marker],
            excluded=False,
        ),
        file=progress,
        flush=True,
    )


def _byte_label(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{size} B"
        value /= 1024
    raise AssertionError("unreachable byte unit")


class _UploadProgress:
    def __init__(self, output: TextIO, uploads: dict[str, int]) -> None:
        self.output = output
        self.uploads = uploads
        self.total_bytes = sum(uploads.values())
        self.sent = 0
        self.completed = 0
        self.issues = 0
        self.last_draw = 0.0
        self.visible = False
        self.terminal = bool(
            uploads and output.isatty() and os.environ.get("TERM") != "dumb"
        )
        if uploads:
            print(
                f"Uploading: {len(uploads)} files · {_byte_label(self.total_bytes)}.",
                file=output, flush=True,
            )

    def clear(self) -> None:
        if self.visible:
            print("\r\033[2K", end="", file=self.output, flush=True)
            self.visible = False

    def draw(self, *, force: bool = False) -> None:
        if not self.terminal:
            return
        now = time.monotonic()
        if not force and now - self.last_draw < 0.1:
            return
        self.last_draw = now
        fraction = (
            self.sent / self.total_bytes if self.total_bytes
            else self.completed / len(self.uploads)
        )
        filled = min(16, int(fraction * 16))
        bar = "#" * filled + "-" * (16 - filled)
        line = (
            f"  [{bar}] {self.completed}/{len(self.uploads)} installed · "
            f"{_byte_label(self.sent)}/{_byte_label(self.total_bytes)} sent"
        )
        if self.issues:
            line += f" · {self.issues} failed"
        width = max(1, shutil.get_terminal_size().columns - 1)
        print(f"\r\033[2K{line[:width]}", end="", file=self.output, flush=True)
        self.visible = True

    def advance(self, count: int) -> None:
        self.sent += count
        self.draw()

    def report(self, event: TransferOperation | TransferIssue) -> None:
        self.clear()
        if event.path in self.uploads:
            if isinstance(event, TransferIssue):
                self.issues += 1
            else:
                self.completed += 1
        _report_transfer_operation(event, self.output)
        self.draw(force=True)

    def finish(self) -> None:
        if self.terminal:
            self.draw(force=True)
            print(file=self.output, flush=True)
            self.visible = False


def _skipped_summary(
    arguments: argparse.Namespace,
    root: Path,
    plan: ComparisonPlan,
) -> tuple[str, ...]:
    named_folders = frozenset(
        start.path.as_posix()
        for start in _traversal_roots(arguments, root)
        if start.include_container
    )
    skipped = _skipped_paths(plan, named_folders)
    if plan.direction == "pull":
        # Pull already lists the remote-only paths it did not restore.
        skipped.pop("remote-only", None)
    return _hidden_summary(skipped, arguments, plan.direction)


def _confirm_push(
    name: str,
    arguments: argparse.Namespace,
    root: Path,
    local: TreeSnapshot,
    remote: TreeSnapshot,
    plan: ComparisonPlan,
    uploads: dict[str, int],
    stdin: TextIO,
    progress: TextIO,
) -> bool:
    preflight_transfer(plan, root, local)
    operations = planned_transfer_operations(plan, remote)
    print("Planned changes:", file=progress, flush=True)
    for operation in operations:
        _report_transfer_operation(operation, progress)
    if uploads:
        file_noun = "file" if len(uploads) == 1 else "files"
        total = _byte_label(sum(uploads.values()))
        print(
            f"Planned uploads: {len(uploads)} {file_noun} · {total}.",
            file=progress,
            flush=True,
        )
    for line in _skipped_summary(arguments, root, plan):
        print(line, file=progress, flush=True)
    count = len(operations)
    noun = "change" if count == 1 else "changes"
    return _confirm(
        f"Push {count} {noun} to '{name}'? [y/N] ",
        stdin,
        progress,
        default=False,
        eof_message=(
            "confirmation requires yes or no\n"
            "  Pass -y/--yes to push without prompting."
        ),
        single_key=True,
    )


def _transfer(
    arguments: argparse.Namespace,
    store: ConfigurationStore,
    stdin: TextIO,
    progress: TextIO,
    output: TextIO,
) -> tuple[str, bool]:
    _, name, profile = _resolve_profile(arguments, store)
    root = _require_local_root(name, profile)
    print(
        f"Preparing {arguments.command} for profile '{name}'...",
        file=progress,
        flush=True,
    )
    options = _active_options(arguments)
    if options is not None:
        print(options, file=progress, flush=True)
    print(_connecting(profile), file=progress, flush=True)
    with _open_transport(profile) as transport, ExitStack() as sessions:
        _report_connection(transport, profile, progress)
        local, remote, plan = _build_plan(
            arguments,
            root,
            transport,
            _command_rules(arguments, store, profile),
            direction=arguments.command,
            progress=progress,
        )
        upload_paths = {
            entry.path for entry in plan.entries
            if entry.action in {"upload", "replace-remote"}
        }
        uploads = {
            entry.path: entry.size or 0
            for entry in local.entries
            if entry.path in upload_paths
        } if arguments.command == "push" else {}
        executable_actions = {
            "create-remote",
            "upload",
            "replace-remote",
            "replace-local",
            "delete-remote",
        }
        has_work = any(entry.action in executable_actions for entry in plan.entries)
        if (
            arguments.command == "push"
            and has_work
            and not getattr(arguments, "yes", False)
            and not _confirm_push(
                name, arguments, root, local, remote, plan, uploads, stdin, progress
            )
        ):
            return _style_line("Push cancelled.", _WARNING_COLOR, output), True
        feedback = _UploadProgress(progress, uploads)
        if has_work and transport.missing_remote_root:
            transport.create_remote_root()
            print(
                f"Created remote root {transport.remote_root}.",
                file=progress,
                flush=True,
            )
        upload_sessions = (
            _open_upload_sessions(
                profile, arguments.jobs, len(uploads), sessions, progress
            )
            if uploads
            else ()
        )
        if has_work:
            progress_message = (
                "Pushing changes..."
                if arguments.command == "push"
                else "Pulling changes..."
            )
            print(progress_message, file=progress, flush=True)
        try:
            feedback.draw(force=True)
            result = execute_transfer(
                plan,
                local_root=root,
                local=local,
                remote=remote,
                transport=transport,
                progress=feedback.report,
                byte_progress=feedback.advance if uploads else None,
                upload_sessions=upload_sessions,
            )
        finally:
            feedback.finish()
    message = _format_transfer(
        name,
        result,
        connections=len(upload_sessions) + 1 if uploads else 0,
        output=output,
    )
    if result.succeeded:
        summary = _skipped_summary(arguments, root, plan)
        message = "\n".join((message, *summary))
    return message, result.succeeded


def _show_help(
    parser: argparse.ArgumentParser,
    topic: str | None,
    stdin: TextIO,
    stdout: TextIO,
) -> str:
    if topic is None:
        return parser.format_help().rstrip()
    subparser = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    resolved = _resolve_command_name(topic, stdin=stdin, stdout=stdout)
    return subparser.choices[resolved].format_help().rstrip()


def _run_completion(
    words: list[str],
    store: ConfigurationStore,
    parser: argparse.ArgumentParser,
    stdout: TextIO,
) -> int:
    try:
        configuration = store.load()
    except (ConfigurationError, OSError):
        return 0
    try:
        cwd: Path | None = Path.cwd()
    except OSError:
        cwd = None
    result = complete_words(
        words,
        configuration,
        parser,
        canonical_commands=CANONICAL_COMMANDS,
        command_aliases=COMMAND_ALIASES,
        profile_aware_commands=PROFILE_AWARE_COMMANDS,
        max_upload_jobs=MAX_UPLOAD_JOBS,
        resolve_invocation=lambda raw: _resolve_invocation(
            raw, stdin=None, stdout=None
        ),
        cwd=cwd,
    )
    if result.mode == "candidates":
        for item in result.items:
            print(item, file=stdout)
    elif result.base_directory is not None:
        print(result.base_directory, file=stdout)
    return result.exit_status


def run(
    argv: Sequence[str] | None = None,
    *,
    store: ConfigurationStore | None = None,
    stdin: TextIO = sys.stdin,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
) -> int:
    parser = build_parser()
    raw_arguments = list(sys.argv[1:] if argv is None else argv)
    if raw_arguments[:1] == [COMPLETE]:
        return _run_completion(
            raw_arguments[1:],
            store or ConfigurationStore(),
            parser,
            stdout,
        )
    try:
        raw_arguments, profile_prefix = _resolve_invocation(
            raw_arguments,
            stdin=stdin,
            stdout=stdout,
        )
    except ConfigurationError as error:
        parser.error(str(error))
    arguments = parser.parse_args(raw_arguments)
    arguments.profile_prefix = profile_prefix
    if arguments.legend:
        if arguments.command is not None:
            parser.error("--legend cannot be combined with a command")
        print(_format_legend(stdout), file=stdout)
        return 0
    if arguments.command is None:
        parser.error("a command is required unless --legend is supplied")
    configuration_store = store or ConfigurationStore()
    exit_status = 0
    try:
        _validate_profile_prefix(arguments)
        if arguments.command in {
            "exclude",
            "include",
            "list",
            "diff",
            "push",
            "pull",
        } and not _confirm_stripped_operands(
            arguments, configuration_store, stdin, stderr
        ):
            print(_style_line("Cancelled.", _WARNING_COLOR, stdout), file=stdout)
            return 0
        if arguments.command == "create":
            message = _style_first_line(
                _create_profile(arguments, configuration_store, stdin, stdout),
                _SUCCESS_COLOR,
                stdout,
            )
        elif arguments.command == "connect":
            message = _style_first_line(
                _connect(arguments, configuration_store),
                _SUCCESS_COLOR,
                stdout,
            )
        elif arguments.command == "update":
            updated = _update_profile(arguments, configuration_store, stdin, stdout)
            style = (
                _SUCCESS_COLOR if updated.startswith("Updated ") else _WARNING_COLOR
            )
            message = _style_first_line(updated, style, stdout)
        elif arguments.command == "rules":
            if arguments.drop:
                message = _style_first_line(
                    _drop_rules(arguments, configuration_store),
                    _SUCCESS_COLOR,
                    stdout,
                )
            else:
                message = _list_rules(arguments, configuration_store)
        elif arguments.command in {"exclude", "include"}:
            changed = _change_rules(
                arguments,
                configuration_store,
                include=arguments.command == "include",
            )
            style = (
                _WARNING_COLOR if changed.endswith("are unchanged.") else _SUCCESS_COLOR
            )
            message = _style_first_line(changed, style, stdout)
        elif arguments.command == "remove":
            message = _style_first_line(
                _remove(arguments, configuration_store),
                _SUCCESS_COLOR,
                stdout,
            )
        elif arguments.command == "root":
            message = _show_root(arguments, configuration_store)
        elif arguments.command == "cd":
            raise ConfigurationError(
                "cd needs the shell function\n"
                "  Run 'hlsync setup', then open a new terminal."
            )
        elif arguments.command == "setup":
            message = _style_first_line(_setup_shell(), _SUCCESS_COLOR, stdout)
        elif arguments.command == "profile":
            message = _show_profile(arguments, configuration_store)
        elif arguments.command == "profiles":
            message = _list_profiles(configuration_store)
        elif arguments.command == "list":
            message = (
                _list_remote(arguments, configuration_store, stderr, stdout)
                if arguments.remote
                else _list_local(arguments, configuration_store, stdout)
            )
        elif arguments.command == "diff":
            _diff(arguments, configuration_store, stderr, stdout)
            message = None
        elif arguments.command in {"push", "pull"}:
            message, succeeded = _transfer(
                arguments,
                configuration_store,
                stdin,
                stderr,
                stdout,
            )
            if not succeeded:
                exit_status = 1
        elif arguments.command == "help":
            message = _show_help(parser, arguments.topic, stdin, stdout)
        elif arguments.command == "version":
            message = __version__
        else:
            parser.error(f"unknown command: {arguments.command}")
            return 2
    except (
        ConfigurationError,
        RuleError,
        PatternOperandError,
        SelectionError,
        SnapshotError,
        TransportError,
        TransferError,
    ) as error:
        prefix = _style_line("hlsync: error:", _ERROR_COLOR, stderr)
        print(f"{prefix} {error}", file=stderr)
        return 1
    if message is not None:
        print(message, file=stdout)
    return exit_status


def main(argv: Sequence[str] | None = None) -> int:
    return run(argv)
