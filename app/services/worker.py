"""Background execution of analysis runs.

One daemon thread processes a bounded FIFO queue, so the local model handles one analysis at a
time and no model call runs inside a Flask request. The queue lives in memory: runs that are still
queued or running when the process stops are marked as interrupted at the next start-up.
"""

from __future__ import annotations

import queue
import threading
from typing import Callable

from ..domain.errors import FactoryError
from ..logging_setup import get_logger
from ..schemas.project import ProjectConfig

log = get_logger("worker")

DEFAULT_QUEUE_CAPACITY = 50

RunHandler = Callable[[int, ProjectConfig], object]


class QueueFullError(FactoryError):
    default_code = "QUEUE_FULL"


class AnalysisWorker:
    def __init__(self, handler: RunHandler, *, capacity: int = DEFAULT_QUEUE_CAPACITY, autostart: bool = True,
                 name: str = "analysis") -> None:
        self._handler = handler
        self._name = name
        self._queue: queue.Queue[tuple[int, ProjectConfig] | None] = queue.Queue(maxsize=max(1, capacity))
        self._autostart = autostart
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._current_run: int | None = None

    # ------------------------------------------------------------------ state

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def autostart(self) -> bool:
        return self._autostart

    @property
    def capacity(self) -> int:
        return self._queue.maxsize

    @property
    def pending(self) -> int:
        return self._queue.qsize()

    @property
    def free_slots(self) -> int:
        return max(0, self._queue.maxsize - self._queue.qsize())

    @property
    def current_run(self) -> int | None:
        return self._current_run

    # ------------------------------------------------------------------ control

    def start(self) -> None:
        with self._lock:
            if self.is_running:
                return
            self._stopping.clear()
            self._thread = threading.Thread(target=self._loop, name=f"{self._name}-worker", daemon=True)
            self._thread.start()
            log.info("Background %s worker started (queue capacity %d)", self._name, self._queue.maxsize)

    def submit(self, run_id: int, project: ProjectConfig) -> None:
        if self._autostart and not self.is_running:
            self.start()
        try:
            self._queue.put_nowait((run_id, project))
        except queue.Full as exc:
            raise QueueFullError(
                f"The {self._name} queue already holds {self._queue.maxsize} run{'s' if self._queue.maxsize != 1 else ''}.",
                detail=f"run {run_id} rejected"
            ) from exc

    def run_pending(self) -> int:
        """Process every queued run in the calling thread. Used when the background thread is disabled."""
        processed = 0
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return processed
            if item is not None:
                self._process(item)
                processed += 1

    def stop(self, timeout: float = 5.0) -> None:
        self._stopping.set()
        thread = self._thread
        if thread is None or not thread.is_alive():
            return
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass  # the loop also checks the stop flag between items
        thread.join(timeout)
        if thread.is_alive():
            log.warning("The %s worker is still finishing run %s; it will be marked as interrupted at the "
                        "next start if it does not complete", self._name, self._current_run)

    # ------------------------------------------------------------------ internals

    def _loop(self) -> None:
        while not self._stopping.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            self._process(item)
        log.info("Background %s worker stopped", self._name)

    def _process(self, item: tuple[int, ProjectConfig]) -> None:
        run_id, project = item
        self._current_run = run_id
        try:
            self._handler(run_id, project)
        except Exception:  # the handler records failures itself; this only keeps the worker alive
            log.exception("Run %d could not be processed", run_id, extra={"run_id": run_id, "project": project.slug})
        finally:
            self._current_run = None
