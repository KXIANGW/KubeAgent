"""Brain replica count (cluster mode, PROJECT_SPEC 15.3).

The coordinator sizes the brain Deployment from the unprocessed jobs in PostgreSQL:
``clamp(ceil(active / brain_jobs_per_replica), brain_min_replicas, brain_max_replicas)``.
Scale-up is immediate; scale-down waits until the lower target has held for
``brain_scale_down_seconds``. A brain removed by scale-down gets SIGTERM, stops claiming
and finishes its jobs within its grace period; a job it cannot finish is recovered through
lease expiry like any brain failure.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

from kubeagent.config import Settings

log = logging.getLogger(__name__)


class ScalableBrain(Protocol):
    def brain_replicas(self) -> int: ...
    def scale_brain(self, replicas: int) -> None: ...


class BrainScaler:
    def __init__(self, settings: Settings, db: Any, kube: ScalableBrain,
                 emit: Callable[[str, dict[str, Any]], None], *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = settings
        self.db = db
        self.kube = kube
        self.emit = emit
        self.clock = clock
        self._lower_since: float | None = None

    def active_jobs(self) -> int:
        with self.db.tx() as conn:
            return conn.execute("SELECT count(*) AS n FROM brain_jobs "
                                "WHERE processed_at IS NULL").fetchone()["n"]

    def target(self, active: int) -> int:
        s = self.settings
        want = math.ceil(active / s.brain_jobs_per_replica)
        return max(s.brain_min_replicas, min(s.brain_max_replicas, want))

    def tick(self) -> int | None:
        """One scaling decision; returns the new replica count when it changed."""
        active = self.active_jobs()
        want = self.target(active)
        current = self.kube.brain_replicas()
        if want >= current:
            self._lower_since = None
            if want == current:
                return None
        else:
            now = self.clock()
            if self._lower_since is None:
                self._lower_since = now
            if now - self._lower_since < self.settings.brain_scale_down_seconds:
                return None
            self._lower_since = None
        self.kube.scale_brain(want)
        self.emit("BRAIN_SCALED", {"from": current, "to": want, "active_jobs": active})
        return want

    def run(self, stop: threading.Event, interval: float = 2.0) -> None:
        while not stop.wait(interval):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - keep scaling; the next tick retries
                log.exception("brain scaling failed")
