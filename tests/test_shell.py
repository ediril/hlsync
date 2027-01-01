from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys

import pytest

from hlsync.cli import run
from hlsync.config import (
    ApplicationConfiguration,
    ConfigurationStore,
    ProfileConfiguration,
)
from hlsync.shell import BEGIN, END


def setup(monkeypatch, home, shell="/bin/zsh"):
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", shell)
    monkeypatch.delenv("ZDOTDIR", raising=False)
    output, errors = io.StringIO(), io.StringIO()
    status = run(["setup"], stdout=output, stderr=errors)
    return status, output.getvalue(), errors.getvalue()


def installed_program(tmp_path):
    """A bin folder whose hlsync runs this checkout, as an installed one would."""
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    program = bin_directory / "hlsync"
    program.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m hlsync "$@"\n')
    program.chmod(0o755)
    return bin_directory


def complete(store, *words):
    output = io.StringIO()
    errors = io.StringIO()
    status = run(["__complete", *words], store=store, stdout=output, stderr=errors)
    assert errors.getvalue() == ""
    return status, output.getvalue().splitlines()


def add_profile(store: ConfigurationStore, name: str, local_root) -> None:
    configuration = store.load()
    profiles = dict(configuration.profiles)
    profiles[name] = ProfileConfiguration(
        host="ftp.example.com",
        remote_root=f"/{name}",
        local_root=str(local_root.resolve()),
    )
    store.save(ApplicationConfiguration(profiles=profiles))


def test_setup_adds_one_block_and_updates_it_in_place(tmp_path, monkeypatch):
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    target = dotfiles / "zshrc"
    target.write_text("export EDITOR=vim\n")
    target.chmod(0o640)
    (tmp_path / ".zshrc").symlink_to(target)

    status, output, _ = setup(monkeypatch, tmp_path)
    assert status == 0
    assert output.startswith("Added the hlsync shell setup in ~/.zshrc.\n")
    assert "Tab completes" in output
    assert (tmp_path / ".zshrc").is_symlink()
    target.write_text(target.read_text() + "\nalias ll='ls -l'\n")

    assert setup(monkeypatch, tmp_path)[1].startswith("Updated")
    text = target.read_text()
    assert text.count(BEGIN) == text.count(END) == 1
    assert "compdef _hlsync hlsync" in text
    assert text.startswith("export EDITOR=vim\n\n" + BEGIN)
    assert text.endswith(END + "\n\nalias ll='ls -l'\n")
    assert target.stat().st_mode & 0o777 == 0o640

    assert setup(monkeypatch, tmp_path, shell="/usr/bin/fish") == (
        1,
        "",
        "hlsync: error: setup supports zsh and bash, not 'fish'\n",
    )


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_setup_function_changes_directory_and_passes_other_commands(
    tmp_path, monkeypatch, shell
):
    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"{shell} is not installed")
    site = tmp_path / "my site"
    site.mkdir()
    bin_directory = installed_program(tmp_path)
    assert setup(monkeypatch, tmp_path, shell=executable)[0] == 0
    startup = tmp_path / (".zshrc" if shell == "zsh" else ".bashrc")

    script = (
        "set -u\n"
        f"source '{startup}'\n"
        f"source '{startup}'\n"
        f"hlsync create prod --host h -r /site --local-root '{site}' >/dev/null\n"
        "hlsync cd prod && pwd\n"
        "hlsync cd --help | head -n 1\n"
        "hlsync cd prod --help | head -n 1\n"
        "cd / && hlsync cd nope; echo status=$? && pwd\n"
        "hlsync root prod\n"
    )
    environment = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{bin_directory}:{os.environ['PATH']}",
    }
    result = subprocess.run(
        [executable, "-c", script],
        capture_output=True,
        text=True,
        env=environment,
        check=True,
    )
    assert result.stdout.splitlines() == [
        str(site.resolve()),
        "usage: hlsync cd [PROFILE]",
        "usage: hlsync cd [PROFILE]",
        "status=1",
        "/",
        str(site.resolve()),
    ]
    assert "profile 'nope'" in result.stderr


def test_cd_without_the_shell_function_explains_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    errors = io.StringIO()
    assert run(["cd", "prod"], stdout=io.StringIO(), stderr=errors) == 1
    assert errors.getvalue() == (
        "hlsync: error: cd needs the shell function\n"
        "  Run 'hlsync setup', then open a new terminal.\n"
    )


