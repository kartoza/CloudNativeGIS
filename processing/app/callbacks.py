"""Calling the client back when a job moves on, instead of being polled.

A conversion request may carry a `callback`: {url, secret}. Its job then
POSTs to `url` - its progress now and then (at most every
CALLBACK_PROGRESS_INTERVAL, and at least every CALLBACK_HEARTBEAT_INTERVAL
while it runs, the same progress again if nothing new: a heartbeat), and
once it's done or failed (retried, with backoff, for about CALLBACK_RETRIES
attempts):

    X-CNG-Timestamp: <unix seconds>
    X-CNG-Signature: sha256=<hex HMAC-SHA256(secret, "<timestamp>." + body)>
    {"job_id": "...", "status": "processing" | "done" | "failed",
     "detail": "...", "progress": 0.4}

It's a notification, not the result: the client still GETs
/api/v1/jobs/{job_id} for that, with its own token. The secret is the
client's, one per job: it's never logged, and never sent anywhere but in
the signature.

Sent from a small thread pool of their own, so a slow or unreachable client
never holds up a conversion.
"""

import hashlib
import hmac
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, field_validator

from app.config import (
    CALLBACK_HEARTBEAT_INTERVAL,
    CALLBACK_PROGRESS_INTERVAL,
    CALLBACK_RETRIES,
    CALLBACK_RETRY_DELAY,
    CALLBACK_TIMEOUT,
)

logger = logging.getLogger(__name__)

TIMESTAMP_HEADER = "X-CNG-Timestamp"
SIGNATURE_HEADER = "X-CNG-Signature"
# The most a retry waits, however many it has had.
MAX_RETRY_DELAY = 60.0

_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="callback")
_lock = threading.Lock()
# When each job last reported its progress (time.monotonic()).
_last_progress: dict[str, float] = {}


class Callback(BaseModel):
    """Where (and with what secret) to call the client back about a job."""

    url: str = Field(max_length=2000)
    secret: str = Field(min_length=32, max_length=256)

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("callback url must be an http(s) URL")
        return value


def sign(secret: str, timestamp: int, body: bytes) -> str:
    """Return the X-CNG-Signature of `body` sent at `timestamp`."""
    message = f"{timestamp}.".encode() + body
    digest = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def progress(
    callback: Optional[Callback],
    job_id: str,
    detail: str,
    fraction: Optional[float],
) -> None:
    """Report a job's progress, at most every CALLBACK_PROGRESS_INTERVAL."""
    if callback is None:
        return
    now = time.monotonic()
    with _lock:
        last = _last_progress.get(job_id)
        if last is not None and now - last < CALLBACK_PROGRESS_INTERVAL:
            return
        _last_progress[job_id] = now
    event = {"job_id": job_id, "status": "processing", "detail": detail}
    if fraction is not None:
        event["progress"] = min(1.0, max(0.0, fraction))
    _executor.submit(_send, callback, event, 1)


def heartbeat(
    callback: Optional[Callback],
    job_id: str,
    detail: Optional[str],
    fraction: Optional[float],
) -> None:
    """Report a running job's progress again, if quiet for the heartbeat."""
    if callback is None:
        return
    now = time.monotonic()
    with _lock:
        last = _last_progress.get(job_id)
        if last is not None and now - last < CALLBACK_HEARTBEAT_INTERVAL:
            return
        _last_progress[job_id] = now
    event = {"job_id": job_id, "status": "processing", "detail": detail or ""}
    if fraction is not None:
        event["progress"] = min(1.0, max(0.0, fraction))
    _executor.submit(_send, callback, event, 1)


def finished(
    callback: Optional[Callback],
    job_id: str,
    status: str,
    detail: Optional[str] = None,
) -> None:
    """Report that a job is done or failed - retried until it's taken."""
    with _lock:
        _last_progress.pop(job_id, None)
    if callback is None:
        return
    event = {"job_id": job_id, "status": status}
    if detail:
        event["detail"] = detail[:500]
    _executor.submit(_send, callback, event, 1 + CALLBACK_RETRIES)


def _send(callback: Callback, event: dict, attempts: int) -> bool:
    """POST `event`, signed afresh each attempt; True once it was taken."""
    body = json.dumps(event).encode()
    delay = CALLBACK_RETRY_DELAY
    for attempt in range(1, attempts + 1):
        timestamp = int(time.time())
        headers = {
            "Content-Type": "application/json",
            TIMESTAMP_HEADER: str(timestamp),
            SIGNATURE_HEADER: sign(callback.secret, timestamp, body),
        }
        try:
            response = httpx.post(
                callback.url,
                content=body,
                headers=headers,
                timeout=CALLBACK_TIMEOUT,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            outcome = exc.__class__.__name__
        else:
            if response.is_success:
                return True
            outcome = f"HTTP {response.status_code}"
            # The client refused it (bad signature, unknown job): asking
            # again won't change its mind. A 408/429/5xx might pass later.
            retryable = response.status_code in (408, 429)
            if response.is_client_error and not retryable:
                attempts = attempt
        if attempt < attempts:
            logger.warning(
                "Job %s: callback (%s) failed (%s), retrying in %.0fs",
                event["job_id"],
                event["status"],
                outcome,
                delay,
            )
            time.sleep(delay)
            delay = min(delay * 2, MAX_RETRY_DELAY)
        else:
            logger.warning(
                "Job %s: callback (%s) failed (%s), giving up",
                event["job_id"],
                event["status"],
                outcome,
            )
    return False
