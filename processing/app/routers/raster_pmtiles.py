"""Raster dataset (a VRT of COGs) -> PMTiles of coloured tiles endpoint."""

import shutil
from typing import List, Literal, Optional

from fastapi import APIRouter
from pydantic import BaseModel, Field, model_validator

from app import jobs
from app.callbacks import Callback
from app.services.raster_to_pmtiles import render
from app.utils.upload import upload_multipart

router = APIRouter()


class RampStop(BaseModel):
    """One colour ramp stop: a value, and its colour (#rrggbb or #rrggbbaa)."""

    value: float
    color: str = Field(pattern=r"^#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$")


class MultipartUpload(BaseModel):
    """Where the PMTiles goes: presigned part URLs of a multipart upload.

    Part n (from 1) is `parts[n - 1]`; every part but the last is
    `partSize` bytes. The caller started the upload and completes it.
    """

    partSize: int = Field(ge=5 * 1024 * 1024)
    parts: List[str] = Field(min_length=1, max_length=10000)


class RasterPMTilesRequest(BaseModel):
    """Request body for the raster PMTiles endpoint."""

    vrt: str
    colorRamp: List[RampStop] = Field(min_length=2)
    steps: bool = False
    minZoom: int = Field(0, ge=0, le=24)
    maxZoom: int = Field(16, ge=0, le=24)
    format: Literal["webp", "png"] = "webp"
    name: str = ""
    upload: MultipartUpload
    callback: Optional[Callback] = None

    @model_validator(mode="after")
    def _check(self):
        if self.minZoom > self.maxZoom:
            raise ValueError("minZoom is above maxZoom")
        values = [stop.value for stop in self.colorRamp]
        if values != sorted(values) or len(set(values)) != len(values):
            raise ValueError("colorRamp values must go up")
        return self


@router.post("/api/v1/raster-pmtiles", status_code=202)
def create_raster_pmtiles(body: RasterPMTilesRequest):
    """Start rendering a raster dataset to PMTiles.

    Returns a job id right away; poll GET /api/v1/jobs/{job_id}, whose
    `outputs.pmtiles` then gives the file's size, SHA-256, the parts
    uploaded ({partNumber, etag}, to complete the upload with) and info.
    """
    ramp = [stop.model_dump() for stop in body.colorRamp]

    def work(job_id: str) -> dict:
        paths, workdir, info = render(
            body.vrt,
            ramp,
            body.steps,
            body.minZoom,
            body.maxZoom,
            body.format,
            body.name,
            job_id=job_id,
        )
        try:
            sent = upload_multipart(
                paths, body.upload.parts, body.upload.partSize, job_id
            )
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        return {
            "files": [],
            "errors": [],
            "outputs": {"pmtiles": {**sent, "info": info}},
        }

    job_id = jobs.submit(work, callback=body.callback)
    return {
        "job_id": job_id,
        "status": "processing",
        **({"callback": "accepted"} if body.callback else {}),
    }
