"""Readiness of this PC for approved development: the coding agent's CLI (installed and, when it can be
checked, signed in), git and the project's toolchain, plus the workspaces folder. Results are cached for a few minutes because the checks start processes."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ...logging_setup import get_logger
from ...ports.coding_agent import CodingAgentRunner
from .checks import StackProfile
from .env import scrubbed_environment
from .git import GitClient
from .process import ProcessRunner
from .workspace import WorkspaceManager

log = get_logger("development.readiness")

CACHE_TTL_S = 300.0


@dataclass(frozen=True)
class ToolStatus:
    name: str
    found: bool
    version: str | None = None
    path: str | None = None
    message: str = ""


@dataclass(frozen=True)
class Readiness:
    tools: list[ToolStatus]
    workspaces_dir: str
    workspaces_problem: str | None
    stack: str
    profile: StackProfile | None
    checked_at: datetime
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def reason(self) -> str:
        return " ".join(self.problems)

    def tool(self, name: str) -> ToolStatus | None:
        return next((tool for tool in self.tools if tool.name == name), None)


def _first_line(text: str) -> str:
    return (text.strip().splitlines() or [""])[0].strip()


class ReadinessProbe:
    def __init__(self, runner: ProcessRunner, *, agent: Callable[[], CodingAgentRunner], git: GitClient,
                 workspace: WorkspaceManager, ttl_s: float = CACHE_TTL_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._runner = runner
        self._current_agent = agent
        self._git = git
        self._workspace = workspace
        self._ttl_s = ttl_s
        self._clock = clock
        self._cache: dict[tuple, tuple[float, Readiness]] = {}
        self._lock = threading.Lock()

    def check(self, stack: str, profile: StackProfile | None, *, force: bool = False) -> Readiness:
        agent = self._current_agent()
        key = (stack, agent.name, agent.model)
        with self._lock:
            cached = self._cache.get(key)
            if cached and not force and self._clock() - cached[0] < self._ttl_s:
                return cached[1]
        readiness = self._probe(stack, profile, agent)
        with self._lock:
            self._cache[key] = (self._clock(), readiness)
        return readiness

    def _probe(self, stack: str, profile: StackProfile | None, agent: CodingAgentRunner) -> Readiness:
        env = scrubbed_environment()
        cwd = Path.home()
        tools = [self._coding_agent(agent, env, cwd), self._git_status(env, cwd)]
        if profile is not None:
            tools.append(self._flutter(env, cwd) if profile.tool == "flutter" else
                         ToolStatus(profile.tool, False, message=f"{profile.tool} is not supported."))
        problem = self._workspace.validation_error()
        problems = [f"{tool.name}: {tool.message}" for tool in tools if not tool.found]
        if problem:
            problems.append(f"Workspaces folder: {problem}")
        if profile is None:
            problems.append(f"Approved development supports Flutter projects only; this project's stack is {stack}.")
        return Readiness(tools=tools, workspaces_dir=str(self._workspace.root), workspaces_problem=problem,
                         stack=stack, profile=profile, checked_at=datetime.now(timezone.utc), problems=problems)

    def _safe(self, name: str, probe: Callable[[], ToolStatus]) -> ToolStatus:
        try:
            return probe()
        except Exception as exc:  # a broken tool must never break a page
            log.warning("Readiness check of %s failed", name, extra={"error_class": exc.__class__.__name__})
            return ToolStatus(name, False, message=f"The check failed ({exc.__class__.__name__}).")

    def _coding_agent(self, agent: CodingAgentRunner, env: dict[str, str], cwd: Path) -> ToolStatus:
        info = agent.info

        def probe() -> ToolStatus:
            path = self._runner.which(agent.executable, env)
            if path is None:
                return ToolStatus(info.tool_name, False, message=f"{agent.executable} was not found on PATH. "
                                  f"Install {info.label}, then {info.sign_in}.")
            version = agent.version(cwd)
            if version is None:
                return ToolStatus(info.tool_name, False, path=path, message=f"{info.executable} --version failed.")
            problem = agent.problem(cwd, version)
            if problem is not None:
                return ToolStatus(info.tool_name, False, version=version, path=path, message=problem)
            return ToolStatus(info.tool_name, True, version=version, path=path)
        return self._safe(info.tool_name, probe)

    def _git_status(self, env: dict[str, str], cwd: Path) -> ToolStatus:
        def probe() -> ToolStatus:
            path = self._runner.which(self._git.executable, env)
            if path is None:
                return ToolStatus("Git", False, message="git was not found on PATH. Install Git for Windows.")
            result = self._git.version(cwd)
            if not result.ok:
                return ToolStatus("Git", False, path=path, message="git --version failed.")
            return ToolStatus("Git", True, version=_first_line(result.stdout).removeprefix("git version "), path=path)
        return self._safe("Git", probe)

    def _flutter(self, env: dict[str, str], cwd: Path) -> ToolStatus:
        def probe() -> ToolStatus:
            path = self._runner.which("flutter", env)
            if path is None:
                return ToolStatus("Flutter", False, message="flutter was not found on PATH. Install the Flutter SDK.")
            version_file = Path(path).parent / "cache" / "flutter.version.json"
            try:
                version = json.loads(version_file.read_text(encoding="utf-8")).get("frameworkVersion")
            except (OSError, ValueError, AttributeError):
                version = None
            if not version:
                result = self._runner.run(["flutter", "--version", "--machine"], cwd=cwd, env=env, timeout_s=180)
                if not result.ok:
                    return ToolStatus("Flutter", False, path=path, message="flutter --version failed.")
                try:
                    version = json.loads(result.stdout).get("frameworkVersion")
                except (ValueError, AttributeError):
                    version = _first_line(result.stdout)
            return ToolStatus("Flutter", True, version=version or "unknown", path=path)
        return self._safe("Flutter", probe)
