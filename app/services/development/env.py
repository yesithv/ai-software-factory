"""Allowlisted environment for every process a development run starts (git, the Copilot CLI and project checks).

Nothing else from the Factory's environment is passed on. In particular GITHUB_TOKEN, GH_TOKEN and
COPILOT_GITHUB_TOKEN never reach the coding agent, so the Copilot CLI uses the owner's own `/login` credentials
(TD-12), and the project's code (run by `flutter test`) never sees a Factory secret.
"""

from __future__ import annotations

import os
from typing import Mapping

ALLOWED_NAMES = frozenset({
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA",
    "LOCALAPPDATA", "TEMP", "TMP", "PROGRAMDATA", "NUMBER_OF_PROCESSORS", "OS",
})
ALLOWED_PREFIXES = ("PROGRAMFILES", "PROCESSOR_")
# Passed only when present: the Flutter/Java toolchain, the Copilot CLI's own home folder (where its /login
# lives when moved) and an extra CA bundle for TLS-inspecting networks. All of them are paths, never secrets.
OPTIONAL_NAMES = frozenset({"PUB_CACHE", "FLUTTER_ROOT", "JAVA_HOME", "COPILOT_HOME", "NODE_EXTRA_CA_CERTS"})
FORBIDDEN_WORDS = ("TOKEN", "SECRET", "PASSWORD", "KEY")

# Extra variables for git: never prompt for credentials (the managed clone is read anonymously).
GIT_EXTRA = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}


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
        if not is_allowed_name(name) and name not in GIT_EXTRA:
            raise ValueError(f"{name} cannot be passed to a development process.")
        env[name] = value
    return env
