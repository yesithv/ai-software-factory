"""Application settings loaded from environment variables (and an optional .env file).

Global/provider settings live in the environment only; per-project settings live in the
project registry. Secrets (GitHub token) are kept in memory and never persisted or logged.
"""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlparse

from .domain.coding_agents import CODING_AGENTS, CodingAgentInfo

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORKSPACES_DIR = PROJECT_ROOT.parent / "factory-workspaces"

DEFAULT_OLLAMA_MODEL = "llama3.2:latest"
DEFAULT_APPROVER_LOGIN = "yesithv"
HARD_MAX_BATCH_SIZE = 20
GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
# GitHub App client IDs look like "Iv23li..." (older Apps: "Iv1.<hex>"). Never a secret, but validated for typos.
APP_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9.]{8,64}$")
# Copilot CLI 1.0.129 rejects --max-ai-credits below 30 ("Use at least 30 AI credits").
MIN_AI_CREDITS = 30


class ConfigError(ValueError):
    """Raised when the configuration is invalid or unsafe."""


def is_loopback_host(host: str) -> bool:
    host = (host or "").strip().strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _env_str(env: dict[str, str], name: str, default: str | None = None) -> str | None:
    value = env.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _env_int(env: dict[str, str], name: str, default: int, minimum: int, maximum: int) -> int:
    raw = _env_str(env, name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}.") from exc
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}, got {value}.")
    return value


def _env_float(env: dict[str, str], name: str, default: float, minimum: float, maximum: float) -> float:
    raw = _env_str(env, name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}.") from exc
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}, got {value}.")
    return value


