"""Local process execution: argument lists only (shell=False), stdin input, log files, timeouts that kill the tree.

`SubprocessRunner` is the only place that starts processes for development runs. Tests replace it with fakes;
`ALLOWED_EXECUTABLES_FOR_TESTS` lets the offline test suite block real processes (so a coding agent, which costs
money, can never start by accident).
"""

from __future__ import annotations

import ctypes
import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from ...logging_setup import get_logger

log = get_logger("development.process")

# None in production. The offline tests set it to the executable names (stems, lower case) a test may start.
ALLOWED_EXECUTABLES_FOR_TESTS: frozenset[str] | None = None


@dataclass(frozen=True)
class ProcessResult:
    exit_code: int | None
    duration_ms: int
    timed_out: bool = False
    stdout: str = ""
    stderr: str = ""
    pid: int | None = None
    error: str | None = None  # the process could not be started

    @property
    def ok(self) -> bool:
        return self.error is None and not self.timed_out and self.exit_code == 0


class ProcessRunner(Protocol):
    def which(self, name: str, env: dict[str, str]) -> str | None: ...

    def run(self, args: list[str], *, cwd: Path, env: dict[str, str], timeout_s: float,
            stdin_text: str | None = None, stdout_path: Path | None = None, stderr_path: Path | None = None,
            merge_stderr: bool = False, on_start: Callable[[int], None] | None = None) -> ProcessResult: ...


def kill_process_tree(pid: int) -> None:
    """Kill a process and all its children, by PID (never by name)."""
    if os.name == "nt":
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        subprocess.run([str(taskkill), "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=60, check=False)
    else:  # pragma: no cover - the Factory targets Windows
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except ProcessLookupError:
            pass


def pid_alive(pid: int | None) -> bool:
    """True when a process with this PID is running (it may be another program if the PID was reused)."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:  # pragma: no cover - the Factory targets Windows
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def process_name(pid: int) -> str | None:
    """The executable name of a running process (for example `claude.exe`), or None when it cannot be read."""
    if os.name != "nt":
        return None
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        size = ctypes.c_ulong(len(buffer))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return None
        return buffer.value.replace("/", "\\").rsplit("\\", 1)[-1] or None
    finally:
        kernel32.CloseHandle(handle)


def _decode(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", errors="replace")


class SubprocessRunner:
    def __init__(self, *, kill_tree: Callable[[int], None] = kill_process_tree) -> None:
        self._kill_tree = kill_tree

    def which(self, name: str, env: dict[str, str]) -> str | None:
        path_value = next((value for key, value in env.items() if key.upper() == "PATH"), None)
        return shutil.which(name, path=path_value)

    def run(self, args: list[str], *, cwd: Path, env: dict[str, str], timeout_s: float,
            stdin_text: str | None = None, stdout_path: Path | None = None, stderr_path: Path | None = None,
            merge_stderr: bool = False, on_start: Callable[[int], None] | None = None) -> ProcessResult:
        started = time.monotonic()
        executable = args[0] if Path(args[0]).is_absolute() else self.which(args[0], env)
        if executable is None:
            return ProcessResult(exit_code=None, duration_ms=0, error=f"{args[0]} was not found on PATH.")
        allowed = ALLOWED_EXECUTABLES_FOR_TESTS
        if allowed is not None and Path(executable).stem.lower() not in allowed:
            raise RuntimeError(f"Starting {Path(executable).name} is disabled in offline tests.")
        stdout_file = open(stdout_path, "wb") if stdout_path else None  # noqa: SIM115 - closed in finally
        stderr_file = open(stderr_path, "wb") if stderr_path and not merge_stderr else None  # noqa: SIM115
        stderr_target = subprocess.STDOUT if merge_stderr else (stderr_file or subprocess.PIPE)
        flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0
        try:
            try:
                process = subprocess.Popen(
                    [executable, *args[1:]], cwd=str(cwd), env=env, shell=False,
                    stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                    stdout=stdout_file or subprocess.PIPE, stderr=stderr_target,
                    creationflags=flags, start_new_session=os.name != "nt",
                )
            except OSError as exc:
                return ProcessResult(exit_code=None, duration_ms=0,
                                     error=f"{Path(executable).name} could not be started ({exc.__class__.__name__}).")
            if on_start is not None:
                on_start(process.pid)
            data = stdin_text.encode("utf-8") if stdin_text is not None else None
            timed_out = False
            try:
                out, err = process.communicate(input=data, timeout=timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                log.warning("Process %d timed out after %d s; killing its process tree", process.pid, timeout_s)
                self._kill_tree(process.pid)
                try:
                    out, err = process.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()
                    out, err = process.communicate()
            return ProcessResult(exit_code=process.returncode, duration_ms=int((time.monotonic() - started) * 1000),
                                 timed_out=timed_out, stdout=_decode(out), stderr=_decode(err), pid=process.pid)
        finally:
            for handle in (stdout_file, stderr_file):
                if handle is not None:
                    handle.close()
