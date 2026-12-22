"""Configuration for the lite service."""

import os

# Directory under which per-request temp working dirs are created.
TMP_DIR = os.environ.get("LITE_TMP_DIR", "/tmp/cng-lite")

# Timeout (seconds) for downloading a remote source file.
DOWNLOAD_TIMEOUT = float(os.environ.get("LITE_DOWNLOAD_TIMEOUT", "60"))

# How many times to try downloading a source from scratch - the first,
# plus this many retries - if the connection drops before it's done (e.g.
# "peer closed connection"), and how long to wait between tries.
DOWNLOAD_RETRIES = int(os.environ.get("LITE_DOWNLOAD_RETRIES", "3"))
DOWNLOAD_RETRY_DELAY = float(os.environ.get("LITE_DOWNLOAD_RETRY_DELAY", "2"))

# S3 (or S3-compatible, e.g. MinIO) credentials used to presign GET URLs
# for `s3://bucket/key` sources. Left unset, s3:// sources are rejected.
S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL") or None
S3_ACCESS_KEY_ID = os.environ.get("S3_ACCESS_KEY_ID")
S3_SECRET_ACCESS_KEY = os.environ.get("S3_SECRET_ACCESS_KEY")
S3_REGION = os.environ.get("S3_REGION", "us-east-1")
# 'path' works for MinIO and AWS S3 alike; set to 'virtual' if needed.
S3_ADDRESSING_STYLE = os.environ.get("S3_ADDRESSING_STYLE", "path")
# How long (seconds) a generated presigned URL stays valid.
S3_PRESIGN_EXPIRY = int(os.environ.get("S3_PRESIGN_EXPIRY", "300"))

# Shared secret required as `Authorization: Bearer <token>` on every request
# (except /health).
API_TOKEN = os.environ.get("LITE_API_TOKEN") or None

# Max number of conversions that may run concurrently in background
# job threads.
JOB_MAX_WORKERS = int(os.environ.get("LITE_JOB_MAX_WORKERS", "4"))

# How long (seconds) a finished job's result is kept for collection
# via GET /api/v1/jobs/{job_id} before being discarded. Default 1 hour.
JOB_RESULT_TTL = int(os.environ.get("LITE_JOB_RESULT_TTL", str(60 * 60)))

# Timeout (seconds) for uploading one result file to a presigned PUT URL
# (a mosaic's outputs). Generous: a merged mosaic can be gigabytes.
UPLOAD_TIMEOUT = float(os.environ.get("LITE_UPLOAD_TIMEOUT", "1800"))

# How many times to try uploading a result file from scratch - the first,
# plus this many retries - if the connection drops, or the bucket answers
# with a server error (e.g. a transient 504), before it's done, and how
# long to wait between tries. Not retried for a client error (4xx, e.g. an
# expired presigned URL): trying again won't fix that.
UPLOAD_RETRIES = int(os.environ.get("LITE_UPLOAD_RETRIES", "3"))
UPLOAD_RETRY_DELAY = float(os.environ.get("LITE_UPLOAD_RETRY_DELAY", "2"))

# How many of a mosaic's tiles convert at once, within its one job.
MOSAIC_TILE_WORKERS = int(os.environ.get("LITE_MOSAIC_TILE_WORKERS", "2"))

# Rendering raster PMTiles: how many blocks of tiles are drawn at once, 
# and how many times a block's read from the VRT's
# sources is tried before the job fails.
RASTER_TILE_WORKERS = int(
    os.environ.get("LITE_RASTER_TILE_WORKERS", str(os.cpu_count() or 2))
)
RASTER_TILE_ATTEMPTS = int(os.environ.get("LITE_RASTER_TILE_ATTEMPTS", "3"))

# Calling a job's client back (a request's `callback`, see app/callbacks.py):
# how long one POST may take, how many more times a done/failed one is tried
# if it doesn't get through (waiting CALLBACK_RETRY_DELAY, doubling, at most
# a minute, in between: about 10 minutes in all by default), and how often at
# most a job reports its progress.
CALLBACK_TIMEOUT = float(os.environ.get("LITE_CALLBACK_TIMEOUT", "10"))
CALLBACK_RETRIES = int(os.environ.get("LITE_CALLBACK_RETRIES", "12"))
CALLBACK_RETRY_DELAY = float(os.environ.get("LITE_CALLBACK_RETRY_DELAY", "2"))
CALLBACK_PROGRESS_INTERVAL = float(
    os.environ.get("LITE_CALLBACK_PROGRESS_INTERVAL", "10")
)
# The longest a running job goes without calling back: through a long step
# with no new progress to report (one big ogr2ogr, say), it sends what it
# last reported again - so the client knows it's still alive, and never
# mistakes it for lost. Keep it well under the client's own patience
# (CloudBench's CLOUDNATIVEGIS_CALLBACK_RECONCILE_AFTER, 120s by default).
CALLBACK_HEARTBEAT_INTERVAL = float(
    os.environ.get("LITE_CALLBACK_HEARTBEAT_INTERVAL", "60")
)