def _env_bool(env: dict[str, str], name: str, default: bool) -> bool:
    raw = _env_str(env, name)
    if raw is None:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def is_within(path: Path, folder: Path) -> bool:
    """True when `path` is `folder` or lies inside it (resolved; case-insensitive on Windows)."""
    path, folder = path.resolve(), folder.resolve()
    return path == folder or folder in path.parents


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 5000
    secret_key: str | None = field(default=None, repr=False)
    instance_path: Path = PROJECT_ROOT / "instance"
    projects_file: Path = PROJECT_ROOT / "projects.json"
    database_url: str | None = None
    log_level: str = "INFO"

    github_api_url: str = "https://api.github.com"
    github_token: str | None = field(default=None, repr=False)
    github_timeout_s: float = 15.0
    issue_cache_ttl_s: int = 60
    ca_bundle: Path | None = None
    github_search_max_per_minute: int | None = None

    evidence_search_terms: int = 6
    evidence_max_retrieved: int = 30
    evidence_max_candidates: int = 8
    evidence_excerpt_chars: int = 600
    evidence_cache_ttl_s: int = 600

    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = DEFAULT_OLLAMA_MODEL
    ollama_timeout_s: float = 180.0
    ollama_allow_remote: bool = False
    ollama_num_ctx: int = 8192
    llm_max_attempts: int = 2

    # The only GitHub account whose Issue comments can approve, request changes on or reject a proposal.
    approver_login: str = DEFAULT_APPROVER_LOGIN

    # Approved development (Slice 8): managed clones, worktrees and run artifacts live outside this repository.
    workspaces_dir: Path = DEFAULT_WORKSPACES_DIR
    coding_agent: str = "copilot"  # a key of CODING_AGENTS
    coding_agent_cmd: str | None = None  # None: the agent's usual executable name
    coding_model: str | None = None
    coding_max_ai_credits: int = 60  # Copilot CLI only
    coding_max_budget_usd: float = 5.0  # Claude Code only (its own estimate at API prices)
    coding_timeout_s: int = 1800
    coding_max_attempts: int = 2
    check_timeout_s: int = 900
    check_build_web: bool = False

    # Pull requests (Slice 9): a GitHub App is the only identity that writes (one branch push and one pull request).
    github_app_client_id: str | None = None
    github_app_private_key_path: Path | None = None
    pr_timeout_s: int = 180

    queue_capacity: int = 50
    start_worker: bool = True
    testing: bool = False

    @property
    def github_token_configured(self) -> bool:
        return bool(self.github_token)

    @property
    def coding_agent_info(self) -> CodingAgentInfo:
        return CODING_AGENTS[self.coding_agent]

    @property
    def coding_agent_executable(self) -> str:
        return self.coding_agent_cmd or self.coding_agent_info.executable

    @property
    def coding_model_name(self) -> str | None:
        """The model passed to the agent; None uses the CLI's own default."""
        return self.coding_model or self.coding_agent_info.default_model

    @property
    def coding_limit_text(self) -> str:
        """The spending limit of one agent attempt, in the unit the chosen agent uses."""
        if self.coding_agent == "claude":
            return f"${self.coding_max_budget_usd:.2f} (estimated)"
        return f"{self.coding_max_ai_credits} AI credits"

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.instance_path / 'factory.db').as_posix()}"

    def with_overrides(self, **overrides) -> "Settings":
        return replace(self, **overrides)

    def validate(self) -> "Settings":
        if not is_loopback_host(self.host):
            raise ConfigError(
                f"FACTORY_HOST must be a loopback address (127.0.0.1, ::1 or localhost); got {self.host!r}. "
                "The AI Factory must never be exposed to public networks."
            )
        parsed = urlparse(self.ollama_base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ConfigError(f"OLLAMA_BASE_URL must be an http(s) URL; got {self.ollama_base_url!r}.")
        if not self.ollama_allow_remote and not is_loopback_host(parsed.hostname):
            raise ConfigError(
                "OLLAMA_BASE_URL must point to a local (loopback) Ollama server because issue text is sent to it. "
                "Set OLLAMA_ALLOW_REMOTE=true only if you trust the remote server."
            )
        if urlparse(self.github_api_url).scheme != "https":
            raise ConfigError("GITHUB_API_URL must use https.")
        if self.ca_bundle is not None and not self.ca_bundle.is_file():
            raise ConfigError(f"FACTORY_CA_BUNDLE points to a file that does not exist: {self.ca_bundle}.")
        if self.evidence_max_candidates > self.evidence_max_retrieved:
            raise ConfigError("EVIDENCE_MAX_CANDIDATES cannot be larger than EVIDENCE_MAX_RETRIEVED.")
        if not GITHUB_LOGIN_RE.match(self.approver_login or ""):
            raise ConfigError(f"FACTORY_APPROVER_LOGIN must be a GitHub user name; got {self.approver_login!r}.")
        if not self.workspaces_dir.is_absolute():
            raise ConfigError(f"FACTORY_WORKSPACES_DIR must be an absolute path; got {self.workspaces_dir}.")
        if is_within(self.workspaces_dir, PROJECT_ROOT):
            raise ConfigError(
                f"FACTORY_WORKSPACES_DIR ({self.workspaces_dir}) must be outside the Factory repository "
                f"({PROJECT_ROOT}). The coding agent must never work inside the Factory's own source folder.")
        if self.coding_agent not in CODING_AGENTS:
            raise ConfigError(f"FACTORY_CODING_AGENT must be {' or '.join(CODING_AGENTS)}; got {self.coding_agent!r}.")
        if self.coding_agent_cmd is not None and any(ch in self.coding_agent_cmd for ch in '"&|<>^%'):
            raise ConfigError("FACTORY_CODING_AGENT_CMD must be the coding agent's executable name or path.")
        if self.coding_model is not None and not MODEL_NAME_RE.match(self.coding_model):
            raise ConfigError(f"FACTORY_CODING_MODEL must be a model name such as gpt-5 or opus; got {self.coding_model!r}.")
        if self.github_app_client_id is not None and not APP_CLIENT_ID_RE.match(self.github_app_client_id):
            raise ConfigError("FACTORY_GITHUB_APP_CLIENT_ID must be the App's client ID (for example Iv23li...).")
        return self


def load_settings(env: dict[str, str] | None = None) -> Settings:
    """Build settings from the given mapping (defaults to os.environ)."""
    env = dict(os.environ if env is None else env)
    settings = Settings(
        host=_env_str(env, "FACTORY_HOST", "127.0.0.1"),
        port=_env_int(env, "FACTORY_PORT", 5000, 1, 65535),
        secret_key=_env_str(env, "FACTORY_SECRET_KEY"),
        instance_path=Path(_env_str(env, "FACTORY_INSTANCE_PATH", str(PROJECT_ROOT / "instance"))),
        projects_file=Path(_env_str(env, "FACTORY_PROJECTS_FILE", str(PROJECT_ROOT / "projects.json"))),
        database_url=_env_str(env, "FACTORY_DATABASE_URL"),
        log_level=(_env_str(env, "FACTORY_LOG_LEVEL", "INFO") or "INFO").upper(),
        github_api_url=(_env_str(env, "GITHUB_API_URL", "https://api.github.com") or "").rstrip("/"),
        github_token=_env_str(env, "GITHUB_TOKEN") or _env_str(env, "GH_TOKEN"),
        github_timeout_s=_env_float(env, "GITHUB_TIMEOUT_SECONDS", 15.0, 1.0, 120.0),
        issue_cache_ttl_s=_env_int(env, "ISSUE_CACHE_TTL_SECONDS", 60, 0, 3600),
        ca_bundle=Path(ca_bundle) if (ca_bundle := _env_str(env, "FACTORY_CA_BUNDLE")) else None,
        github_search_max_per_minute=(
            _env_int(env, "GITHUB_SEARCH_MAX_PER_MINUTE", 0, 1, 30) if _env_str(env, "GITHUB_SEARCH_MAX_PER_MINUTE")
            else None
        ),
        # GitHub accepts at most five OR operators per search, hence at most six terms.
        evidence_search_terms=_env_int(env, "EVIDENCE_SEARCH_TERMS", 6, 1, 6),
        evidence_max_retrieved=_env_int(env, "EVIDENCE_MAX_RETRIEVED", 30, 1, 100),
        evidence_max_candidates=_env_int(env, "EVIDENCE_MAX_CANDIDATES", 8, 1, 20),
        evidence_excerpt_chars=_env_int(env, "EVIDENCE_EXCERPT_CHARS", 600, 100, 4000),
        evidence_cache_ttl_s=_env_int(env, "EVIDENCE_CACHE_TTL_SECONDS", 600, 0, 86400),
        ollama_base_url=(_env_str(env, "OLLAMA_BASE_URL", "http://127.0.0.1:11434") or "").rstrip("/"),
        ollama_model=_env_str(env, "OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL),
        ollama_timeout_s=_env_float(env, "OLLAMA_TIMEOUT_SECONDS", 180.0, 5.0, 1800.0),
        ollama_allow_remote=_env_bool(env, "OLLAMA_ALLOW_REMOTE", False),
        ollama_num_ctx=_env_int(env, "OLLAMA_NUM_CTX", 8192, 2048, 131072),
        llm_max_attempts=_env_int(env, "LLM_MAX_ATTEMPTS", 2, 1, 5),
        approver_login=(_env_str(env, "FACTORY_APPROVER_LOGIN", DEFAULT_APPROVER_LOGIN) or "").lstrip("@"),
        workspaces_dir=Path(_env_str(env, "FACTORY_WORKSPACES_DIR", str(DEFAULT_WORKSPACES_DIR))),
        coding_agent=(_env_str(env, "FACTORY_CODING_AGENT", "copilot") or "").lower(),
        coding_agent_cmd=_env_str(env, "FACTORY_CODING_AGENT_CMD"),
        coding_model=_env_str(env, "FACTORY_CODING_MODEL"),
        coding_max_ai_credits=_env_int(env, "FACTORY_CODING_MAX_AI_CREDITS", 60, MIN_AI_CREDITS, 1000),
        coding_max_budget_usd=_env_float(env, "FACTORY_CODING_MAX_BUDGET_USD", 5.0, 0.5, 100.0),
        coding_timeout_s=_env_int(env, "FACTORY_CODING_TIMEOUT_SECONDS", 1800, 60, 14400),
        coding_max_attempts=_env_int(env, "FACTORY_CODING_MAX_ATTEMPTS", 2, 1, 5),
        check_timeout_s=_env_int(env, "FACTORY_CHECK_TIMEOUT_SECONDS", 900, 30, 7200),
        check_build_web=_env_bool(env, "FACTORY_CHECK_BUILD_WEB", False),
        github_app_client_id=_env_str(env, "FACTORY_GITHUB_APP_CLIENT_ID"),
        github_app_private_key_path=Path(key) if (key := _env_str(env, "FACTORY_GITHUB_APP_PRIVATE_KEY_PATH")) else None,
        pr_timeout_s=_env_int(env, "FACTORY_PR_TIMEOUT_SECONDS", 180, 30, 1800),
        queue_capacity=_env_int(env, "FACTORY_QUEUE_CAPACITY", 50, 1, 500),
    )
    return settings.validate()