def test_completion_commands_profiles_and_options(tmp_path):
    store = ConfigurationStore(tmp_path / "configs.json")
    prod = tmp_path / "prod"
    staging = tmp_path / "staging"
    prod.mkdir()
    staging.mkdir()
    add_profile(store, "prod", prod)
    add_profile(store, "staging", staging)

    # Top-level commands, profiles, and flags.
    assert complete(store, "c") == (0, ["cd", "connect", "create"])
    assert complete(store, "st") == (0, ["staging"])
    assert complete(store, "--l") == (0, ["--legend"])

    # Leading profile prefix completes only profile-aware commands.
    status, items = complete(store, "staging", "")
    assert status == 0
    assert "diff" in items and "push" in items and "update" in items
    assert "cd" not in items and "create" not in items and "setup" not in items
    assert complete(store, "staging", "-") == (0, [])

    # Profile-name commands, including shortened unique prefixes and value options.
    assert complete(store, "cd", "") == (0, ["prod", "staging"])
    assert complete(store, "cd", "s") == (0, ["staging"])
    assert complete(store, "cd", "staging", "") == (0, [])
    assert complete(store, "u", "") == (0, ["prod", "staging"])
    assert complete(store, "update", "--host", "example.com", "") == (
        0,
        ["prod", "staging"],
    )
    assert complete(store, "update", "--host=example.com", "") == (
        0,
        ["prod", "staging"],
    )
    assert complete(store, "staging", "update", "") == (0, [])

    # Ambiguous command prefix completes as word 1, never prompts after space.
    assert complete(store, "pu") == (0, ["pull", "push"])
    assert complete(store, "pu", "") == (0, [])

    # Option choices, flags, inline values, and bundled short flags.
    assert complete(store, "create", "newsite", "--protocol", "") == (
        0,
        ["ftps", "sftp"],
    )
    assert complete(store, "create", "newsite", "--protocol=s") == (
        0,
        ["--protocol=sftp"],
    )
    assert complete(store, "create", "newsite", "--local-root", "") == (3, [])
    assert complete(store, "update", "--host", "") == (0, [])
    assert complete(store, "push", "-j", "") == (
        0,
        ["1", "10", "2", "3", "4", "5", "6", "7", "8", "9"],
    )
    assert complete(store, "push", "-pj", "1") == (0, ["1", "10"])
    status, flags = complete(store, "staging", "exclude", "-")
    assert status == 0
    assert "--remote" in flags
    assert "-c" not in flags and "--common" not in flags

    # Help topics and create's new profile name.
    assert complete(store, "help", "d") == (0, ["diff"])
    assert complete(store, "help", "diff", "") == (0, [])
    assert complete(store, "create", "") == (0, [])


def test_completion_paths_remote_guards_and_broken_config(tmp_path, monkeypatch):
    store = ConfigurationStore(tmp_path / "configs.json")
    staging = tmp_path / "my staging"
    staging.mkdir()
    add_profile(store, "staging", staging)
    monkeypatch.chdir(tmp_path)

    # Local path commands delegate to native file completion.
    assert complete(store, "diff", "") == (2, [])
    assert complete(store, "push", "-j", "4", "") == (2, [])
    assert complete(store, "ls", "") == (2, [])
    assert complete(store, "exclude", "--", "-") == (2, [])

    # Profile prefix roots file completion at that profile's local root.
    assert complete(store, "staging", "push", "") == (2, [str(staging.resolve())])
    assert complete(store, "staging", "diff", "--resume", "") == (
        3,
        [str(staging.resolve())],
    )

    # --resume outside any profile returns nothing; inside a profile uses its root.
    assert complete(store, "diff", "--resume", "") == (0, [])
    monkeypatch.chdir(staging)
    assert complete(store, "diff", "--resume", "") == (3, [str(staging.resolve())])

    # Remote and common-rule commands never hit the network or suggest local files.
    assert complete(store, "lsr", "") == (0, [])
    assert complete(store, "list", "--remote", "") == (0, [])
    assert complete(store, "exclude", "--remote", "") == (0, [])
    assert complete(store, "exclude", "-c", "") == (0, [])

    # Malformed configuration fails silently with exit 0.
    store.path.write_text("{not json", encoding="utf-8")
    assert complete(store, "cd", "") == (0, [])


