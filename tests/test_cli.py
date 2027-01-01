import io
import os
import re
import shutil
from pathlib import PurePosixPath

import pytest

from hlsync import __version__
from hlsync.cli import _effective_rules, run
from hlsync.config import DEFAULT_COMMON_RULES, CommonRuleStore, ConfigurationStore
from hlsync.rules import RuleSet, SyncRule
from hlsync.snapshot import TreeEntry, TreeSnapshot, snapshot_local
from hlsync.transport import PathOperationError


class TerminalInput(io.StringIO):
    def isatty(self) -> bool:
        return True


class TerminalOutput(io.StringIO):
    def isatty(self) -> bool:
        return True


def invoke(
    arguments,
    store,
    *,
    stdin="no\n",
    terminal_output=False,
    terminal_progress=False,
):
    input_stream = stdin if hasattr(stdin, "readline") else io.StringIO(stdin)
    stdout = TerminalOutput() if terminal_output else io.StringIO()
    stderr = TerminalOutput() if terminal_progress else io.StringIO()
    status = run(
        arguments,
        store=store,
        stdin=input_stream,
        stdout=stdout,
        stderr=stderr,
    )
    return status, stdout.getvalue(), stderr.getvalue()


def test_gitignore_baseline_and_persisted_profile_overrides(tmp_path, monkeypatch):
    root = tmp_path / "site"
    root.mkdir()
    (tmp_path / ".gitignore").write_text("visible.php\n")
    (root / ".gitignore").write_text(
        "*.log\n/root-only.php\nvendor/\n!vendor/keep.php\n"
    )
    (root / "vendor").mkdir()
    (root / "sub").mkdir()
    (root / "sub/.gitignore").write_text("!keep.log\n")
    for name in (
        "visible.php",
        "root-only.php",
        "error.log",
        "sub/root-only.php",
        "sub/keep.log",
        "sub/error.log",
        "vendor/keep.php",
        "vendor/other.php",
    ):
        (root / name).write_text("content")
    store = ConfigurationStore(tmp_path / "configs.json")
    assert (
        invoke(
            [
                "create",
                "prod",
                "--host",
                "ftp.example.com",
                "--remote-root",
                "/site",
                "--local-root",
                str(root),
            ],
            store,
        )[0]
        == 0
    )
    monkeypatch.chdir(root)

    def effective():
        return _effective_rules(store, store.load().profiles["prod"])

    rules = effective()
    snapshot = {
        e.path: e for e in snapshot_local(root, rules).entries
    }
    assert snapshot["error.log"].excluded
    assert snapshot["root-only.php"].excluded
    assert snapshot["sub/error.log"].excluded
    assert not snapshot["sub/keep.log"].excluded
    assert not snapshot["sub/root-only.php"].excluded
    assert not snapshot["visible.php"].excluded
    assert "vendor/keep.php" not in snapshot
    assert rules.excludes("vendor/keep.php")
    assert not rules.excludes("vendor", target="remote", is_directory=True)

    # Reversing a prior exclusion must not tidy away the required inclusion.
    for command in ("exclude", "include"):
        assert invoke([command, "error.log"], store)[0] == 0
    assert not effective().excludes("error.log")
    assert any(r.action == "include" for r in store.load().profiles["prod"].rules)
    assert invoke(["include", "vendor/keep.php"], store)[0] == 0
    snapshot = {
        e.path: e
        for e in snapshot_local(root, effective()).entries
    }
    assert not snapshot["vendor/keep.php"].excluded
    assert snapshot["vendor/other.php"].excluded
    status, output, error = invoke(["list", "-r", "-i"], store)
    assert status == 0, error
    assert "keep.php" in output and "other.php" not in output


def test_anywhere_rules_share_scoping_storage_and_overrides(tmp_path, monkeypatch):
    store = ConfigurationStore(tmp_path / "configs.json")
    root = tmp_path / "site"
    sub = root / "sub"
    sub.mkdir(parents=True)
    assert invoke([
        "create", "prod", "--host", "ftp.example.com", "--remote-root", "/site",
        "--local-root", str(root),
    ], store)[0] == 0
    monkeypatch.chdir(sub)
    assert invoke([
        "exclude", "--anywhere", "one.txt,two.txt,*.log",
    ], store)[0] == 0
    profile = store.load().profiles["prod"]
    assert [r.pattern for r in profile.rules] == [
        "sub/**/one.txt", "sub/**/two.txt", "sub/**/*.log",
    ]
    rules = _effective_rules(store, profile)
    assert rules.excludes("sub/one.txt")
    assert rules.excludes("sub/future/deep/one.txt")
    assert not rules.excludes("elsewhere/one.txt")
    assert invoke(["include", "--any", "one.txt"], store)[0] == 0
    assert not _effective_rules(store, store.load().profiles["prod"]).excludes(
        "sub/future/deep/one.txt"
    )
    assert invoke(["exclude", "-c", "--any", "cache/"], store)[0] == 0
    assert CommonRuleStore(tmp_path / "rules.json").load().rules[-1].pattern == (
        "**/cache/**"
    )
    assert invoke([
        "exclude", "--remote", "--any", "protected",
    ], store)[0] == 0
    remote_rule = store.load().profiles["prod"].rules[-1]
    assert remote_rule.target == "remote"
    assert remote_rule.pattern == "sub/**/protected"
    before = (tmp_path / "configs.json").read_text()
    with pytest.raises(SystemExit) as error:
        invoke(["exclude", "--any", "--shallow", "one.txt"], store)
    assert error.value.code == 2
    for arguments in (
        ["exclude", "--any", "/absolute"],
        ["exclude", "--any", "../outside"],
    ):
        assert invoke(arguments, store)[0] != 0
    assert (tmp_path / "configs.json").read_text() == before


