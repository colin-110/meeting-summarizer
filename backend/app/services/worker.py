"""Background workers that drain the Redis job queue.

An upload sets its meeting QUEUED, which enqueues a job (see job_queue).
Workers lease the next job atomically; while it runs, a heartbeat renews the
lease. If the worker dies, the lease expires and any other worker — in this
process, another process, or another machine — takes it over. Idle workers
block on Redis, so a new job is picked up immediately wherever it was queued.
"""

import threading
import time

from backend.app.core import config
from backend.app.core.logging import get_logger
from backend.app.database import job_queue
from backend.app.database.meetings_repo import claim_next, purge_older_than, recover_queue, renew_lease
from backend.app.services import processing_service, semantic
from backend.app.utils import locks

log = get_logger(__name__)

# Longest an idle worker waits before re-checking (delayed retries come due
# without anyone enqueueing, so idle workers still look now and then).
_IDLE_POLL_SECONDS = 1.0
_PURGE_INTERVAL_SECONDS = 3600


class WorkerPool:
    def __init__(self, concurrency: int):
        self._concurrency = concurrency
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._last_purge = 0.0
        self._indexer = semantic.Indexer()

    def start(self) -> None:
        if self._concurrency > 0:
            self._recover()
        for i in range(self._concurrency):
            t = threading.Thread(target=self._loop, name=f"worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        if self._concurrency > 0:
            self._indexer.start()  # embeds finished meetings for Q&A (no-op without a key)
        log.info("started %d worker thread(s)", self._concurrency)

    def stop(self) -> None:
        self._stop.set()
        self._indexer.stop()
        for t in self._threads:
            t.join(timeout=5)

    def _recover(self) -> None:
        try:
            with locks.held("queue-recovery", 60) as got:
                if got and (restored := recover_queue()):
                    log.warning("restored %d job(s) to the queue from MongoDB", restored)
        except Exception:
            log.exception("queue recovery failed")

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                meeting_id = claim_next()
                if meeting_id is None:
                    self._maybe_purge()
                    job_queue.wait_for_work(_IDLE_POLL_SECONDS)
                    continue
                self._run_with_heartbeat(meeting_id)
            except Exception:
                # A bug (or Redis/MongoDB briefly unreachable) must never kill the worker thread.
                log.exception("worker loop error")
                time.sleep(_IDLE_POLL_SECONDS)

    def _run_with_heartbeat(self, meeting_id: str) -> None:
        done = threading.Event()

        def beat() -> None:
            while not done.wait(config.HEARTBEAT_SECONDS):
                try:
                    renew_lease(meeting_id)
                except Exception:
                    log.exception("lease renewal failed id=%s", meeting_id)

        heartbeat = threading.Thread(target=beat, name=f"heartbeat-{meeting_id[:8]}", daemon=True)
        heartbeat.start()
        try:
            processing_service.run(meeting_id)
        finally:
            done.set()
            heartbeat.join(timeout=2)

    def _maybe_purge(self) -> None:
        if config.RETENTION_DAYS <= 0:
            return
        now = time.monotonic()
        if now - self._last_purge < _PURGE_INTERVAL_SECONDS:
            return
        self._last_purge = now
        with locks.held("retention-purge", 600) as got:
            if not got:
                return  # another process is purging
            deleted = purge_older_than(config.RETENTION_DAYS)
        for meeting in deleted:
            processing_service.release_audio(meeting, force=True)
        if deleted:
            log.info("retention purge removed %d meeting(s)", len(deleted))
