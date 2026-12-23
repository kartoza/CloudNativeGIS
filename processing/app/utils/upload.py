"""Upload result files to presigned (S3 or S3-compatible) PUT URLs."""

import hashlib
import math
import os
import time
from typing import List, Optional, Tuple

import httpx

from app import jobs
from app.config import UPLOAD_RETRIES, UPLOAD_RETRY_DELAY, UPLOAD_TIMEOUT
from app.errors import ConversionError

CHUNK_SIZE = 1024 * 1024


def _hashed_chunks(path: str, digest):
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK_SIZE), b""):
            digest.update(chunk)
            yield chunk


def upload_file(
    path: str, url: str, media_type: str, job_id: Optional[str] = None
) -> dict:
    """PUT path to url, returning {'size', 'sha256'} of the bytes sent.

    The caller presigns url for the object's final key, so this service
    writes straight to the caller's bucket without holding its
    credentials (as with presigned GET sources). The SHA-256 is computed
    from the very bytes uploaded, for the caller's checksums.

    A connection that drops, or a server error (5xx - e.g. a transient
    504), is retried from scratch up to UPLOAD_RETRIES times,
    UPLOAD_RETRY_DELAY apart - the PUT is safe to redo whole, and
    `job_id` (if given) is told so the caller sees why it's taking a
    moment longer, rather than it looking stuck. A client error (4xx) is
    raised at once: retrying an expired presigned URL won't fix it.
    """
    size = os.path.getsize(path)
    last_error = None
    for attempt in range(1, UPLOAD_RETRIES + 1):
        digest = hashlib.sha256()
        try:
            response = httpx.put(
                url,
                content=_hashed_chunks(path, digest),
                headers={
                    "Content-Type": media_type, "Content-Length": str(size)
                },
                timeout=UPLOAD_TIMEOUT,
            )
        except httpx.HTTPError as e:
            last_error = f"Failed to upload result: {e}"
        else:
            if response.status_code < 400:
                return {"size": size, "sha256": digest.hexdigest()}
            last_error = (
                f"Failed to upload result: HTTP {response.status_code} "
                f"{response.text[:200]}"
            )
            if response.status_code < 500:
                raise ConversionError(502, last_error)
        if attempt == UPLOAD_RETRIES:
            raise ConversionError(502, last_error)
        if job_id:
            jobs.update_detail(
                job_id,
                f"{last_error} - will retry ({attempt}/{UPLOAD_RETRIES})",
                progress=1.0,
            )
        time.sleep(UPLOAD_RETRY_DELAY)


def _part_chunks(paths: List[str], offset: int, length: int, digest):
    left = length
    for path in paths:
        size = os.path.getsize(path)
        if offset >= size:
            offset -= size
            continue
        with open(path, "rb") as f:
            f.seek(offset)
            offset = 0
            while left > 0:
                chunk = f.read(min(CHUNK_SIZE, left))
                if not chunk:
                    break
                left -= len(chunk)
                digest.update(chunk)
                yield chunk
        if left <= 0:
            return


def _put_part(
    url: str,
    paths: List[str],
    offset: int,
    length: int,
    digest,
    job_id: Optional[str],
):
    """PUT `length` bytes of `paths` from `offset` to a part's URL.

    Returns (its ETag, `digest` updated with the bytes sent). Retried as
    upload_file retries a whole file.
    """
    last_error = None
    for attempt in range(1, UPLOAD_RETRIES + 1):
        sent = digest.copy()
        try:
            response = httpx.put(
                url,
                content=_part_chunks(paths, offset, length, sent),
                headers={"Content-Length": str(length)},
                timeout=UPLOAD_TIMEOUT,
            )
        except httpx.HTTPError as e:
            last_error = f"Failed to upload a part: {e}"
        else:
            if response.status_code < 400:
                etag = response.headers.get("ETag")
                if not etag:
                    raise ConversionError(
                        502, "The bucket answered a part without its ETag."
                    )
                return etag, sent
            last_error = (
                f"Failed to upload a part: HTTP {response.status_code} "
                f"{response.text[:200]}"
            )
            if response.status_code < 500:
                raise ConversionError(502, last_error)
        if attempt == UPLOAD_RETRIES:
            raise ConversionError(502, last_error)
        if job_id:
            jobs.update_detail(
                job_id,
                f"{last_error} - will retry ({attempt}/{UPLOAD_RETRIES})",
                progress=1.0,
            )
        time.sleep(UPLOAD_RETRY_DELAY)


def upload_multipart(
    paths: List[str],
    part_urls: List[str],
    part_size: int,
    job_id: Optional[str] = None,
) -> dict:
    """Upload the files `paths`, one after another, as one multipart upload."""
    size = sum(os.path.getsize(path) for path in paths)
    count = max(1, math.ceil(size / part_size))
    if count > len(part_urls):
        raise ConversionError(
            507,
            f"The file is {size} bytes, more than the {len(part_urls)} "
            f"parts of {part_size} bytes it may be uploaded in.",
        )
    digest = hashlib.sha256()
    parts = []
    for number in range(1, count + 1):
        if job_id:
            jobs.update_detail(
                job_id,
                f"Uploading the result (part {number} of {count})",
                progress=0.9 + 0.1 * (number - 1) / count,
            )
        offset = (number - 1) * part_size
        etag, digest = _put_part(
            part_urls[number - 1],
            paths,
            offset,
            min(part_size, size - offset),
            digest,
            job_id,
        )
        parts.append({"partNumber": number, "etag": etag})
    return {"size": size, "sha256": digest.hexdigest(), "parts": parts}


def upload_outputs(
    files: List[dict], uploads: List[dict], job_id: Optional[str] = None
) -> Tuple[dict, List[dict]]:
    """Upload a conversion's result files to the caller's presigned URLs.

    `files` are a conversion's results, each tagged with its `layer` (None
    for a single-layer source) and `role` (data, visual, thumbnail).
    `uploads` is [{'layer', 'files': {role: {'url', 'content_type'}}}]:
    where the caller wants each layer's files - straight into its bucket,
    under their final keys - and the content type each URL was signed for.
    A role the caller asked nothing for (e.g. no thumbnail) isn't sent.

    Returns ({'layers': [{'layer', 'files': {role: {'size', 'sha256',
    'info'}}}]}, errors) - an error for each layer converted that the
    caller gave no URLs for.
    """
    targets = {
        (spec.get("layer"), role): target
        for spec in uploads
        for role, target in spec["files"].items()
    }
    wanted = [f for f in files if (f.get("layer"), f.get("role")) in targets]
    layers: dict = {}
    for index, file in enumerate(wanted):
        if job_id:
            jobs.update_detail(
                job_id,
                f"Uploading the results ({index + 1} of {len(wanted)})",
                progress=1.0,
            )
        target = targets[(file["layer"], file["role"])]
        sent = upload_file(
            file["path"], target["url"], target["content_type"], job_id)
        layers.setdefault(file["layer"], {})[file["role"]] = {
            **sent,
            "info": file.get("info") or {},
        }
    requested = {spec.get("layer") for spec in uploads}
    errors = [
        {
            "name": layer,
            "error": "converted, but no upload URL was given for it",
        }
        for layer in {f.get("layer") for f in files} - requested
    ]
    return (
        {
            "layers": [
                {"layer": layer, "files": roles}
                for layer, roles in layers.items()
            ]
        },
        errors,
    )
