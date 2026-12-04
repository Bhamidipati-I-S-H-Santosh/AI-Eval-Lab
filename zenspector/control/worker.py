"""Worker pool: claims jobs from the shared queue and runs them.

Every API server runs one (unless workers.enabled is false), and
`python -m zenspector worker --config server.yaml` runs workers without the API,
so execution scales separately from the web tier.

Graceful shutdown (SIGTERM from Kubernetes, Ctrl+C, uvicorn shutdown):
  1. stop claiming new jobs;
  2. let running jobs finish for up to drain_seconds;
  3. then ask each to stop between cases (cases already in flight finish and
     are saved) and hand the job back to the queue, where any worker resumes it.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from .jobs import JobQueue, LeaseLost, worker_identity

log = logging.getLogger("zenspector.worker")

# execute(job, stop, progress) -> {"run_id", "gates", "complete"}. `stop` is a
# dict the job polls between cases (stop.get("reason")); progress(done, planned)
# reports progress. complete=False means it stopped early and can be resumed.
Executor = Callable[[dict, dict, Callable[[int | None, int | None], None]], tuple]


class WorkerPool:
    def __init__(self, queue: JobQueue, execute: Executor, slots: int = 2, poll_seconds: float = 1.0,
                 drain_seconds: float = 60.0, worker_id: str | None = None, version: str = ""):
        self.queue, self.execute = queue, execute
        self.slots, self.poll, self.drain = max(1, int(slots)), float(poll_seconds), float(drain_seconds)
        self.id = worker_id or worker_identity()
        self.version = version
        self._stopping = threading.Event()
        self._threads: list[threading.Thread] = []
        self._running: dict[str, dict] = {}        # job id -> stop dict
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self.started = False

    # ----- lifecycle -----
    def start(self) -> "WorkerPool":
        if self.started:
            return self
        self.started = True
        self.queue.register_worker(self.id, self.slots, self.version)
        for i in range(self.slots):
            t = threading.Thread(target=self._loop, name=f"zenspector-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        t = threading.Thread(target=self._registry_loop, name="zenspector-worker-registry", daemon=True)
        t.start()
        self._threads.append(t)
        log.info("worker %s started with %d slot(s)", self.id, self.slots)
        return self

    def wake(self) -> None:
        """A job was just submitted: skip the poll wait."""
        self._wake.set()

    def stop(self, drain_seconds: float | None = None) -> dict:
        """Graceful shutdown. Returns {'drained': [...], 'released': [...]}."""
        if not self.started:
            return {"drained": [], "released": []}
        drain = self.drain if drain_seconds is None else drain_seconds
        self._stopping.set()
        self._wake.set()
        with self._lock:
            at_start = set(self._running)
        try:
            self.queue.worker_heartbeat(self.id, len(at_start), status="draining")
        except Exception:
            pass
        deadline = time.time() + max(0.0, drain)
        while time.time() < deadline:
            with self._lock:
                if not self._running:
                    break
            time.sleep(0.05)
        with self._lock:
            left = dict(self._running)
        for stop in left.values():
            stop.setdefault("reason", "shutdown")
        for t in self._threads:
            t.join(timeout=max(5.0, self.queue.lease_s))
        try:
            self.queue.worker_heartbeat(self.id, 0, status="stopped")
        except Exception:
            pass
        self.started = False
        return {"drained": sorted(at_start - set(left)), "released": sorted(left)}

    @property
    def running(self) -> list[str]:
        with self._lock:
            return sorted(self._running)

    # ----- internals -----
    def _registry_loop(self):
        while not self._stopping.wait(min(10.0, self.queue.lease_s / 3)):
            try:
                self.queue.worker_heartbeat(self.id, len(self.running))
            except Exception as e:
                log.warning("worker heartbeat failed: %s", e)

    def _loop(self):
        while not self._stopping.is_set():
            try:
                job = self.queue.claim(self.id)
            except Exception as e:                       # database unavailable: back off
                log.warning("claim failed: %s: %s", type(e).__name__, e)
                job = None
                self._stopping.wait(min(10.0, self.poll * 5))
            if job is None:
                self._wake.wait(self.poll)
                self._wake.clear()
                continue
            self._run(job)

    def _run(self, job: dict):
        jid, token = job["id"], job["lease_token"]
        stop: dict = {}
        prog = {"done": None, "planned": None}
        with self._lock:
            self._running[jid] = stop
        lost = threading.Event()
        beat_stop = threading.Event()

        def beat():
            interval = max(0.2, self.queue.lease_s / 3)
            while not beat_stop.wait(interval):
                try:
                    if self.queue.heartbeat(jid, token, prog["done"], prog["planned"]):
                        stop.setdefault("reason", "cancelled")
                except LeaseLost:
                    lost.set()
                    stop.setdefault("reason", "lease lost")
                    return
                except Exception as e:      # transient DB error: the lease still has time left
                    log.warning("heartbeat for %s failed: %s", jid, e)

        def progress(done, planned=None):
            if done is not None:
                prog["done"] = done
            if planned is not None:
                prog["planned"] = planned

        hb = threading.Thread(target=beat, name=f"zenspector-hb-{jid}", daemon=True)
        hb.start()
        try:
            res = self.execute(job, stop, progress) or {}
            outcome = ("ok", res)
        except Exception as e:
            outcome = ("error", f"{type(e).__name__}: {e}", None)
        finally:
            beat_stop.set()
            hb.join(timeout=5)
            with self._lock:
                self._running.pop(jid, None)
        try:
            self._settle(job, token, stop, lost, outcome, prog)
        except Exception as e:
            log.error("could not record the outcome of job %s: %s (its lease will expire and it will be retried)",
                      jid, e)

    def _settle(self, job, token, stop, lost, outcome, prog):
        jid = job["id"]
        if lost.is_set():
            log.warning("job %s: lease lost; another worker owns it, outcome discarded", jid)
            return
        if prog["done"] is not None:
            try:
                self.queue.heartbeat(jid, token, prog["done"], prog["planned"])
            except LeaseLost:
                return
        reason = stop.get("reason")
        if outcome[0] == "error":
            if reason == "cancelled":
                self.queue.cancelled(jid, token, self.id)
            elif reason == "shutdown":
                self.queue.release(jid, token, self.id)
            else:
                self.queue.fail(jid, token, self.id, outcome[1])
            return
        res = outcome[1]
        if res.get("complete", True):
            self.queue.complete(jid, token, self.id, run_id=res.get("run_id"), gates=res.get("gates"))
        elif reason == "cancelled":
            self.queue.cancelled(jid, token, self.id)
        elif reason == "shutdown":
            self.queue.release(jid, token, self.id)
        else:                                  # stopped for another reason (e.g. budget): finished, incomplete
            self.queue.complete(jid, token, self.id, run_id=res.get("run_id"), gates=res.get("gates") or "INCOMPLETE")
