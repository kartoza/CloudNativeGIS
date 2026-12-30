"""A raster dataset's COGs -> its VRT (and overview) endpoint."""

import posixpath
from typing import List, Optional

from fastapi import APIRouter
from pydantic import BaseModel, Field, field_validator

from app import jobs
from app.callbacks import Callback
from app.routers.uploads import FileUpload
from app.services.raster_vrt import build

router = APIRouter()


def _inside(path: str) -> str:
    """Refuse a path that isn't a plain one, below the VRT's folder."""
    parts = path.split("/")
    if (
        posixpath.normpath(path) != path
        or path.startswith("/")
        or any(part.startswith(".") for part in parts)
        or any(ord(char) < 32 for char in path)
    ):
        raise ValueError("must be a relative path below the VRT's folder")
    return path


class Source(BaseModel):
    """One COG: its path relative to the VRT, and an http(s) URL of it."""

    name: str = Field(min_length=1)
    url: str = Field(pattern=r"^https?://")

    _check = field_validator("name")(_inside)


class Overview(BaseModel):
    """The low-resolution COG to make beside the VRT, for many sources."""

    name: str = Field(min_length=1, pattern=r"^[^/]+$")
    # Its longest side at most, in pixels.
    maxSize: int = Field(4096, ge=256, le=65536)
    # Fewer sources than this need none.
    minSources: int = Field(1, ge=1)
    upload: FileUpload

    _check = field_validator("name")(_inside)


class RasterVRTRequest(BaseModel):
    """Request body for the raster VRT endpoint."""

    name: str = Field(min_length=1, pattern=r"^[^/]+\.vrt$")
    sources: List[Source] = Field(min_length=1)
    upload: FileUpload
    overview: Optional[Overview] = None
    callback: Optional[Callback] = None

    _check = field_validator("name")(_inside)


@router.post("/api/v1/raster-vrt", status_code=202)
def create_raster_vrt(body: RasterVRTRequest):
    """Start building the VRT of a raster dataset's COGs.

    Returns a job id right away; poll GET /api/v1/jobs/{job_id}, whose
    `outputs` then give the uploaded VRT's and overview's size and
    SHA-256, how many sources it covers, and those left out, with why.
    """
    sources = [source.model_dump() for source in body.sources]
    overview = body.overview.model_dump() if body.overview else None

    def work(job_id: str) -> dict:
        outputs = build(
            sources, body.name, body.upload.model_dump(), overview, job_id
        )
        return {"files": [], "errors": [], "outputs": outputs}

    job_id = jobs.submit(work, callback=body.callback)
    return {
        "job_id": job_id,
        "status": "processing",
        **({"callback": "accepted"} if body.callback else {}),
    }