def test_rule_operands_refuse_shell_expansion_and_keep_wildcards(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    root = tmp_path / "site"
    (root / "static" / "deep").mkdir(parents=True)
    assert invoke([
        "create", "prod", "--host", "ftp.example.com", "--remote-root", "/site",
        "--local-root", str(root),
    ], store)[0] == 0
    monkeypatch.chdir(root)
    before = (tmp_path / "configs.json").read_text()
    assert invoke(["include", "static/a.webp", "static/b.webp"], store) == (
        1,
        "",
        "hlsync: error: got multiple paths; quote wildcards or add -m\n",
    )
    assert (tmp_path / "configs.json").read_text() == before
    assert invoke(["include", "-m", "static/a.webp", "static/b.webp"], store)[0] == 0
    assert [rule.pattern for rule in store.load().profiles["prod"].rules] == [
        "static/a.webp", "static/b.webp",
    ]
    assert invoke(["rules", "-d", "1,2"], store)[0] == 0

    assert invoke(["exclude", "static/*.webp"], store)[0] == 0
    rules = _effective_rules(store, store.load().profiles["prod"])
    assert rules.excludes("static/a.webp")
    assert rules.excludes("static/deep/a.webp")
    assert not rules.excludes("other/a.webp")
    assert invoke(["include", "static", "--ext", "webp,.png"], store)[0] == 0
    assert [rule.pattern for rule in store.load().profiles["prod"].rules] == [
        "static/**/*.webp", "static/**/*.png",
    ]


def test_profile_lifecycle_uses_production_credentials_and_version(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    monkeypatch.chdir(tmp_path)

    add_status, add_stdout, add_stderr = invoke(
        [
            "create",
            "client-site",
            "--host",
            "ftp.example.com",
            "--remote-root",
            "/public_html/site",
            "--local-root",
            str(tmp_path),
        ],
        store,
    )
    version_status, version_stdout, version_stderr = invoke(["v"], store)

    assert (add_status, add_stdout, add_stderr) == (
        0,
        "Created FTPS profile 'client-site'.\n"
        f"Mapped '{tmp_path}' to folder '/public_html/site' on ftp.example.com.\n",
        "",
    )
    assert (version_status, version_stdout, version_stderr) == (
        0,
        f"{__version__}\n",
        "",
    )
    profile = store.load().profiles["client-site"]
    assert profile.host == "ftp.example.com"
    assert profile.remote_root == "/public_html/site"
    assert profile.local_root == str(tmp_path)
    assert profile.username_env == "PROD_FTPS_USERNAME"
    assert profile.password_env == "PROD_FTPS_PASSWORD"

    help_output = invoke(["help"], store)[1]
    assert "create              create an FTPS or SFTP profile" in help_output
    assert "add" not in help_output
    assert "--legend" in help_output
    assert (
        "inside a mapped profile; prefix a command with a profile only for a "
        "one-command override"
    ) in " ".join(help_output.split())
    assert "diff                preview file changes without modifying anything" in (
        help_output
    )
    assert "compare" not in help_output
    assert "list (ls)" not in help_output
    assert "tracked" not in help_output
    assert "lsl" not in help_output
    assert "list (lsr)" in help_output
    assert "explain" not in help_output
    assert "push                upload local changes to the remote profile" in (
        help_output
    )
    assert "root                print a profile's mapped local root" in help_output
    pull_help = (
        "pull                replace changed local files from the remote profile"
    )
    assert pull_help in help_output
    assert "usage: hlsync [PROFILE] diff" in invoke(["help", "d"], store)[1]
    assert "--color" not in invoke(["help", "list"], store)[1]
    diff_help = invoke(["help", "diff"], store)[1]
    assert "--color" not in diff_help
    assert "-a, --all" in diff_help
    assert "-p, --prune" in diff_help
    assert "--keep-remote" not in diff_help
    push_help = invoke(["help", "push"], store)[1]
    compact_push_help = " ".join(push_help.split())
    assert "-p, --prune" in push_help
    assert "Remote-only paths are kept unless -p is given" in compact_push_help
    assert "--force" in push_help
    assert "-y, --yes" in push_help
    assert "--dry" not in push_help
    assert "--keep-remote" not in push_help
    assert "With no PATH, push the current subtree recursively." in (
        compact_push_help
    )
    assert "Directory PATHs are also recursive; use -s" in compact_push_help
    assert "-s, --shallow" in push_help
    compact_list_help = " ".join(invoke(["help", "list"], store)[1].split())
    assert "With no PATH, list the current directory one level." in (
        compact_list_help
    )
    assert "A directory PATH is also shallow unless -r." in compact_list_help
    compact_diff_help = " ".join(diff_help.split())
    assert "With no PATH, preview the current subtree recursively." in (
        compact_diff_help
    )
    assert "Directory PATHs are also recursive; use -s" in compact_diff_help
    assert "-s, --shallow" in diff_help
    for command in ("diff", "push"):
        with pytest.raises(SystemExit):
            run([command, "-r", "-s"], store=store)
    assert "--pull to reverse direction" in compact_diff_help
    compact_pull_help = " ".join(invoke(["help", "pull"], store)[1].split())
    assert "usage: hlsync [PROFILE] pull PATH" in compact_pull_help
    assert "Pull requires a PATH." in compact_pull_help
    assert "A directory PATH is shallow unless -r" in compact_pull_help
    profile_help = invoke(["help", "profile"], store)[1]
    assert "--details" in profile_help
    assert "--info" not in profile_help
    rules_help = invoke(["help", "rules"], store)[1]
    assert "hlsync [PROFILE] rules" in rules_help
    assert "--exclude" not in rules_help
    exclude_help = invoke(["help", "exclude"], store)[1]
    assert "hlsync [PROFILE] exclude [--remote] [--anywhere | --shallow]" in (
        exclude_help
    )
    assert "hlsync [PROFILE] rules -d RULE_ID ..." in rules_help
    assert "include paths, overriding broader exclusions" in invoke(
        ["help"], store
    )[1]
    assert "--profile" not in rules_help
    assert "[{remove}] [rule_id]" not in rules_help
    assert "profile             show the current profile" in help_output
    assert "profiles            list configured profiles" in help_output
    assert "list (lsr)          list the current local or remote directory" in (
        help_output
    )
    list_help = invoke(["help", "list"], store)[1]
    assert "hlsync [PROFILE] lsr" in list_help
    update_help = invoke(["help", "update"], store)[1]
    assert "--protocol {ftps,sftp}" in update_help
    assert "--local-root PATH" in update_help
    assert invoke(["--legend"], store) == (
        0,
        "Diff legend:\n"
        "  +  l  local-only; upload\n"
        "  ~     present on both sides; update\n"
        "     r  remote-only; retain\n"
        "  -  r  remote-only; delete with --prune\n"
        "  l  local only\n"
        "  r  remote only\n"
        "     blank side column: present on both sides\n"
        "  ?  conflict; destination not older, or type mismatch\n"
        "  =  unchanged file\n"
        "  x  locally excluded; leave untouched unless -x\n"
        "  #  remotely excluded; leave untouched\n"
        "  /  directory\n"
        "  ▸  contents not inspected\n",
        "",
    )
    profile_selection_commands = (
        "rules",
        "list",
        "diff",
        "push",
        "pull",
    )
    for command in profile_selection_commands:
        assert "--profile" not in invoke(["help", command], store)[1]

    list_status, list_stdout, list_stderr = invoke(["profiles"], store)
    assert (list_status, list_stderr) == (0, "")
    assert list_stdout == "* client-site\n"
    profile_details = (
        0,
        "Profile 'client-site':\n"
        "  Protocol: FTPS\n"
        "  Host: ftp.example.com:21\n"
        "  Remote root: /public_html/site\n"
        f"  Local root: {tmp_path}\n"
        "  Username env: PROD_FTPS_USERNAME\n"
        "  Password env: PROD_FTPS_PASSWORD\n"
        "  Rules: 0\n",
        "",
    )
    assert invoke(["profile"], store) == (0, "client-site\n", "")
    assert invoke(["profile", "--details"], store) == profile_details
    assert invoke(["profile", "client-site"], store) == (
        0,
        "client-site\n",
        "",
    )
    assert invoke(["profile", "client-site", "--details"], store) == (
        profile_details
    )
    assert invoke(["client-site", "profile"], store) == (
        0,
        "client-site\n",
        "",
    )
    assert invoke(["client-site", "profile", "--details"], store) == (
        profile_details
    )
    assert invoke(["root", "client-site"], store) == (0, f"{tmp_path}\n", "")

    assert invoke(["remove", "client-site"], store) == (
        0,
        "Removed profile 'client-site'.\n",
        "",
    )
    assert invoke(["profiles"], store)[1] == "No profiles configured.\n"


def test_add_maps_the_current_directory_after_confirmation(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)

    result = invoke(
        [
            "create",
            "prod",
            "--host",
            "ftp.example.com",
            "--remote-root",
            "/public_html",
        ],
        store,
        stdin="\n",
    )

    assert result == (
        0,
        f"Map current directory '{workspace}' to folder '/public_html' "
        "on ftp.example.com? [Y/n] "
        "Created FTPS profile 'prod'.\n"
        f"Mapped '{workspace}' to folder '/public_html' on ftp.example.com.\n",
        "",
    )
    assert store.load().profiles["prod"].local_root == str(workspace)


def test_create_takes_the_host_from_the_environment_when_omitted(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.delenv("PROD_FTPS_HOST", raising=False)
    assert invoke(
        ["create", "prod", "-r", "/site", "--local-root", str(workspace)], store
    ) == (1, "", "hlsync: error: create requires --host or PROD_FTPS_HOST\n")
    assert not store.path.exists()

    monkeypatch.setenv("PROD_FTPS_HOST", "ftp.example.com")
    assert invoke(
        ["create", "prod", "-r", "/site", "--local-root", str(workspace)], store
    ) == (
        0,
        "Created FTPS profile 'prod' on ftp.example.com (from PROD_FTPS_HOST).\n"
        f"Mapped '{workspace}' to folder '/site' on ftp.example.com.\n",
        "",
    )
    other = tmp_path / "other"
    other.mkdir()
    assert invoke(
        [
            "create", "other", "--host", "ftp.other.example", "-r", "/other",
            "--local-root", str(other),
        ],
        store,
    )[1].startswith("Created FTPS profile 'other'.\n")
    profiles = store.load().profiles
    assert (profiles["prod"].host, profiles["other"].host) == (
        "ftp.example.com", "ftp.other.example",
    )


def test_create_defaults_the_remote_root_to_the_profile_name(tmp_path) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert invoke(
        [
            "create", "qubotu", "--host", "ftp.example.com",
            "--local-root", str(workspace),
        ],
        store,
    ) == (
        0,
        "Created FTPS profile 'qubotu'.\n"
        f"Mapped '{workspace}' to folder 'qubotu' on ftp.example.com.\n",
        "",
    )
    assert store.load().profiles["qubotu"].remote_root == "qubotu"


def test_add_prompts_for_another_local_root_when_current_is_declined(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    current = tmp_path / "current"
    selected = tmp_path / "selected"
    current.mkdir()
    selected.mkdir()
    monkeypatch.chdir(current)

    result = invoke(
        [
            "create",
            "prod",
            "--host",
            "ftp.example.com",
            "--remote-root",
            "/public_html",
        ],
        store,
        stdin=f"no\n{selected}\n",
    )

    assert result == (
        0,
        f"Map current directory '{current}' to folder '/public_html' "
        "on ftp.example.com? [Y/n] "
        "What local folder should be mapped instead? "
        "Created FTPS profile 'prod'.\n"
        f"Mapped '{selected}' to folder '/public_html' on ftp.example.com.\n",
        "",
    )
    assert store.load().profiles["prod"].local_root == str(selected)


def test_common_rules_seed_outside_profiles_and_allow_profile_overrides(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (workspace / ".DS_Store").write_text("metadata", encoding="utf-8")
    (workspace / "scratch.tmp").write_text("temporary", encoding="utf-8")

    assert invoke(
        [
            "create",
            "prod",
            "--host",
            "ftp.example.com",
            "--remote-root",
            "/public_html",
            "--local-root",
            str(workspace),
        ],
        store,
    )[0] == 0
    common_path = tmp_path / "rules.json"
    assert common_path.exists()
    assert CommonRuleStore(common_path).load().rules == DEFAULT_COMMON_RULES
    assert '"next_rule_id"' not in common_path.read_text(encoding="utf-8")

    monkeypatch.chdir(outside)
    exclusion_id = max(rule.id for rule in DEFAULT_COMMON_RULES) + 1
    inclusion_id = exclusion_id + 1
    assert invoke(
        ["exclude", "-c", "*.tmp"], store
    ) == (
        0,
        "Recorded common exclusion rules:\n"
        f"  c{exclusion_id}  exclude *.tmp (everywhere)\n",
        "",
    )
    assert invoke(
        ["include", "-c", "**/.DS_Store"], store
    ) == (
        0,
        "Recorded common inclusion rules:\n"
        f"  c{inclusion_id}  include .DS_Store (everywhere)\n",
        "",
    )

    monkeypatch.chdir(workspace)
    excluded = invoke(["list"], store)[1]
    assert "x .DS_Store\n" not in excluded
    assert "x scratch.tmp\n" in excluded
    assert invoke(["include", "*.tmp"], store)[0] == 0
    included = invoke(["list"], store)[1]
    assert "x .DS_Store\n" not in included
    assert "x scratch.tmp\n" not in included
    combined = invoke(["rules"], store)[1]
    _, common_section, profile_section, _ = combined.split("\n\n")
    assert common_section.startswith("Common rules (all profiles):\n")
    assert f"c{exclusion_id}  exclude *.tmp\n" in common_section
    assert profile_section == (
        "Profile rules ('prod' only):\n  Everywhere\n      1  include *.tmp"
    )
    assert combined.endswith(
        "Rules override .gitignore; profile rules override common rules; "
        "later matching rules win.\n"
    )
    invalid_common_id = invoke(["rules", "-c", "-d", "8"], store)
    assert invalid_common_id[0] == 1
    assert "rule id must be c-prefixed (for example c3)" in invalid_common_id[2]
    monkeypatch.chdir(outside)
    assert invoke(["rules", "-d", f"c{inclusion_id}"], store) == (
        0,
        "Common rules removed:\n"
        f"  c{inclusion_id}  include .DS_Store (everywhere)\n",
        "",
    )
    monkeypatch.chdir(workspace)
    assert "x .DS_Store\n" not in invoke(["list"], store)[1]
    assert not any(
        rule.pattern == "**/.DS_Store"
        for rule in CommonRuleStore(common_path).load().rules
    )
    assert invoke(
        ["exclude", "-c", "*.bak"], store
    ) == (
        0,
        "Recorded common exclusion rules:\n"
        f"  c{inclusion_id}  exclude *.bak (everywhere)\n",
        "",
    )


def test_drop_removes_several_ids_across_scopes_or_none(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (workspace / name).write_text(name, encoding="utf-8")
    invoke(
        [
            "create", "prod", "--host", "ftp.example.com",
            "--remote-root", "/public_html", "--local-root", str(workspace),
        ],
        store,
    )
    monkeypatch.chdir(workspace)
    assert invoke(["exclude", "a.txt,b.txt,c.txt"], store)[0] == 0
    common_store = CommonRuleStore(tmp_path / "rules.json")
    before = (store.load().profiles["prod"].rules, common_store.load().rules)

    unknown = invoke(["rules", "-d", "1", "c4", "99"], store)
    assert unknown[0] == 1
    assert "profile 'prod' has no rule with id 99" in unknown[2]
    assert (store.load().profiles["prod"].rules, common_store.load().rules) == before

    assert invoke(["rules", "3"], store) == (
        1, "", "hlsync: error: rule IDs need -d, as in 'hlsync rules -d 3'\n"
    )
    assert invoke(["rules", "-d", "3,c4", "1", "c4"], store) == (
        0,
        "Common rules removed:\n  c4  exclude .DS_Store (everywhere)\n"
        "Rules removed for profile 'prod':\n"
        "  1  exclude ./a.txt\n"
        "  3  exclude ./c.txt\n",
        "",
    )
    assert [rule.id for rule in store.load().profiles["prod"].rules] == [2]
    assert 4 not in {rule.id for rule in common_store.load().rules}


def test_rules_lists_the_gitignore_patterns_that_apply(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    repository = tmp_path / "repository"
    workspace = repository / "site"
    (repository / ".git").mkdir(parents=True)
    (workspace / "sub").mkdir(parents=True)
    (workspace / "ignored").mkdir()
    (repository / ".gitignore").write_text(
        "# build output\nsecret.html\n\nignored/\n", encoding="utf-8"
    )
    (workspace / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (workspace / "sub" / ".gitignore").write_text("draft.txt\n", encoding="utf-8")
    (workspace / "ignored" / ".gitignore").write_text("x\n", encoding="utf-8")
    invoke(
        [
            "create", "prod", "--host", "ftp.example.com",
            "--remote-root", "/public_html", "--local-root", str(workspace),
        ],
        store,
    )
    monkeypatch.chdir(workspace)

    listing = invoke(["rules"], store)[1]
    assert listing.split("\n\n")[0] == (
        ".gitignore patterns (lowest precedence):\n"
        "  ../.gitignore\n"
        "    secret.html\n"
        "    ignored/\n"
        "  .gitignore\n"
        "    *.log\n"
        "  sub/.gitignore\n"
        "    draft.txt"
    )


def test_cli_refuses_invalid_profile_mutations(tmp_path) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    arguments = [
        "create",
        "prod",
        "--host",
        "ftp.example.com",
        "--remote-root",
        "/public_html/site",
        "--local-root",
        str(tmp_path),
    ]
    assert invoke(arguments, store)[0] == 0

    duplicate_status, _, duplicate_error = invoke(arguments, store)
    missing_status, _, missing_error = invoke(["connect", "missing"], store)

    assert duplicate_status == 1 and "already exists" in duplicate_error
    assert missing_status == 1 and "does not exist" in missing_error
    with pytest.raises(SystemExit):
        run(["p"], store=store)

    selected = invoke(["prof"], store, stdin=TerminalInput("2\n"))
    assert selected == (
        0,
        "'prof' matches multiple commands:\n\n"
        "  1. profile\n"
        "  2. profiles\n"
        "\nChoose a command [1-2]:   prod\n",
        "",
    )


def test_add_supports_explicit_protocol_port_and_environment_names(tmp_path) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")

    status, _, _ = invoke(
        [
            "create",
            "staging",
            "--host",
            "staging.example.com",
            "--remote-root",
            "/clients/staging",
            "--protocol",
            "ftps",
            "--port",
            "2121",
            "--username-env",
            "SHARED_USER",
            "--password-env",
            "STAGING_SECRET",
            "--local-root",
            str(tmp_path),
        ],
        store,
    )

    assert status == 0
    profile = store.load().profiles["staging"]
    assert (profile.type, profile.port, profile.username_env, profile.password_env) == (
        "ftps",
        2121,
        "SHARED_USER",
        "STAGING_SECRET",
    )


def test_ordered_exclusion_commands_persist_reinclusion(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    invoke(
        [
            "create",
            "prod",
            "--host",
            "ftp.example.com",
            "--remote-root",
            "/public_html",
            "--local-root",
            str(workspace),
        ],
        store,
    )
    monkeypatch.chdir(workspace)
    ignored = workspace / "node_modules"
    docs = workspace / "docs"
    ignored.mkdir()
    docs.mkdir()
    package = ignored / "package"
    package.mkdir()
    (ignored / "drop.js").write_text("drop", encoding="utf-8")
    (ignored / "keep.js").write_text("keep", encoding="utf-8")
    (package / "nested.js").write_text("nested", encoding="utf-8")
    (workspace / "debug.log").write_text("debug", encoding="utf-8")
    (workspace / "composer.json").write_text("{}", encoding="utf-8")
    (workspace / "composer.lock").write_text("{}", encoding="utf-8")
    (docs / "note.txt").write_text("note", encoding="utf-8")

    exclude_result = invoke(
        [
            "exclude",
            "--shallow",
            ".git/, node_modules/,*.log,**/.cache/",
        ],
        store,
    )
    expanded_exclude_result = invoke(
        ["exclude", "composer.json,composer.lock"], store
    )
    include_result = invoke(["include", "node_modules/keep.js"], store)
    directory_include_result = invoke(
        ["include", "node_modules/package"], store
    )
    monkeypatch.chdir(docs)
    assert invoke(["exclude", "note.txt"], store)[0] == 0
    monkeypatch.chdir(workspace)

    assert exclude_result == (
        0,
        "Recorded exclusion rules for profile 'prod':\n"
        "  1  exclude .git/ (all contents)\n"
        "  2  exclude node_modules/ (all contents)\n"
        "  3  exclude ./*.log (this folder only)\n"
        "  4  exclude .cache/ (everywhere)\n",
        "",
    )
    assert include_result == (
        0,
        "Recorded inclusion rules for profile 'prod':\n"
        "  7  include ./node_modules/keep.js\n",
        "",
    )
    assert directory_include_result == (
        0,
        "Recorded inclusion rules for profile 'prod':\n"
        "  8  include node_modules/package/ (all contents)\n",
        "",
    )
    assert expanded_exclude_result == (
        0,
        "Recorded exclusion rules for profile 'prod':\n"
        "  5  exclude ./composer.json\n"
        "  6  exclude ./composer.lock\n",
        "",
    )
    profile = store.load().profiles["prod"]
    assert profile.local_root == str(workspace)
    assert profile.rules == (
        SyncRule(1, "exclude", ".git/**"),
        SyncRule(2, "exclude", "node_modules/**"),
        SyncRule(3, "exclude", "*.log"),
        SyncRule(4, "exclude", "**/.cache/**"),
        SyncRule(5, "exclude", "composer.json"),
        SyncRule(6, "exclude", "composer.lock"),
        SyncRule(7, "include", "node_modules/keep.js"),
        SyncRule(8, "include", "node_modules/package/**"),
        SyncRule(9, "exclude", "docs/note.txt"),
    )
    rules = RuleSet(profile.rules)
    assert rules.excludes(".git", is_directory=True)
    assert not rules.excludes("node_modules/package/index.js")
    assert not rules.excludes("node_modules/keep.js")
    assert not rules.excludes("node_modules/package/nested.js")
    assert rules.excludes("debug.log")
    assert not rules.excludes("src/debug.log")
    assert not rules.excludes("src/main.py")
    visited_local_directories = []
    snapshot = snapshot_local(
        workspace,
        rules,
        directory_progress=visited_local_directories.append,
    )
    assert [entry.path for entry in snapshot.entries if not entry.excluded] == [
        "docs",
        "node_modules/keep.js",
        "node_modules/package",
        "node_modules/package/nested.js",
    ]
    assert [path.as_posix() for path in visited_local_directories] == [
        ".",
        "docs",
        "node_modules",
        "node_modules/package",
    ]
    local_view = invoke(["list", "--recursive"], store)
    assert local_view[0] == 0 and local_view[2] == ""
    assert "    keep.js\n" in local_view[1]
    assert "x composer.json\n" in local_view[1]
    assert "x   note.txt\n" in local_view[1]
    directory_view = invoke(["list", "node_modules"], store)
    assert "  node_modules/\n" in directory_view[1]
    assert "x   drop.js\n" in directory_view[1]
    assert "    keep.js\n" in directory_view[1]
    assert "    package/\n" in directory_view[1]
    assert "nested.js" not in directory_view[1]
    assert "x node_modules/\n" not in directory_view[1]
    recursive_directory_view = invoke(
        ["list", "node_modules", "--recursive"], store
    )
    assert "      nested.js\n" in recursive_directory_view[1]
    rules_view = invoke(["rules"], store)
    assert rules_view[0] == 0
    profile_view = rules_view[1].split("\n\n")[2]
    assert profile_view.index("  ./\n") < profile_view.index("  .git/\n")
    assert profile_view.index("  .git/\n") < profile_view.index("  docs/\n")
    assert "     2  exclude all contents\n     7  include keep.js\n" in rules_view[1]
    assert rules_view[1].endswith(
        "Rules override .gitignore; profile rules override common rules; "
        "later matching rules win.\n"
    )
    list_stdout = invoke(["profiles"], store)[1]
    assert "* prod\n" in list_stdout
    assert invoke(["profile"], store) == (0, "prod\n", "")
    profile_stdout = invoke(["profile", "--details"], store)[1]
    assert f"  Local root: {workspace}\n" in profile_stdout
    assert "  Rules: 9\n" in profile_stdout
    assert invoke(["root"], store) == (0, f"{workspace}\n", "")
    assert invoke(["rules", "-d", "8"], store) == (
        0,
        "Rules removed for profile 'prod':\n"
        "  8  include node_modules/package/ (all contents)\n",
        "",
    )
    assert invoke(["include", "composer.json"], store) == (
        0,
        "Paths are included by the remaining policy for profile 'prod';\n"
        "removed the unnecessary rules:\n"
        "  5  exclude ./composer.json\n",
        "",
    )
    updated = store.load().profiles["prod"]
    assert 5 not in {rule.id for rule in updated.rules}
    assert not any(rule.pattern == "composer.json" for rule in updated.rules)
    assert "profile mapped to the current directory" not in profile_stdout

    (workspace / "root.env").write_text("ROOT=1", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    assert invoke(["prod", "exclude", "*.env"], store) == (
        0,
        "Recorded exclusion rules for profile 'prod':\n"
        "  10  exclude *.env (everywhere)\n",
        "",
    )


def test_current_profile_inference_drives_connect_and_tree_listings(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    source = workspace / "src"
    nested_source = source / "nested"
    ignored = workspace / "node_modules"
    outside = tmp_path / "outside"
    nested_source.mkdir(parents=True)
    ignored.mkdir()
    outside.mkdir()
    (workspace / "README.md").write_text("read me", encoding="utf-8")
    same = workspace / "same.txt"
    same.write_text("same", encoding="utf-8")
    (source / "main.py").write_text("print('hello')", encoding="utf-8")
    (source / ".env.example").write_text("KEY=value", encoding="utf-8")
    (source / "debug.log").write_text("ignored", encoding="utf-8")
    (nested_source / "child.py").write_text("child", encoding="utf-8")
    (ignored / "package.js").write_text("ignored", encoding="utf-8")
    (outside / "secret.txt").write_text("outside", encoding="utf-8")
    (workspace / "linked").symlink_to(outside, target_is_directory=True)
    invoke(
        [
            "create",
            "prod",
            "--host",
            "ftp.example.com",
            "--remote-root",
            "/public_html",
            "--local-root",
            str(workspace),
        ],
        store,
    )
    monkeypatch.chdir(workspace)
    assert invoke(
        ["exclude", "node_modules/,**/*.log"], store
    )[0] == 0
    expected_rules = RuleSet.layered(
        DEFAULT_COMMON_RULES,
        store.load().profiles["prod"].rules,
    ).rules

    operations = []
    listed_directories = []
    snapshot_traversal = []
    artifact_recovery_callbacks = []
    serve_orphan_directory = False
    serve_nested_directory = True

    class FakeTransport:
        reads_file_metadata_separately = False
        server_software = None
        missing_remote_root = False

        def __init__(self, profile) -> None:
            del profile

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def snapshot(
            self,
            rules,
            selector=None,
            *,
            starts=(PurePosixPath(),),
            traverse_excluded=False,
            artifact_recovery=None,
            directory_progress=None,
            directory_counts=None,
            file_progress=None,
        ):
            snapshot_traversal.append(traverse_excluded)
            artifact_recovery_callbacks.append(artifact_recovery)
            if directory_progress is not None:
                directory_progress(PurePosixPath())
            if directory_counts is not None:
                directory_counts(1, 1)
            assert rules.rules == expected_rules
            entries = []
            if serve_orphan_directory:
                assert selector is not None
                assert selector.matches("orphan-dir/child.txt")
                entries.extend(
                    (
                        TreeEntry("orphan-dir", "directory"),
                        TreeEntry(
                            "orphan-dir/child.txt",
                            "file",
                            size=5,
                            modified_ns=1_700_000_000_000_000_000,
                            timestamp_precision_ns=1_000_000_000,
                        ),
                    )
                )
            if selector is None or selector.matches("deployed.html"):
                entries.append(
                    TreeEntry(
                        "deployed.html",
                        "file",
                        size=8,
                        modified_ns=1_700_000_000_000_000_000,
                        timestamp_precision_ns=1_000_000_000,
                    )
                )
            if selector is None or selector.matches("same.txt"):
                same_stat = same.stat()
                entries.append(
                    TreeEntry(
                        "same.txt",
                        "file",
                        size=same_stat.st_size,
                        modified_ns=same_stat.st_mtime_ns,
                        timestamp_precision_ns=1,
                    )
                )
            if selector is None or selector.matches("src/debug.log"):
                entries.append(
                    TreeEntry(
                        "src/debug.log",
                        "file",
                        size=7,
                        modified_ns=1_700_000_000_000_000_000,
                        timestamp_precision_ns=1_000_000_000,
                        excluded=True,
                    )
                )
            return TreeSnapshot(tuple(entries))

        def list_directory(self, relative_directory, rules, **_):
            listed_directories.append(relative_directory.as_posix())
            assert rules.rules == expected_rules
            if relative_directory.as_posix() == "src":
                debug_stat = (source / "debug.log").stat()
                return TreeSnapshot(
                    (
                        *((TreeEntry("src/nested", "directory"),)
                          if serve_nested_directory else ()),
                        TreeEntry(
                            "src/debug.log",
                            "file",
                            size=debug_stat.st_size,
                            modified_ns=debug_stat.st_mtime_ns,
                            timestamp_precision_ns=1,
                            excluded=True,
                        ),
                    )
                )
            if relative_directory.as_posix() != ".":
                return TreeSnapshot()
            same_stat = same.stat()
            return TreeSnapshot(
                (
                    TreeEntry("archive", "directory"),
                    TreeEntry(
                        "deployed.html",
                        "file",
                        size=8,
                        modified_ns=1_700_000_000_000_000_000,
                        timestamp_precision_ns=1_000_000_000,
                    ),
                    TreeEntry(
                        "same.txt",
                        "file",
                        size=same_stat.st_size,
                        modified_ns=same_stat.st_mtime_ns,
                        timestamp_precision_ns=1,
                    ),
                    TreeEntry("src", "directory"),
                )
            )

        def make_directory(self, path):
            operations.append(("mkdir", path))

        def upload_file(
            self,
            source,
            path,
            *,
            size,
            modified_ns,
            replace,
            byte_progress=None,
        ):
            data = source.read()
            if byte_progress is not None:
                byte_progress(len(data))
            operations.append(("upload", path, data, size, replace))

        def download_file(self, path, destination):
            operations.append(("download", path))
            destination.write(b"remote")

        def delete_path(self, path, *, is_directory):
            operations.append(("delete", path, is_directory))

    monkeypatch.setattr("hlsync.cli.ExplicitFTPSTransport", FakeTransport)
    monkeypatch.chdir(source)

    assert invoke(["connect"], store) == (
        0,
        "Verified secure connectivity to profile 'prod'.\n",
        "",
    )
    FakeTransport.reads_file_metadata_separately = True
    FakeTransport.server_software = "vsFTPd"
    assert invoke(["connect"], store) == (
        0,
        "Verified secure connectivity to profile 'prod'.\n"
        "Your FTP server (vsFTPd) lists large folders slowly because it has "
        "no MLSD.\n"
        "  Consider a host running ProFTPD or Pure-FTPd, which list whole "
        "folders at once.\n",
        "",
    )
    FakeTransport.reads_file_metadata_separately = False
    local_listing = (
        0,
        "Local tree for profile 'prod':\n"
        "  nested/\n"
        "  .env.example\n"
        "x debug.log\n"
        "  main.py\n",
        "",
    )
    assert invoke(["list"], store) == local_listing
    assert invoke(["ls"], store) == local_listing
    assert invoke(["list", "*"], store) == (
        0,
        "Local tree for profile 'prod':\n"
        "  nested/\n"
        "    child.py\n"
        "  .env.example\n"
        "x debug.log\n"
        "  main.py\n",
        "",
    )
    monkeypatch.chdir(workspace)
    recursive_list = invoke(["list", "--recursive"], store)
    assert "x   package.js\n" in recursive_list[1]
    assert "    .env.example\n" in recursive_list[1]
    assert recursive_list[1].index("x node_modules/\n") < (
        recursive_list[1].index("  src/\n")
    )
    assert recursive_list[1].index("  src/\n") < (
        recursive_list[1].index("  README.md\n")
    )
    included_only_list = invoke(["list", "--recursive", "-i"], store)
    assert (
        "Options: recursive (-r); included paths only (-i).\n"
        in included_only_list[1]
    )
    assert "package.js" not in included_only_list[1]
    assert "    .env.example\n" in included_only_list[1]
    colored_list = invoke(["list", "--recursive"], store, terminal_output=True)
    assert "\033[90mx   debug.log\033[0m" in colored_list[1]
    assert "  \033[38;5;75msrc/\033[0m" in colored_list[1]
    assert "\033[90mx\033[0m \033[38;5;24mnode_modules/\033[0m" in (
        colored_list[1]
    )
    monkeypatch.chdir(source)
    push_comparison = invoke(["diff"], store)
    push_progress = (
        "Checking differences for profile 'prod'...\n"
        "Connecting securely over FTPS...\n"
        "Comparing local and remote folders...\n"
    )
    assert push_comparison[0] == 0 and push_comparison[2] == push_progress
    assert push_comparison[1].startswith("     src/\n")
    assert "+  l   main.py\n" in push_comparison[1]
    assert "       nested/" in push_comparison[1].splitlines()
    assert "+  l     child.py" in push_comparison[1].splitlines()
    serve_nested_directory = False
    local_only_directory = invoke(["diff", ".", "-s"], store)
    assert "   l   nested/ ▸\n" in local_only_directory[1]
    assert "child.py" not in local_only_directory[1]
    serve_nested_directory = True
    shallow_comparison = invoke(["diff", "-s"], store)
    assert "Options: shallow (-s).\n" in shallow_comparison[2]
    assert "       nested/ ▸" in shallow_comparison[1].splitlines()
    assert "child.py" not in shallow_comparison[1]
    assert "src/nested/child.py" not in push_comparison[1]
    assert "README.md" not in push_comparison[1]
    assert "deployed.html" not in push_comparison[1]
    assert "linked" not in push_comparison[1]
    assert "node_modules" not in push_comparison[1]
    assert "same.txt" not in push_comparison[1]
    assert "debug.log" not in push_comparison[1]
    assert push_comparison[1].endswith(
        "Not shown: 1 excluded\n  Use -a to show everything\n"
    )
    assert invoke(["diff", "."], store)[1].endswith(
        "Not shown: 1 excluded\n"
        "  Use -x to include local exclusions\n"
        "  Use -a to show everything\n"
    )
    shown_exclusions = invoke(["diff", "-a"], store)
    assert " x     debug.log\n" in shown_exclusions[1]
    assert "Not shown" not in shown_exclusions[1]
    # Pruning never deletes an excluded path.
    assert "debug.log" not in invoke(["diff", "-p"], store)[1]
    assert invoke(["prod", "diff", "same.txt"], store)[1] == (
        "  nothing to push\n"
    )

    recursive_comparison = invoke(["diff", "-r"], store)
    assert recursive_comparison[1] == push_comparison[1]
    assert "Options: recursive (-r).\n" in recursive_comparison[2]
    assert "Reading remote" not in "".join(recursive_comparison[1:])
    assert "+  l     child.py" in recursive_comparison[1].splitlines()
    assert recursive_comparison[1].index("nested/\n") < (
        recursive_comparison[1].index("+  l     child.py\n")
    )
    assert recursive_comparison[1].index("+  l     child.py\n") < (
        recursive_comparison[1].index("+  l   .env.example\n")
    )

    monkeypatch.chdir(workspace)
    pruned_comparison = invoke(["diff", "-p"], store, terminal_output=True)
    assert "Options: prune remote-only paths (-p).\n" in pruned_comparison[2]
    assert "\033[31m-\033[0m  \033[38;5;30mr\033[0m" in pruned_comparison[1]
    assert "\033[31mdeployed.html\033[0m\n" in pruned_comparison[1]
    assert "archive/ ▸" not in pruned_comparison[1]
    assert "\033[31m-\033[0m" in pruned_comparison[1]
    assert "node_modules/" not in pruned_comparison[1]
    assert "\033[38;5;75msrc/\033[0m" in pruned_comparison[1]
    assert "same.txt" not in pruned_comparison[1]
    kept_comparison = invoke(["diff"], store, terminal_output=True)
    assert "Options:" not in kept_comparison[2]
    assert "deployed.html" not in kept_comparison[1]
    assert (
        "  Use -p to preview deleting remote-only\n"
        "  Use -a to show everything\n"
    ) in (
        kept_comparison[1]
    )
    retained_line = (
        "   \033[38;5;30mr\033[0m "
        "\033[38;5;30mdeployed.html\033[0m\n"
    )
    assert retained_line in invoke(["diff", "-a"], store, terminal_output=True)[1]
    explicit_shallow = invoke(
        ["diff", ".", "--shallow", "-a"], store, terminal_output=True
    )
    assert "archive/ ▸" in explicit_shallow[1]
    assert "\033[38;5;30mr\033[0m" in explicit_shallow[1]
    monkeypatch.chdir(source)
    selected_comparison = invoke(["diff", "main.py"], store)
    assert selected_comparison[0] == 0
    assert "main.py" in selected_comparison[1]
    assert "README.md" not in selected_comparison[1]
    assert "deployed.html" not in selected_comparison[1]

    monkeypatch.chdir(workspace)
    directory_comparison = invoke(["diff", "src"], store)
    assert "= src/\n" not in directory_comparison[1]
    assert directory_comparison[1].startswith("     src/\n")
    assert "       nested/" in directory_comparison[1].splitlines()
    assert "+  l     child.py" in directory_comparison[1].splitlines()
    assert "src/nested/child.py" not in directory_comparison[1]
    recursive_directory_comparison = invoke(["diff", "src", "-r"], store)
    assert recursive_directory_comparison[1] == directory_comparison[1]
    assert "+  l     child.py\n" in recursive_directory_comparison[1]
    nested_directory_comparison = invoke(["diff", "src/nested"], store)
    assert nested_directory_comparison[1].startswith("     src/nested/\n")
    assert "+  l   child.py\n" in nested_directory_comparison[1]
    expanded_comparison = invoke(
        ["diff", "README.md,src/main.py", "src"], store
    )
    assert expanded_comparison[0] == 0
    assert "+  l README.md\n" in expanded_comparison[1]
    assert "+  l   main.py\n" in expanded_comparison[1]
    assert "src/ ▸\n" not in expanded_comparison[1]

    colored_comparison = invoke(
        ["diff", "**", "--all", "-p"], store, terminal_output=True
    )
    assert "Options: all entries (-a); prune remote-only paths (-p).\n" in (
        colored_comparison[2]
    )
    assert "\033[38;5;75msrc/\033[0m" in colored_comparison[1]
    assert (
        " \033[90mx\033[0m \033[38;5;51ml\033[0m "
        "\033[38;5;24mnode_modules/ ▸\033[0m"
    ) in colored_comparison[1]
    assert "\033[31m-\033[0m  \033[38;5;30mr\033[0m" in colored_comparison[1]
    assert " \033[90mx\033[0m     \033[90mdebug.log\033[0m" in colored_comparison[1]
    assert "=    same.txt" in colored_comparison[1]
    assert colored_comparison[1].index("node_modules/") < (
        colored_comparison[1].index("src/")
    )
    assert colored_comparison[1].index("src/") < (
        colored_comparison[1].index("README.md")
    )
    assert colored_comparison[1].index("child.py") < (
        colored_comparison[1].index("README.md")
    )
    with monkeypatch.context() as no_color:
        no_color.setenv("NO_COLOR", "1")
        uncolored_comparison = invoke(
            ["diff", "**", "--all", "-p"], store, terminal_output=True
        )
    assert "\033[" not in uncolored_comparison[1]
    assert re.sub(r"\x1b\[[0-9;]*m", "", colored_comparison[1]) == (
        uncolored_comparison[1]
    )

    paged = invoke(["diff", ".", "--recursive", "--paged"], store)
    assert (
        "Resume: hlsync diff . --recursive --paged --resume src\n"
        in paged[1]
    )
    resumed = invoke(
        ["diff", ".", "--recursive", "--paged", "--resume", "src"], store
    )
    assert "main.py" in resumed[1]
    assert "--resume src/nested" in resumed[1]
    shallow_page = invoke(["diff", "src", "node_modules", "-s", "--paged"], store)
    assert "--shallow --paged --resume src" in shallow_page[1]
    assert "child.py" not in shallow_page[1]
    monkeypatch.chdir(workspace)

    pull_comparison = invoke(
        ["diff", "--pull", "-r", "-a"], store, terminal_output=True
    )
    assert pull_comparison[0] == 0
    assert "\033[38;5;30mr\033[0m" in pull_comparison[1]
    assert "deployed.html" in pull_comparison[1]
    assert "\033[38;5;51ml\033[0m" in pull_comparison[1]
    assert "README.md" in pull_comparison[1]
    with pytest.raises(SystemExit):
        run(["diff", "--pull", "-p"], store=store)
    with pytest.raises(SystemExit):
        run(["pull", "-p"], store=store)
    with pytest.raises(SystemExit):
        run(["pull"], store=store)

    monkeypatch.chdir(source)
    recursive_push = invoke(["push", "-y"], store)
    assert recursive_push[0] == 0
    assert artifact_recovery_callbacks[-1] is not None
    assert all(operation[0] != "delete" for operation in operations)
    assert ("upload", "src/nested/child.py", b"child", 5, False) in operations
    operations.clear()
    pruned_push = invoke(["push", "-p", "-y"], store)
    assert pruned_push[0] == 0
    # Pruning keeps the excluded remote copy and counts it as skipped.
    assert "debug.log" not in pruned_push[2]
    assert pruned_push[1].endswith("Skipped: 1 excluded\n")
    operations.clear()
    explicit_recursive_push = invoke(["push", ".", "-y"], store)
    assert explicit_recursive_push[0] == 0
    assert ("upload", "src/nested/child.py", b"child", 5, False) in operations
    operations.clear()
    shallow_push = invoke(["push", "-s", "-y"], store)
    assert shallow_push[0] == 0
    assert "Options: shallow (-s)." in shallow_push[2]
    assert all("nested" not in operation[1] for operation in operations)
    operations.clear()

    monkeypatch.chdir(workspace)
    remote_listing = invoke(["list", "--remote"], store)
    assert remote_listing[0] == 0
    assert "Remote tree for profile 'prod':\n" in remote_listing[1]
    assert "Options: remote (--remote).\n" in remote_listing[1]
    assert "  deployed.html\n" in remote_listing[1]
    assert invoke(["lsr"], store)[1] == remote_listing[1]

    push_result = invoke(["push", "src", "-s", "-y"], store)
    assert push_result[0] == 0
    assert push_result[2].startswith("Preparing push for profile 'prod'...\n")
    assert "Comparing local and remote files...\n" in push_result[2]
    pushed = push_result[2].split("Pushing changes...\n", 1)[1].splitlines()
    # The folder is created first; the files finish in either order.
    assert pushed[0] == "  + src/"
    assert sorted(pushed[1:]) == ["  + src/.env.example", "  + src/main.py"]
    assert push_result[1] == (
        "Push complete: 3 changes over 2 connections.\n"
        "Skipped: 1 excluded\n"
        "  Use -x to include local exclusions\n"
    )
    assert operations[0] == ("mkdir", "src")
    assert sorted(operations[1:]) == [
        ("upload", "src/.env.example", b"KEY=value", 9, False),
        ("upload", "src/main.py", b"print('hello')", 14, False),
    ]
    operations.clear()
    colored_push = invoke(
        ["push", "src", "--shallow", "-y"],
        store,
        terminal_progress=True,
    )
    assert "\033[38;5;82m+ src/main.py\033[0m\n" in colored_push[2]
    assert "Uploading: 2 files · 23 B." in colored_push[2]
    assert "1/1 discovered directories read" in colored_push[2]
    assert "Read 1/1 directories." in colored_push[2]
    assert "0/2 installed" in colored_push[2]
    assert "2/2 installed · 23 B/23 B sent" in colored_push[2]
    assert "\r" not in push_result[2]
    unchanged_push = invoke(["push", "same.txt"], store)
    assert "Pushing changes..." not in unchanged_push[2]
    assert unchanged_push[1] == (
        "  Nothing to push; 1 file is up to date in this scope.\n"
    )
    operations.clear()
    serve_orphan_directory = True
    deleted_directory = invoke(["push", "orphan-dir", "-p", "-y"], store)
    serve_orphan_directory = False
    assert deleted_directory[0] == 0
    assert operations == [
        ("delete", "orphan-dir/child.txt", False),
        ("delete", "orphan-dir", True),
    ]
    operations.clear()
    # Naming an excluded file and pruning still leaves both copies alone.
    pruned_exclusion = invoke(["push", "src/debug.log", "-r", "-p"], store)
    assert pruned_exclusion[0] == 0
    assert (
        "Options: recursive (-r); prune remote-only paths (-p).\n"
        in pruned_exclusion[2]
    )
    assert snapshot_traversal[-1] is False
    assert operations == []
    assert pruned_exclusion[1] == (
        "  Nothing to push.\n"
        "Skipped: 1 excluded\n"
        "  Use -x to include local exclusions\n"
    )
    retained_push = invoke(["push", "deployed.html"], store)
    assert "Pushing changes..." not in retained_push[2]
    assert retained_push[1] == (
        "  Nothing to push.\n"
        "Skipped: 1 remote-only\n"
        "  Use -p to delete remote-only\n"
    )
    pull_result = invoke(["pull", "deployed.html"], store)
    assert pull_result[0] == 0
    assert pull_result[2].startswith("Preparing pull for profile 'prod'...\n")
    assert "Comparing local and remote files...\n" in pull_result[2]
    assert "Pulling changes..." not in pull_result[2]
    assert pull_result[1] == (
        "  Nothing to pull.\n"
        "Remote-only paths not restored:\n"
        "  deployed.html\n"
    )

    monkeypatch.chdir(outside)
    assert invoke(["root", "prod"], store) == (0, f"{workspace}\n", "")
    assert invoke(["profile"], store) == (
        0,
        "No active profile. Use hlsync PROFILE COMMAND.\n",
        "",
    )
    outside_status, _, outside_error = invoke(["list"], store)
    assert outside_status == 1
    assert outside_error == (
        "hlsync: error: current directory is not inside a mapped profile\n"
        "  Prefix the command with a profile: hlsync PROFILE COMMAND\n"
    )
    prefixed_list = invoke(["prod", "list"], store)
    assert prefixed_list[0] == 0
    assert "  README.md\n" in prefixed_list[1]
    assert "secret.txt" not in prefixed_list[1]
    prefixed_diff = invoke(["prod", "diff", "src"], store)
    assert prefixed_diff[0] == 0
    assert prefixed_diff[1].startswith("     src/\n")
    assert "+  l   main.py\n" in prefixed_diff[1]
    prefixed_page = invoke(["prod", "diff", ".", "-r", "--paged"], store)
    assert (
        "Resume: hlsync prod diff . --recursive --paged --resume src\n"
        in prefixed_page[1]
    )


@pytest.mark.parametrize("exclusion_source", ["rule", "gitignore", "parent-gitignore"])
def test_recursive_diff_prunes_locally_excluded_remote_only_directory(
    tmp_path, monkeypatch, exclusion_source
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert invoke(
        [
            "create", "prod", "--host", "unreachable.example",
            "--remote-root", "/public_html", "--local-root", str(workspace),
        ],
        store,
    )[0] == 0
    monkeypatch.chdir(workspace)
    if exclusion_source == "rule":
        assert invoke(["exclude", "cache/**"], store)[0] == 0
    elif exclusion_source == "gitignore":
        (workspace / ".gitignore").write_text("cache/\n")
    else:
        (tmp_path / ".git").mkdir()
        (tmp_path / ".gitignore").write_text("/workspace/cache/\n")

    listed = []

    class RemoteOnlyTransport:
        reads_file_metadata_separately = False
        server_software = None
        missing_remote_root = False

        def __init__(self, profile):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def list_directory(self, relative_directory, rules, **_):
            directory = relative_directory.as_posix()
            listed.append(directory)
            if directory == ".":
                return TreeSnapshot((TreeEntry(
                    "cache", "directory",
                    excluded=rules.excludes("cache", is_directory=True),
                ),))
            assert directory == "cache"
            return TreeSnapshot((TreeEntry(
                "cache/keep.txt", "file", size=1, modified_ns=0,
                timestamp_precision_ns=1,
                excluded=rules.excludes("cache/keep.txt"),
            ),))

    monkeypatch.setattr("hlsync.cli.ExplicitFTPSTransport", RemoteOnlyTransport)

    status, output, error = invoke(["diff", "-r", "-a"], store)
    assert status == 0, error
    assert listed == ["."]
    assert " x r cache/ ▸\n" in output
    assert "keep.txt" not in output

    # An explicit descendant inclusion must still allow traversal.
    assert invoke(["include", "cache/keep.txt"], store)[0] == 0
    listed.clear()
    status, output, error = invoke(["diff", "-r", "-p", "-a"], store)
    assert status == 0, error
    assert listed == [".", "cache"]
    assert " x r cache/\n" in output
    assert "-  r   keep.txt\n" in output


class _ListingTransport:
    reads_file_metadata_separately = False
    server_software = None
    missing_remote_root = False
    remote: dict = {}
    listed: list = []

    def __init__(self, profile):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def list_directory(self, relative_directory, rules, **_):
        directory = relative_directory.as_posix()
        self.listed.append(directory)
        return TreeSnapshot(tuple(
            TreeEntry(
                path, "directory", excluded=rules.excludes(path, is_directory=True),
            ) if kind == "directory" else TreeEntry(
                path, "file", size=1, modified_ns=0, timestamp_precision_ns=1,
                excluded=rules.excludes(path),
            )
            for path, kind in self.remote[directory].items()
        ))


@pytest.mark.parametrize("exclusion_source", ["rule", "gitignore", "parent-gitignore"])
def test_include_excluded_diffs_excluded_paths_as_included(
    tmp_path, monkeypatch, exclusion_source
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    (workspace / "cache/sub").mkdir(parents=True)
    for name in ("cache/a.txt", "cache/sub/b.txt", "cache/sub/.DS_Store"):
        (workspace / name).write_text("local")
    assert invoke(
        [
            "create", "prod", "--host", "unreachable.example",
            "--remote-root", "/public_html", "--local-root", str(workspace),
        ],
        store,
    )[0] == 0
    monkeypatch.chdir(workspace)
    if exclusion_source == "rule":
        assert invoke(["exclude", "cache/**"], store)[0] == 0
    elif exclusion_source == "gitignore":
        (workspace / ".gitignore").write_text("cache/\n")
    else:
        (tmp_path / ".git").mkdir()
        (tmp_path / ".gitignore").write_text("/workspace/cache/\n")
    monkeypatch.setattr(_ListingTransport, "listed", [])
    monkeypatch.setattr(_ListingTransport, "remote", {
        "cache": {"cache/a.txt": "file", "cache/sub": "directory"},
        "cache/sub": {"cache/sub/b.txt": "file"},
    })
    monkeypatch.setattr("hlsync.cli.ExplicitFTPSTransport", _ListingTransport)

    status, output, error = invoke(["diff", "cache"], store)
    assert status == 0, error
    assert _ListingTransport.listed == ["cache"]
    assert output.startswith("  nothing to push\nNot shown: ")

    _ListingTransport.listed.clear()
    status, output, error = invoke(["diff", "-x", "cache"], store)
    assert status == 0, error
    assert _ListingTransport.listed == ["cache", "cache/sub"]
    assert output == (
        "     cache/\n"
        "       sub/\n"
        "+  l     .DS_Store\n"
        "~        b.txt\n"
        "~      a.txt\n"
    )
    assert error.startswith(
        "Checking differences for profile 'prod'...\n"
        "Options: include excluded paths (-x).\n"
    )

    assert invoke(["diff", "-x", "cache", "--paged"], store)[1].endswith(
        "Resume: hlsync diff cache --include-excluded --paged --resume cache/sub\n"
    )


def test_prune_deletes_excluded_paths_only_with_include_excluded(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env").write_text("secret")
    assert invoke(
        [
            "create", "prod", "--host", "unreachable.example",
            "--remote-root", "/public_html", "--local-root", str(workspace),
        ],
        store,
    )[0] == 0
    monkeypatch.chdir(workspace)
    assert invoke(["exclude", ".env"], store)[0] == 0
    monkeypatch.setattr(_ListingTransport, "listed", [])
    assert invoke(["exclude", "*.log"], store)[0] == 0
    monkeypatch.setattr(
        _ListingTransport, "remote", {".": {".env": "file", "old.log": "file"}}
    )
    monkeypatch.setattr("hlsync.cli.ExplicitFTPSTransport", _ListingTransport)

    assert invoke(["diff", "-p", ".env", "old.log"], store)[1] == (
        "  nothing to push\n"
        "Not shown: 2 excluded\n"
        "  Use -x to include local exclusions\n"
        "  Use -a to show everything\n"
    )
    # -x compares them as included: the local copy updates, the remote-only
    # copy is pruned.
    assert invoke(["diff", "-p", "-x", ".env", "old.log"], store)[1] == (
        "~    .env\n"
        "-  r old.log\n"
    )


def test_remote_rules_are_declarative_sync_boundaries(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    protected = workspace / "future-dir"
    protected.mkdir(parents=True)
    (protected / "local.txt").write_text("local", encoding="utf-8")
    invoke(
        [
            "create",
            "prod",
            "--host",
            "unreachable.example",
            "--remote-root",
            "/public_html",
            "--local-root",
            str(workspace),
        ],
        store,
    )
    monkeypatch.chdir(workspace)

    recorded = invoke(["exclude", "--remote", "future-dir"], store)
    assert recorded == (
        0,
        "Recorded remote exclusion rules for profile 'prod':\n"
        "  1  exclude ./future-dir\n",
        "",
    )
    assert store.load().profiles["prod"].rules == (
        SyncRule(1, "exclude", "future-dir", "remote"),
    )
    rules_view = invoke(["rules"], store)[1]
    assert "  Remote paths:\n    ./\n       1  exclude future-dir\n" in rules_view

    listed = []
    operations = []

    class ProtectedTransport:
        reads_file_metadata_separately = False
        server_software = None
        missing_remote_root = False

        def __init__(self, profile) -> None:
            del profile

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def list_directory(self, relative_directory, rules, **_):
            listed.append(relative_directory.as_posix())
            assert relative_directory.as_posix() == "."
            assert rules.excludes("future-dir", target="remote", is_directory=True)
            return TreeSnapshot(
                (
                    TreeEntry(
                        "future-dir",
                        "directory",
                        remote_excluded=True,
                    ),
                )
            )

        def snapshot(self, rules, selector=None, **_):
            assert rules.excludes("future-dir", target="remote", is_directory=True)
            assert selector is None or selector.matches("future-dir")
            return TreeSnapshot(
                (
                    TreeEntry(
                        "future-dir",
                        "directory",
                        remote_excluded=True,
                    ),
                )
            )

        def make_directory(self, path):
            operations.append(("mkdir", path))

        def upload_file(self, source, path, **_):
            operations.append(("upload", path, source.read()))

        def delete_path(self, path, *, is_directory):
            operations.append(("delete", path, is_directory))

    monkeypatch.setattr("hlsync.cli.ExplicitFTPSTransport", ProtectedTransport)

    comparison = invoke(["diff", "-r", "-a"], store)
    assert comparison[0] == 0
    assert comparison[1] == " #   future-dir/ ▸\n"
    assert listed == ["."]
    assert invoke(["diff"], store)[1] == (
        "  nothing to push\n"
        "Not shown: 1 remote-excluded\n"
        "  Use -a to show everything\n"
    )
    listed.clear()

    remote_listing = invoke(["lsr"], store)
    assert remote_listing[0] == 0
    assert "# future-dir/\n" in remote_listing[1]
    colored_boundary = invoke(
        ["diff", "-r", "-a"], store, terminal_output=True
    )[1]
    assert " \033[90m#\033[0m   " in colored_boundary
    assert "\033[38;5;24mfuture-dir/ ▸\033[0m" in colored_boundary
    colored_remote_listing = invoke(["lsr"], store, terminal_output=True)[1]
    assert "\033[38;5;24mfuture-dir/\033[0m" in colored_remote_listing

    pushed = invoke(["push"], store)
    assert pushed[0] == 0
    assert operations == []
    assert "Nothing to push" in pushed[1]

    protected_prune = invoke(["push", "-p"], store)
    assert protected_prune[0] == 0
    assert operations == []

    included = invoke(["include", "--remote", "future-dir/"], store)
    assert included[0] == 0
    assert store.load().profiles["prod"].rules == ()


def test_update_confirms_root_changes_and_rejects_overlapping_local_roots(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    root = tmp_path / "root"
    child = root / "child"
    separate = tmp_path / "separate"
    staging_root = tmp_path / "staging"
    child.mkdir(parents=True)
    separate.mkdir()
    staging_root.mkdir()
    for name, local_root in (("prod", root), ("staging", staging_root)):
        invoke(
            [
                "create",
                name,
                "--host",
                "ftp.example.com",
                "--remote-root",
                f"/{name}",
                "--local-root",
                str(local_root),
            ],
            store,
        )

    monkeypatch.chdir(root)
    assert invoke(["exclude", "*.log"], store)[0] == 0
    monkeypatch.chdir(child)
    overlap_status, _, overlap_error = invoke(
        ["update", "staging", "--local-root", "."], store, stdin="yes\n"
    )
    monkeypatch.chdir(separate)
    declined = invoke(["prod", "update", "--local-root", "."], store)
    remapped = invoke(
        ["update", "prod", "--local-root", ".", "-r", "/production"],
        store,
        stdin="yes\n",
    )

    assert overlap_status == 1
    assert "overlaps profile 'prod'" in overlap_error
    assert str(root) in overlap_error and str(child) in overlap_error
    assert declined == (
        0,
        "Update profile 'prod'?\n"
        f"  Local root: {root} → {separate}\n"
        "Continue? [y/N] Kept profile 'prod' unchanged.\n",
        "",
    )
    assert remapped == (
        0,
        "Update profile 'prod'?\n"
        "  Remote root: /prod → /production\n"
        f"  Local root: {root} → {separate}\n"
        "Continue? [y/N] Updated profile 'prod':\n"
        "  Remote root: /prod → /production\n"
        f"  Local root: {root} → {separate}\n",
        "",
    )
    remapped_profile = store.load().profiles["prod"]
    assert remapped_profile.local_root == str(separate)
    assert remapped_profile.remote_root == "/production"
    assert remapped_profile.rules == (SyncRule(1, "exclude", "**/*.log"),)
    assert store.load().profiles["staging"].local_root == str(staging_root)
    assert invoke(["update", "prod"], store)[2] == (
        "hlsync: error: update needs a setting to change "
        "(such as --protocol sftp or --local-root .)\n"
        "  See 'hlsync help update'.\n"
    )


def test_update_to_another_protocol_moves_only_default_settings(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PROD_FTPS_HOST", "ftp.example.com")
    monkeypatch.setenv("PROD_SFTP_HOST", "vm.example.com")
    invoke(
        ["create", "prod", "-r", "site", "--username-env", "SITE_USER",
         "--local-root", "."],
        store,
    )
    assert invoke(["exclude", "*.log"], store)[0] == 0

    updated = invoke(["update", "--protocol", "sftp"], store, stdin="y\n")

    assert updated == (
        0,
        "Update profile 'prod'?\n"
        "  Protocol: FTPS → SFTP\n"
        "  Host: ftp.example.com → vm.example.com (from PROD_SFTP_HOST)\n"
        "  Port: 21 → 22\n"
        "  Password variable: PROD_FTPS_PASSWORD → PROD_SFTP_PASSWORD\n"
        "Continue? [y/N] Updated profile 'prod':\n"
        "  Protocol: FTPS → SFTP\n"
        "  Host: ftp.example.com → vm.example.com (from PROD_SFTP_HOST)\n"
        "  Port: 21 → 22\n"
        "  Password variable: PROD_FTPS_PASSWORD → PROD_SFTP_PASSWORD\n",
        "",
    )
    profile = store.load().profiles["prod"]
    assert (profile.username_env, profile.remote_root) == ("SITE_USER", "site")
    assert profile.rules == (SyncRule(1, "exclude", "**/*.log"),)


def test_push_stops_at_the_first_failure_and_counts_what_did_not_start(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    blocked = workspace / "blocked"
    blocked.mkdir(parents=True)
    (blocked / "child.txt").write_text("blocked", encoding="utf-8")
    (workspace / "good.txt").write_text("good", encoding="utf-8")
    monkeypatch.chdir(workspace)
    invoke(
        [
            "create",
            "prod",
            "--host",
            "ftp.example.com",
            "--remote-root",
            "/public_html",
        ],
        store,
        stdin="yes\n",
    )

    uploads = []

    class PartiallyWritableTransport:
        reads_file_metadata_separately = False
        server_software = None
        missing_remote_root = False

        def __init__(self, profile):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def snapshot(
            self,
            rules,
            selector=None,
            *,
            starts=(PurePosixPath(),),
            traverse_excluded=False,
            artifact_recovery=None,
            directory_progress=None,
            directory_counts=None,
            file_progress=None,
        ):
            del traverse_excluded, artifact_recovery
            if directory_progress is not None:
                directory_progress(PurePosixPath())
            if directory_counts is not None:
                directory_counts(1, 1)
            return TreeSnapshot()

        def make_directory(self, path):
            if path == "blocked":
                raise PathOperationError("550 Permission denied")

        def upload_file(
            self,
            source,
            path,
            *,
            size,
            modified_ns,
            replace,
            byte_progress=None,
        ):
            uploads.append((path, source.read()))

        def delete_path(self, path, *, is_directory):
            raise AssertionError("pruning was not requested")

    monkeypatch.setattr("hlsync.cli.ExplicitFTPSTransport", PartiallyWritableTransport)
    result = invoke(["push", "-r", "-y"], store)

    assert result[0] == 1
    assert uploads == []
    assert result[1] == (
        "Push stopped after a failure for profile 'prod': "
        "0 completed, 1 failed, 2 not started.\n"
    )
    assert result[2].endswith("  failed  blocked: 550 Permission denied\n")


def test_commands_handle_removed_working_directory(tmp_path, monkeypatch) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    other = tmp_path / "other"
    ephemeral = tmp_path / "dist"
    workspace.mkdir()
    other.mkdir()
    ephemeral.mkdir()
    (workspace / "index.html").write_text("hi", encoding="utf-8")

    assert (
        invoke(
            [
                "create",
                "prod",
                "--host",
                "ftp.example.com",
                "--remote-root",
                "/public_html",
                "--local-root",
                str(workspace),
            ],
            store,
        )[0]
        == 0
    )

    monkeypatch.chdir(ephemeral)
    ephemeral.rmdir()

    assert invoke(["profiles"], store) == (0, "  prod\n", "")
    assert invoke(["profile"], store) == (
        0,
        "No active profile. Use hlsync PROFILE COMMAND.\n",
        "",
    )
    assert invoke(["profile", "prod"], store) == (0, "prod\n", "")
    assert invoke(["root", "prod"], store) == (0, f"{workspace}\n", "")

    prefixed_list = invoke(["prod", "list"], store)
    assert prefixed_list[0] == 0
    assert "  index.html\n" in prefixed_list[1]

    implicit_list = invoke(["list"], store)
    assert implicit_list[0] == 1
    assert "current directory no longer exists" in implicit_list[2]
    assert "hlsync PROFILE COMMAND" in implicit_list[2]

    implicit_create = invoke(["create", "other", "--host", "ftp.example.com"], store)
    assert implicit_create[0] == 1
    assert "current directory no longer exists" in implicit_create[2]
    assert "--local-root" in implicit_create[2]

    explicit_create = invoke(
        [
            "create",
            "other",
            "--host",
            "ftp.example.com",
            "--local-root",
            str(other),
        ],
        store,
    )
    assert explicit_create[0] == 0

    shutil.rmtree(workspace)
    missing_root = invoke(["prod", "list"], store)
    assert missing_root[0] == 1
    assert "local root is not an accessible directory" in missing_root[2]


def test_push_previews_and_confirms_unless_yes_is_given(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "index.html").write_text("hello", encoding="utf-8")
    (workspace / "conflict.html").write_text("old local", encoding="utf-8")
    os.utime(workspace / "conflict.html", (1_600_000_000, 1_600_000_000))
    monkeypatch.chdir(workspace)
    assert (
        invoke(
            [
                "create",
                "prod",
                "--host",
                "ftp.example.com",
                "--remote-root",
                "/public_html",
                "--local-root",
                str(workspace),
            ],
            store,
        )[0]
        == 0
    )

    operations: list[tuple] = []
    remote_entries: list[TreeEntry] = [
        TreeEntry(
            "old.html",
            "file",
            size=3,
            modified_ns=1_600_000_000_000_000_000,
            timestamp_precision_ns=1_000_000_000,
        )
    ]
    missing_root = True

    class RecordingTransport:
        reads_file_metadata_separately = False
        server_software = None
        remote_root = "/public_html"

        def __init__(self, profile):
            del profile
            self.missing_remote_root = missing_root

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def create_remote_root(self):
            operations.append(("create_root", self.remote_root))
            self.missing_remote_root = False

        def snapshot(
            self,
            rules,
            selector=None,
            *,
            starts=(PurePosixPath(),),
            traverse_excluded=False,
            artifact_recovery=None,
            directory_progress=None,
            directory_counts=None,
            file_progress=None,
        ):
            del rules, starts, traverse_excluded, artifact_recovery, file_progress
            if directory_progress is not None:
                directory_progress(PurePosixPath())
            if directory_counts is not None:
                directory_counts(1, 1)
            entries = tuple(
                entry
                for entry in remote_entries
                if selector is None or selector.matches(entry.path)
            )
            return TreeSnapshot(entries)

        def make_directory(self, path):
            operations.append(("mkdir", path))

        def upload_file(
            self,
            source,
            path,
            *,
            size,
            modified_ns,
            replace,
            byte_progress=None,
        ):
            del size, modified_ns, replace, byte_progress
            operations.append(("upload", path, source.read()))

        def delete_path(self, path, *, is_directory):
            operations.append(("delete", path, is_directory))

    monkeypatch.setattr("hlsync.cli.ExplicitFTPSTransport", RecordingTransport)

    # Default Enter declines without creating the missing remote root or uploading.
    cancelled = invoke(["push", "index.html"], store, stdin="\n")
    assert cancelled[0] == 0
    assert cancelled[1] == "Push cancelled.\n"
    assert "Planned changes:\n  + index.html\n" in cancelled[2]
    assert "Planned uploads: 1 file · 5 B.\n" in cancelled[2]
    assert "Push 1 change to 'prod'? [y/N] " in cancelled[2]
    assert "\033[1;36m" not in cancelled[2]
    assert operations == []

    # Interactive terminal highlights the prompt question and status outcomes;
    # NO_COLOR suppresses them.
    monkeypatch.delenv("NO_COLOR", raising=False)
    colored_prompt = invoke(
        ["push", "index.html"],
        store,
        stdin="n\n",
        terminal_output=True,
        terminal_progress=True,
    )
    assert colored_prompt[0] == 0
    assert "\033[1;36mPush 1 change to 'prod'? [y/N] \033[0m" in colored_prompt[2]
    assert colored_prompt[1] == "\033[1;33mPush cancelled.\033[0m\n"
    colored_complete = invoke(
        ["push", "index.html", "-y"], store, terminal_output=True
    )
    assert colored_complete[0] == 0
    assert (
        colored_complete[1]
        == "\033[1;32mPush complete: 1 change over 1 connection.\033[0m\n"
    )
    operations.clear()
    monkeypatch.setenv("NO_COLOR", "1")
    plain_prompt = invoke(
        ["push", "index.html"],
        store,
        stdin="n\n",
        terminal_output=True,
        terminal_progress=True,
    )
    assert plain_prompt[0] == 0
    assert "\033[1;36m" not in plain_prompt[2]
    assert plain_prompt[1] == "Push cancelled.\n"
    monkeypatch.delenv("NO_COLOR", raising=False)

    # EOF without -y fails safely and points to -y/--yes.
    eof = invoke(["push", "index.html"], store, stdin="")
    assert eof[0] == 1
    assert "-y/--yes" in eof[2]
    assert operations == []

    # Answering 'y' creates the root and uploads on the same run.
    confirmed = invoke(["push", "index.html"], store, stdin="y\n")
    assert confirmed[0] == 0
    assert "Push 1 change to 'prod'? [y/N] " in confirmed[2]
    assert confirmed[1] == "Push complete: 1 change over 1 connection.\n"
    assert operations == [
        ("create_root", "/public_html"),
        ("upload", "index.html", b"hello"),
    ]
    operations.clear()

    # --yes skips the preview and prompt altogether.
    missing_root = False
    forced_yes = invoke(["push", "index.html", "--yes"], store, stdin="")
    assert forced_yes[0] == 0
    assert "Planned changes:" not in forced_yes[2]
    assert "[y/N]" not in forced_yes[2]
    assert operations == [("upload", "index.html", b"hello")]
    operations.clear()

    # Conflicts fail before prompting, even when another file would upload.
    remote_entries.append(
        TreeEntry(
            "conflict.html",
            "file",
            size=9,
            modified_ns=1_700_000_000_000_000_000,
            timestamp_precision_ns=1_000_000_000,
        )
    )
    conflict = invoke(["push"], store, stdin="y\n")
    assert conflict[0] == 1
    assert "conflict.html" in conflict[2]
    assert "[y/N]" not in conflict[2]
    assert operations == []

    # Nothing to push never prompts, even on EOF stdin.
    nothing = invoke(["push", "old.html"], store, stdin="")
    assert nothing[0] == 0
    assert nothing[1].startswith("  Nothing to push.\n")
    assert "[y/N]" not in nothing[2]


def test_push_prompt_accepts_single_keypress_on_a_tty(tmp_path, monkeypatch) -> None:
    pty = pytest.importorskip("pty")
    termios = pytest.importorskip("termios")

    store = ConfigurationStore(tmp_path / "configs.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "index.html").write_text("hello", encoding="utf-8")
    monkeypatch.chdir(workspace)
    assert (
        invoke(
            [
                "create",
                "prod",
                "--host",
                "ftp.example.com",
                "--remote-root",
                "/public_html",
                "--local-root",
                str(workspace),
            ],
            store,
        )[0]
        == 0
    )

    uploads: list[str] = []

    class StubTransport:
        reads_file_metadata_separately = False
        server_software = None
        missing_remote_root = False
        remote_root = "/public_html"

        def __init__(self, profile):
            del profile

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def snapshot(
            self,
            rules,
            selector=None,
            *,
            starts=(PurePosixPath(),),
            traverse_excluded=False,
            artifact_recovery=None,
            directory_progress=None,
            directory_counts=None,
            file_progress=None,
        ):
            del rules, selector, starts, traverse_excluded, artifact_recovery
            del file_progress
            if directory_progress is not None:
                directory_progress(PurePosixPath())
            if directory_counts is not None:
                directory_counts(1, 1)
            return TreeSnapshot()

        def upload_file(
            self,
            source,
            path,
            *,
            size,
            modified_ns,
            replace,
            byte_progress=None,
        ):
            del source, size, modified_ns, replace, byte_progress
            uploads.append(path)

    monkeypatch.setattr("hlsync.cli.ExplicitFTPSTransport", StubTransport)

    def push_with_keys(raw_keys: bytes) -> tuple[int, str, str]:
        master, slave = pty.openpty()
        sent = False

        class KeypressOnPrompt(io.StringIO):
            def write(self, text: str) -> int:
                nonlocal sent
                written = super().write(text)
                if not sent and "[y/N] " in text:
                    sent = True
                    os.write(master, raw_keys)
                return written

        try:
            before = termios.tcgetattr(slave)
            with os.fdopen(slave, "r", encoding="utf-8") as tty_in:
                stdout = io.StringIO()
                stderr = KeypressOnPrompt()
                status = run(
                    ["push", "index.html"],
                    store=store,
                    stdin=tty_in,
                    stdout=stdout,
                    stderr=stderr,
                )
                after = termios.tcgetattr(tty_in.fileno())
                mask = termios.ECHO | termios.ICANON | termios.ISIG
                assert (after[3] & mask) == (before[3] & mask)
                return status, stdout.getvalue(), stderr.getvalue()
        finally:
            os.close(master)

    # Single 'n' without Enter cancels immediately.
    declined = push_with_keys(b"n")
    assert declined[0] == 0
    assert declined[1] == "Push cancelled.\n"
    assert "Push 1 change to 'prod'? [y/N] n\n" in declined[2]
    assert uploads == []

    # Stray arrow escape sequence and unknown key are ignored; single 'y' pushes.
    accepted = push_with_keys(b"\x1b[Axy")
    assert accepted[0] == 0
    assert accepted[1] == "Push complete: 1 change over 1 connection.\n"
    assert "Push 1 change to 'prod'? [y/N] y\n" in accepted[2]
    assert uploads == ["index.html"]
    uploads.clear()

    # Enter accepts default No without uploading.
    enter = push_with_keys(b"\r")
    assert enter[0] == 0
    assert enter[1] == "Push cancelled.\n"
    assert uploads == []

    # Ctrl-D fails cleanly and points to -y/--yes.
    ctrl_d = push_with_keys(b"\x04")
    assert ctrl_d[0] == 1
    assert "-y/--yes" in ctrl_d[2]
    assert uploads == []


def test_no_matches_suggests_stripping_repeated_working_directory_prefix(
    tmp_path, monkeypatch
) -> None:
    store = ConfigurationStore(tmp_path / "configs.json")
    public_html = tmp_path / "site" / "_public_html_"
    notes = public_html / "notes"
    notes.mkdir(parents=True)
    (notes / "sitemap.php").write_text("<?php\n", encoding="utf-8")
    monkeypatch.chdir(public_html)
    assert (
        invoke(
            [
                "create",
                "prod",
                "--host",
                "ftp.example.com",
                "--remote-root",
                "/site",
                "--local-root",
                str(public_html),
            ],
            store,
        )[0]
        == 0
    )

    class EmptyTransport:
        reads_file_metadata_separately = False
        server_software = None
        missing_remote_root = False
        remote_root = "/site"

        def __init__(self, profile):
            del profile

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def snapshot(self, rules, selector=None, **kwargs):
            del rules, selector, kwargs
            return TreeSnapshot()

        def list_directory(self, directory, rules, **kwargs):
            del directory, rules, kwargs
            return TreeSnapshot()

    monkeypatch.setattr("hlsync.cli.ExplicitFTPSTransport", EmptyTransport)

    # Repeating the current root folder name suggests the stripped path.
    for command in (["push"], ["diff"], ["list"]):
        status, _, error = invoke(
            [*command, "_public_html_/notes/sitemap.php"], store
        )
        assert status == 1
        assert error.endswith(
            "hlsync: error: no matching paths: _public_html_/notes/sitemap.php\n"
            "  Already inside '_public_html_'.\n"
            "  Did you mean:\n"
            "    notes/sitemap.php\n"
        )

    # Repeating the current folder name alone suggests '.'.
    status, _, error = invoke(["list", "_public_html_"], store)
    assert status == 1
    assert error == (
        "hlsync: error: no matching paths: _public_html_\n"
        "  Already inside '_public_html_'.\n"
        "  Did you mean:\n"
        "    .\n"
    )

    # Multi-segment ancestor overlap works from a subdirectory too.
    monkeypatch.chdir(notes)
    status, _, error = invoke(["list", "_public_html_/notes/sitemap.php"], store)
    assert status == 1
    assert error == (
        "hlsync: error: no matching paths: _public_html_/notes/sitemap.php\n"
        "  Already inside '_public_html_/notes'.\n"
        "  Did you mean:\n"
        "    sitemap.php\n"
    )

    # Works with a leading profile prefix from outside the local root.
    monkeypatch.chdir(tmp_path)
    status, _, error = invoke(
        ["prod", "list", "_public_html_/notes/sitemap.php"], store
    )
    assert status == 1
    assert error == (
        "hlsync: error: no matching paths: _public_html_/notes/sitemap.php\n"
        "  Already inside '_public_html_'.\n"
        "  Did you mean:\n"
        "    notes/sitemap.php\n"
    )

    # Wildcard patterns repeating the current root folder also suggest stripping.
    monkeypatch.chdir(public_html)
    status, _, error = invoke(["list", "_public_html_/notes/*.php"], store)
    assert status == 1
    assert error == (
        "hlsync: error: no matching paths: _public_html_/notes/*.php\n"
        "  Already inside '_public_html_'.\n"
        "  Did you mean:\n"
        "    notes/*.php\n"
    )
    status, _, error = invoke(["list", "_public_html_/*.php"], store)
    assert status == 1
    assert error == (
        "hlsync: error: no matching paths: _public_html_/*.php\n"
        "  Already inside '_public_html_'.\n"
        "  Did you mean:\n"
        "    *.php\n"
    )

    # Genuinely missing paths get no suggestion and no internal /** expansion.
    status, _, error = invoke(["prod", "list", "missing.php"], store)
    assert status == 1
    assert error == "hlsync: error: no matching paths: missing.php\n"


def test_interactive_prompt_strips_repeated_prefix_and_continues(
    tmp_path, monkeypatch
) -> None:
    pty = pytest.importorskip("pty")
    store = ConfigurationStore(tmp_path / "configs.json")
    public_html = tmp_path / "site" / "_public_html_"
    notes = public_html / "notes"
    notes.mkdir(parents=True)
    (notes / "sitemap.php").write_text("<?php\n", encoding="utf-8")
    (public_html / "index.html").write_text("hi\n", encoding="utf-8")
    monkeypatch.chdir(public_html)
    assert (
        invoke(
            [
                "create",
                "prod",
                "--host",
                "ftp.example.com",
                "--remote-root",
                "/site",
                "--local-root",
                str(public_html),
            ],
            store,
        )[0]
        == 0
    )

    connections = 0
    uploads: list[str] = []

    class StubTransport:
        reads_file_metadata_separately = False
        server_software = None
        missing_remote_root = False
        remote_root = "/site"

        def __init__(self, profile):
            del profile

        def __enter__(self):
            nonlocal connections
            connections += 1
            return self

        def __exit__(self, *_):
            return None

        def snapshot(self, rules, selector=None, **kwargs):
            del rules, selector, kwargs
            return TreeSnapshot()

        def make_directory(self, path):
            del path

        def upload_file(self, source, path, **kwargs):
            del source, kwargs
            uploads.append(path)

    monkeypatch.setattr("hlsync.cli.ExplicitFTPSTransport", StubTransport)

    def run_on_pty(argv: list[str], responses: list[bytes]) -> tuple[int, str, str]:
        master, slave = pty.openpty()
        pending = list(responses)

        class KeypressOnPrompt(io.StringIO):
            def write(self, text: str) -> int:
                written = super().write(text)
                if "[y/N] " in text and pending:
                    os.write(master, pending.pop(0))
                return written

        try:
            with os.fdopen(slave, "r", encoding="utf-8") as tty_in:
                stdout = io.StringIO()
                stderr = KeypressOnPrompt()
                status = run(
                    argv,
                    store=store,
                    stdin=tty_in,
                    stdout=stdout,
                    stderr=stderr,
                )
                return status, stdout.getvalue(), stderr.getvalue()
        finally:
            os.close(master)

    # Declining cancels before opening any remote connection.
    declined = run_on_pty(["push", "_public_html_/notes/sitemap.php"], [b"n"])
    assert declined[0] == 0
    assert declined[1] == "Cancelled.\n"
    assert (
        "Already inside '_public_html_'.\n"
        "Did you mean:\n"
        "  notes/sitemap.php\n"
        "Use this path instead? [y/N] n\n"
    ) in declined[2]
    assert connections == 0
    assert uploads == []

    # Accepting strips the prefix, connects once, and pushes the stripped path.
    accepted = run_on_pty(
        ["push", "_public_html_/notes/sitemap.php"], [b"y", b"y"]
    )
    assert accepted[0] == 0
    assert accepted[1] == "Push complete: 1 change over 1 connection.\n"
    assert connections == 1
    assert uploads == ["notes/sitemap.php"]
    uploads.clear()

    # -y answers yes to both the stripped-prefix prompt and the push prompt.
    connections = 0
    auto_push = run_on_pty(["push", "_public_html_/notes/sitemap.php", "-y"], [])
    assert auto_push[0] == 0
    assert auto_push[1] == "Push complete: 1 change over 1 connection.\n"
    assert (
        "Already inside '_public_html_'; using 'notes/sitemap.php'.\n"
        in auto_push[2]
    )
    assert "[y/N]" not in auto_push[2]
    assert connections == 1
    assert uploads == ["notes/sitemap.php"]
    uploads.clear()

    # -y also skips confirmation prompts on list, create, and update.
    auto_list = invoke(["list", "_public_html_/notes/sitemap.php", "-y"], store)
    assert auto_list[0] == 0
    assert "sitemap.php" in auto_list[1]

    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    auto_create = invoke(
        ["create", "other", "--host", "ftp.example.com", "-y"], store, stdin=""
    )
    assert auto_create[0] == 0
    auto_update = invoke(["update", "other", "-r", "/alt", "-y"], store, stdin="")
    assert auto_update[0] == 0
    assert store.load().profiles["other"].remote_root == "/alt"
    monkeypatch.chdir(public_html)

    # Wildcards with a repeated prefix prompt and strip interactively too.
    wildcard_list = run_on_pty(["list", "_public_html_/notes/*.php"], [b"y"])
    assert wildcard_list[0] == 0
    assert (
        "Already inside '_public_html_'.\n"
        "Did you mean:\n"
        "  notes/*.php\n"
        "Use this path instead? [y/N] y\n"
    ) in wildcard_list[2]
    assert "sitemap.php" in wildcard_list[1]

    # Mixed operands keep valid paths and rewrite only repeated-prefix ones.
    listed = run_on_pty(
        ["list", "index.html", "_public_html_/notes/sitemap.php"], [b"y"]
    )
    assert listed[0] == 0
    assert "index.html" in listed[1] and "sitemap.php" in listed[1]

    # If the nested path genuinely exists locally, no prompt is shown.
    nested = public_html / "_public_html_" / "notes"
    nested.mkdir(parents=True)
    (nested / "sitemap.php").write_text("nested\n", encoding="utf-8")
    genuine = run_on_pty(["list", "_public_html_/notes/sitemap.php"], [])
    assert genuine[0] == 0
    assert "[y/N]" not in genuine[2]
    assert "sitemap.php" in genuine[1]