# Stand-ins exercise the installed completion functions without an interactive TTY.
SHELL_COMPLETE_SCRIPTS = {
    "bash": """set -u
source '{startup}'
COMP_WORDS=(hlsync cd "")
COMP_CWORD=2
_hlsync
printf 'CD:%s\\n' "${{COMPREPLY[@]}}"

COMP_WORDS=(hlsync staging push "my")
COMP_CWORD=3
_hlsync
printf 'PREF:%s\\n' "${{COMPREPLY[@]}}"

COMP_WORDS=(hlsync create newsite --local-root "sub")
COMP_CWORD=4
_hlsync
printf 'DIR:%s\\n' "${{COMPREPLY[@]}}"
""",
    "zsh": """set -u
source '{startup}'
compadd() {{
  shift
  [[ "${{1:-}}" == "--" ]] && shift
  local item
  for item in "${{(@P)1}}"; do
    print -r -- "CAND:$item"
  done
}}
_files() {{ print -r -- "FILES:${{(j:|:)@}}"; }}

words=(hlsync cd "")
CURRENT=3
_hlsync

words=(hlsync staging push 'my\\ f')
CURRENT=4
_hlsync

words=(hlsync create newsite --local-root '')
CURRENT=5
_hlsync
""",
}


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_installed_completion_in_real_shells(tmp_path, monkeypatch, shell):
    executable = shutil.which(shell)
    if executable is None:
        pytest.skip(f"{shell} is not installed")
    site = tmp_path / "my site"
    (site / "my dir").mkdir(parents=True)
    (site / "my file.txt").write_text("hello\n")
    (site / "[a]*.txt").write_text("glob\n")
    work = tmp_path / "work"
    (work / "subdir").mkdir(parents=True)
    (work / "subfile.txt").write_text("ignore\n")

    store = ConfigurationStore(tmp_path / ".hlsync" / "configs.json")
    add_profile(store, "staging", site)
    add_profile(store, "prod", work)

    bin_directory = installed_program(tmp_path)
    assert setup(monkeypatch, tmp_path, shell=executable)[0] == 0
    startup = tmp_path / (".zshrc" if shell == "zsh" else ".bashrc")

    environment = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{bin_directory}:{os.environ['PATH']}",
    }
    result = subprocess.run(
        [executable, "-c", SHELL_COMPLETE_SCRIPTS[shell].format(startup=startup)],
        cwd=work,
        capture_output=True,
        text=True,
        env=environment,
        check=True,
    )
    lines = result.stdout.splitlines()
    if shell == "bash":
        assert lines == [
            "CD:prod",
            "CD:staging",
            "PREF:my dir/",
            "PREF:my file.txt",
            "DIR:subdir",
        ]
    else:
        assert lines == [
            "CAND:prod",
            "CAND:staging",
            f"FILES:-W|{site.resolve()}",
            "FILES:-/",
        ]


def test_zsh_setup_passes_unquoted_wildcards_to_hlsync(tmp_path, monkeypatch):
    executable = shutil.which("zsh")
    if executable is None:
        pytest.skip("zsh is not installed")
    public_html = tmp_path / "site" / "_public_html_"
    notes = public_html / "notes"
    notes.mkdir(parents=True)
    (notes / "sitemap.php").write_text("<?php\n")
    store = ConfigurationStore(tmp_path / ".hlsync" / "configs.json")
    add_profile(store, "prod", public_html)
    bin_directory = installed_program(tmp_path)
    assert setup(monkeypatch, tmp_path, shell=executable)[0] == 0
    startup = tmp_path / ".zshrc"

    # Evaluate the command after sourcing so zsh expands the noglob alias.
    script = (
        f"source '{startup}'\n"
        "eval 'hlsync list _public_html_/notes/*.php -y'\n"
    )
    environment = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{bin_directory}:{os.environ['PATH']}",
    }
    result = subprocess.run(
        [executable, "-c", script],
        cwd=public_html,
        capture_output=True,
        text=True,
        env=environment,
        check=True,
    )
    assert "sitemap.php" in result.stdout
    assert "Already inside '_public_html_'; using 'notes/*.php'." in result.stderr
