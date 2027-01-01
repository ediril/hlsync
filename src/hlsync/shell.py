"""Shell startup integration: 'hlsync cd' and tab completion."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path

from hlsync.storage import write_text_atomic

BEGIN = "# >>> hlsync shell setup >>>"
END = "# <<< hlsync shell setup <<<"

# A program cannot change its parent shell's directory, so 'cd' is handled by
# this function; flags (such as --help) and every other command pass through.
# 'function hlsync {' avoids zsh alias expansion when re-sourcing with noglob.
FUNCTION = """# Lets 'hlsync cd [PROFILE]' change to a profile's local root.
function hlsync {
  if [ "${1:-}" = cd ]; then
    case "${2:-}" in
      -*) command hlsync "$@"; return ;;
    esac
    case "${3:-}" in
      -h|--help) command hlsync "$@"; return ;;
    esac
    shift
    local dir
    dir="$(command hlsync root "$@")" && cd -- "$dir"
  else
    command hlsync "$@"
  fi
}
"""

# Completion asks hlsync itself for candidates, so profile prefixes, shortened
# commands, and options complete as they run. Exit 2 means files and exit 3
# means directories; stdout optionally names a base directory (for a profile
# prefix or --resume).
COMPLETION = {
    "zsh": """# Let hlsync handle wildcards itself instead of failing on zsh nomatch.
alias hlsync='noglob hlsync'
# Completes commands, profiles, options, and paths.
_hlsync() {
  local output rc
  output="$(command hlsync __complete "${(@Q)words[2,CURRENT]}" 2>/dev/null)"
  rc=$?
  if (( rc == 2 )); then
    if [[ -n "$output" ]]; then
      _files -W "$output"
    else
      _files
    fi
    return
  fi
  if (( rc == 3 )); then
    if [[ -n "$output" ]]; then
      _files -/ -W "$output"
    else
      _files -/
    fi
    return
  fi
  local -a candidates
  candidates=(${(f)output})
  (( ${#candidates} )) && compadd -a -- candidates
}
if (( $+functions[compdef] )); then
  compdef _hlsync hlsync
fi
""",
    "bash": """# Completes commands, profiles, options, and paths.
_hlsync() {
  local output rc
  output="$(command hlsync __complete "${COMP_WORDS[@]:1:COMP_CWORD}" 2>/dev/null)"
  rc=$?
  COMPREPLY=()
  if [ "$rc" -eq 2 ] || [ "$rc" -eq 3 ]; then
    type compopt >/dev/null 2>&1 && compopt -o filenames
    local mode=f
    [ "$rc" -eq 3 ] && mode=d
    local cur="${COMP_WORDS[COMP_CWORD]}"
    local line
    if [ -n "$output" ]; then
      while IFS= read -r line; do
        [ -n "$line" ] || continue
        [ -d "$output/$line" ] && [[ "$line" != */ ]] && line="$line/"
        COMPREPLY+=("$line")
      done < <(cd -- "$output" 2>/dev/null && compgen -"$mode" -- "$cur")
    else
      while IFS= read -r line; do
        [ -n "$line" ] && COMPREPLY+=("$line")
      done < <(compgen -"$mode" -- "$cur")
    fi
    return
  fi
  local line
  while IFS= read -r line; do
    [ -n "$line" ] && COMPREPLY+=("$line")
  done <<< "$output"
}
if type compopt >/dev/null 2>&1; then
  complete -F _hlsync hlsync
else
  complete -o filenames -F _hlsync hlsync
fi
""",
}

STARTUP_FILES = {"zsh": ".zshrc", "bash": ".bashrc"}


class ShellSetupError(RuntimeError):
    pass


def block(shell: str) -> str:
    """Return the startup-file block for a shell: function and completion."""
    if shell not in COMPLETION:
        raise ShellSetupError(
            f"setup supports zsh and bash, not '{shell or 'unknown'}'"
        )
    return f"{BEGIN}\n{FUNCTION}{COMPLETION[shell]}{END}\n"


def login_shell(environment: Mapping[str, str] | None = None) -> str:
    """Return the user's login shell name, zsh or bash."""
    environment = os.environ if environment is None else environment
    shell = Path(environment.get("SHELL", "")).name
    if shell not in STARTUP_FILES:
        raise ShellSetupError(
            f"setup supports zsh and bash, not '{shell or 'unknown'}'"
        )
    return shell


def startup_file(environment: Mapping[str, str] | None = None) -> Path:
    """Return the interactive startup file of the user's login shell."""
    environment = os.environ if environment is None else environment
    shell = login_shell(environment)
    home = Path(environment.get("HOME") or Path.home())
    directory = Path(environment.get("ZDOTDIR") or home) if shell == "zsh" else home
    return directory / STARTUP_FILES[shell]


def install_shell_function(path: Path, shell: str) -> bool:
    """Write the shell's block; return True if it replaced an older one."""
    # Write through a symlink so dotfile managers keep their link.
    target = path.resolve() if path.is_symlink() else path
    try:
        existing = target.read_text(encoding="utf-8")
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        existing, mode = "", 0o644
    start, end = existing.find(BEGIN), existing.find(END)
    content = block(shell)
    if start != -1 and end > start:
        rest = existing[end + len(END) :]
        updated = existing[:start] + content + rest.removeprefix("\n")
        replaced = True
    else:
        separator = "" if not existing else "\n" if existing.endswith("\n") else "\n\n"
        updated = existing + separator + content
        replaced = False
    write_text_atomic(target, updated, mode=mode)
    return replaced


def display_path(path: Path) -> str:
    """Show a startup file path with the home directory as '~'."""
    home = Path.home()
    try:
        return f"~/{path.relative_to(home).as_posix()}"
    except ValueError:
        return os.fspath(path)
