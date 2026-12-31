"""Allowlisted environment for every process a development run starts (git, the coding agent and project checks).

Nothing else from the Factory's environment is passed on. In particular GITHUB_TOKEN, GH_TOKEN and
COPILOT_GITHUB_TOKEN never reach the coding agent, so the Copilot CLI uses the owner's own `/login` credentials
(TD-12). ANTHROPIC_API_KEY is not passed either: Claude Code uses the owner's own sign-in. And the project's code (run by `flutter test`) never sees a Factory secret.
"""

from __future__ import annotations

import os
import re
from typing import Mapping

ALLOWED_NAMES = frozenset({
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA",
    "LOCALAPPDATA", "TEMP", "TMP", "PROGRAMDATA", "NUMBER_OF_PROCESSORS", "OS",
})
ALLOWED_PREFIXES = ("PROGRAMFILES", "PROCESSOR_")
# Passed only when present: the Flutter/Java toolchain, the agents' own home folders (where their
# /login lives when moved), Git Bash for Claude Code and an extra CA bundle for TLS-inspecting networks. All of them are paths, never secrets.
OPTIONAL_NAMES = frozenset({"PUB_CACHE", "FLUTTER_ROOT", "JAVA_HOME", "COPILOT_HOME", "NODE_EXTRA_CA_CERTS",
                            "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_GIT_BASH_PATH"})
FORBIDDEN_WORDS = ("TOKEN", "SECRET", "PASSWORD", "KEY")

# Extra variables for git: never prompt for credentials (the managed clone is read anonymously).
GIT_EXTRA = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}

# Extra variables for Claude Code: commands run only through the Bash tool (the PowerShell tool has rules of its own),
# `flutter test` can take up to 10 minutes, and the CLI does not update itself in the middle of a run.
CLAUDE_EXTRA = {"CLAUDE_CODE_USE_POWERSHELL_TOOL": "0", "DISABLE_AUTOUPDATER": "1",
                "BASH_DEFAULT_TIMEOUT_MS": "600000", "BASH_MAX_TIMEOUT_MS": "600000"}

# Only the pull request steps (Slice 9) set these, and only for git: the bot identity of the commit, and git
# configuration passed through the environment (GIT_CONFIG_VALUE_<n> can hold the installation token, so it never
# appears in argv, a remote URL or .git/config). They never reach the coding agent or the project checks.
GIT_IDENTITY_NAMES = frozenset({"GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"})
GIT_CONFIG_NAME_RE = re.compile(r"^GIT_CONFIG_(?:COUNT|KEY_\d+|VALUE_\d+)$")


def is_allowed_name(name: str) -> bool:
    upper = name.upper()
    if any(word in upper for word in FORBIDDEN_WORDS):
        return False
    return upper in ALLOWED_NAMES or upper in OPTIONAL_NAMES or upper.startswith(ALLOWED_PREFIXES)


def scrubbed_environment(source: Mapping[str, str] | None = None, *,
                         extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """A new environment with only allowlisted variables (names compared case-insensitively, as on Windows)."""
    source = os.environ if source is None else source
    env = {name: value for name, value in source.items() if is_allowed_name(name)}
    for name, value in (extra or {}).items():
        if not is_allowed_name(name) and name not in GIT_EXTRA and name not in CLAUDE_EXTRA:
            raise ValueError(f"{name} cannot be passed to a development process.")
        env[name] = value
    return env


def git_config_environment(entries: list[tuple[str, str]]) -> dict[str, str]:
    """git configuration as GIT_CONFIG_COUNT / GIT_CONFIG_KEY_<n> / GIT_CONFIG_VALUE_<n> variables."""
    env = {"GIT_CONFIG_COUNT": str(len(entries))}
    for index, (key, value) in enumerate(entries):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def git_environment(extra: Mapping[str, str] | None = None, *,
                    source: Mapping[str, str] | None = None) -> dict[str, str]:
    """The allowlisted environment for git, plus the bot identity and GIT_CONFIG_* variables when given."""
    env = scrubbed_environment(source, extra=GIT_EXTRA)
    for name, value in (extra or {}).items():
        if name not in GIT_EXTRA and name not in GIT_IDENTITY_NAMES and not GIT_CONFIG_NAME_RE.match(name):
            raise ValueError(f"{name} cannot be passed to git.")
        env[name] = value
    return env
