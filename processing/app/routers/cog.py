"""TIFF/GeoPackage -> Cloud Optimized GeoTIFF (COG) conversion endpoint."""

from typing import List, Optional

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app import jobs
from app.callbacks import Callback
from app.routers.uploads import LayerUploads, deliver
from app.services.tiff_to_cog import convert

router = APIRouter()


class COGRequest(BaseModel):
    """Request body for the COG conversion endpoint."""

    source: str
    # GeoPackage only: which raster tables to include (omit/None to
    # include all). Each table is converted to its own COG file.
    tables: Optional[List[str]] = None
    thumbnail: bool = False
    create3857: bool = True
    # Floating-point rasters only: store with LERC, each value within this.
    maxZError: Optional[float] = Field(None, gt=0, le=1000)
    # Upload each raster's results here rather than keeping them to collect.
    uploads: Optional[List[LayerUploads]] = None
    # Call the client back as the job moves on (see app/callbacks.py).
    callback: Optional[Callback] = None


@router.post("/api/v1/cog", status_code=202)
def create_cog(body: COGRequest):
    """Start converting a TIFF or raster GeoPackage to COG(s).

    Accepts a URL, local path, or S3 URI. Returns a job id right away;
    poll GET /api/v1/jobs/{job_id} for status. With `uploads`, each
    raster's results go straight to those presigned URLs and the finished
    job reports them as `outputs`.
    """

    def work(job_id: str) -> dict:
        files, errors, workdir = convert(
            body.source,
            tables=body.tables,
            job_id=job_id,
            with_thumbnails=body.thumbnail,
            with_3857=body.create3857,
            max_z_error=body.maxZError,
        )
        return deliver(files, errors, workdir, body.uploads, job_id)

    job_id = jobs.submit(work, callback=body.callback)
    return {
        "job_id": job_id,
        "status": "processing",
        # Tells the client it will be called back (an older version
        # ignores `callback`, and the client polls instead).
        **({"callback": "accepted"} if body.callback else {}),
    }
