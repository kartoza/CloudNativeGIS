"""In-memory background job registry (no Celery/broker required).

Each job runs a conversion in a thread pool and records its outcome
in a process-local dict. This only works with a single API process —
job state is lost on restart and isn't shared across workers, which
is an accepted tradeoff for this database-free "lite" service.
"""

import logging
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional

from app import callbacks
from app.callbacks import Callback
from app.config import (
    CALLBACK_HEARTBEAT_INTERVAL,
    JOB_MAX_WORKERS,
    JOB_RESULT_TTL,
)
from app.errors import ConversionError
from app.utils.redact import redact_urls

logger = logging.getLogger(__name__)


@dataclass
class Job:
    """Tracks the status and outcome of one background conversion."""

    id: str
    status: str = "processing"  # processing | done | failed
    result: Optional[dict] = None
    error: Optional[str] = None
    error_status: int = 502
    detail: Optional[str] = None
    detail_progress: Optional[float] = None
    created_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    collected: set = field(default_factory=set)
    # Where to report it moving on, if its client asked (see app/callbacks.py).
    callback: Optional[Callback] = None


_jobs: dict[str, Job] = {}
_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=JOB_MAX_WORKERS)
_heartbeat_started = False


def submit(
    work: Callable[[str], dict], callback: Optional[Callback] = None
) -> str:
    """Run work(job_id) in a worker thread and return a job id to poll.

    work() must return a result dict (see routers for the expected
    shape) or raise ConversionError on failure. With `callback`, the
    client is also called back as the job moves on (see app/callbacks.py).
    """
    job_id = str(uuid.uuid4())
    with _lock:
        _jobs[job_id] = Job(id=job_id, callback=callback)
    logger.info("Job %s submitted", job_id)
    _executor.submit(_run, job_id, work)
    if callback is not None:
        _start_heartbeat()
    _reap_expired()
    return job_id


def _start_heartbeat() -> None:
    """Start the thread calling back running jobs gone quiet, once."""
    global _heartbeat_started
    with _lock:
        if _heartbeat_started:
            return
        _heartbeat_started = True
    threading.Thread(
        target=_heartbeat_loop, name="callback-heartbeat", daemon=True
    ).start()


def _heartbeat_loop() -> None:
    """Call back each running job not heard from lately, every few seconds.

    See callbacks.heartbeat: a long step reports nothing new on its own.
    """
    tick = max(1.0, min(10.0, CALLBACK_HEARTBEAT_INTERVAL / 4))
    while True:
        time.sleep(tick)
        try:
            with _lock:
                running = [
                    (job.callback, job.id, job.detail, job.detail_progress)
                    for job in _jobs.values()
                    if job.status == "processing" and job.callback is not None
                ]
            for callback, job_id, detail, fraction in running:
                callbacks.heartbeat(callback, job_id, detail, fraction)
        except Exception:  # noqa: BLE001 - must outlive any one job
            logger.exception("Callback heartbeat failed")


def update_detail(
    job_id: str, detail: str, progress: Optional[float] = None
) -> None:
    """Report progress text (and optionally a 0..1 fraction) for a job.

    A no-op once the job has finished. Reported to its callback too, if
    it has one (at most every LITE_CALLBACK_PROGRESS_INTERVAL).
    """
    with _lock:
        job = _jobs.get(job_id)
        if not job or job.status != "processing":
            return
        job.detail = detail
        if progress is not None:
            job.detail_progress = progress
        callback, fraction = job.callback, job.detail_progress
    callbacks.progress(callback, job_id, detail, fraction)


def _run(job_id: str, work: Callable[[str], dict]) -> None:
    try:
        _convert(job_id, work)
    finally:
        with _lock:
            job = _jobs.get(job_id)
        if job is not None and job.status in ("done", "failed"):
            # Only that it's over, and how: the client collects the
            # result itself (GET /api/v1/jobs/{job_id}).
            callbacks.finished(job.callback, job_id, job.status, job.error)


def _convert(job_id: str, work: Callable[[str], dict]) -> None:
    try:
        result = work(job_id)
        with _lock:
            job = _jobs[job_id]
            job.status = "done"
            job.result = result
            job.finished_at = time.time()
        errors = result.get("errors") or []
        if errors:
            logger.warning(
                "Job %s completed with %d skipped item(s): %s",
                job_id,
                len(errors),
                errors,
            )
        else:
            logger.info(
                "Job %s completed: %d file(s) produced",
                job_id,
                len(result.get("files", [])),
            )
    except ConversionError as e:
        logger.error("Job %s failed: %s", job_id, redact_urls(e.message))
        with _lock:
            job = _jobs[job_id]
            job.status = "failed"
            # Reported back to the client: never a presigned URL's query.
            job.error = redact_urls(e.message)
            job.error_status = e.status_code
            job.finished_at = time.time()
    except Exception as e:  # noqa: BLE001 - surface unexpected errors
        logger.exception("Job %s failed with an unexpected error", job_id)
        with _lock:
            job = _jobs[job_id]
            job.status = "failed"
            job.error = redact_urls(e)
            job.error_status = 500
            job.finished_at = time.time()


def mark_collected(job_id: str, filename: str) -> bool:
    """Record a streamed result file; returns True once all have been."""
    with _lock:
        job = _jobs.get(job_id)
        if not job:
            return False
        job.collected.add(filename)
        expected = {f["name"] for f in (job.result or {}).get("files", [])}
        return bool(expected) and job.collected >= expected


def get(job_id: str) -> Optional[Job]:
    """Look up a job by id, or None if it doesn't exist (or expired)."""
    _reap_expired()
    return _jobs.get(job_id)


def discard(job_id: str) -> None:
    """Drop a job's record once its result has been collected."""
    with _lock:
        _jobs.pop(job_id, None)


def _reap_expired() -> None:
    """Drop finished jobs whose result was never collected in time.

    Also removes the workdir of any unclaimed file result, so an
    abandoned job doesn't leak disk space.
    """
    cutoff = time.time() - JOB_RESULT_TTL
    with _lock:
        stale = [
            job_id
            for job_id, job in _jobs.items()
            if job.finished_at is not None and job.finished_at < cutoff
        ]
        stale_jobs = [_jobs.pop(job_id) for job_id in stale]

    for job in stale_jobs:
        workdir = (job.result or {}).get("workdir")
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)
