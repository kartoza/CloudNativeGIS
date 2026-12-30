"""A raster dataset's VRT, and its low-resolution overview, from its COGs.

The COGs stay in the caller's bucket: only the start of each is read, for
its header, into a folder laid out like the bucket, so the VRT's paths are
relative to it. A COG's smallest overviews come right after its header, so
those same bytes usually hold the pixels the dataset's overview needs too.
"""

import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional, Tuple

import httpx

from app import jobs
from app.config import (
    DOWNLOAD_RETRIES,
    DOWNLOAD_RETRY_DELAY,
    DOWNLOAD_TIMEOUT,
    TMP_DIR,
)
from app.errors import ConversionError
from app.utils.redact import redact_urls
from app.utils.upload import upload_file

logger = logging.getLogger(__name__)

# How much of the start of a COG is read for its header. Its IFDs come
# first, but a very large raster's have long tile-offset arrays: what GDAL
# can't read whole is read again, bigger.
# The first read is enough for a small overview's pixels as well.
HEADER_READS = (512 << 10, 4 << 20, 64 << 20, 256 << 20)
# Mostly waiting for the bucket.
HEADER_WORKERS = 32
# An overview needing more pixels read than this is left out: the COGs lack
# the overviews that make it cheap.
OVERVIEW_READ_MAX_PIXELS = 500_000_000
OVERVIEW_TIMEOUT = 1800


def _report(job_id: Optional[str], detail: str, progress: float) -> None:
    if job_id:
        jobs.update_detail(job_id, detail, progress=progress)


def _read_start(
    client: httpx.Client, url: str, path: str, length: int
) -> int:
    """Write the first `length` bytes of `url` to `path`; how many it had."""
    for attempt in range(1, DOWNLOAD_RETRIES + 1):
        try:
            with client.stream(
                "GET", url, headers={"Range": f"bytes=0-{length - 1}"}
            ) as response:
                if response.status_code >= 500:
                    response.raise_for_status()
                if response.status_code >= 400:
                    raise ConversionError(
                        400,
                        f"Failed to read {redact_urls(url)}: "
                        f"HTTP {response.status_code}",
                    )
                size = 0
                with open(path, "wb") as f:
                    for chunk in response.iter_bytes():
                        # A server ignoring Range sends the whole file.
                        chunk = chunk[: length - size]
                        f.write(chunk)
                        size += len(chunk)
                        if size >= length:
                            break
                return size
        except httpx.HTTPError as e:
            if attempt == DOWNLOAD_RETRIES:
                raise ConversionError(
                    502, redact_urls(f"Failed to read {url}: {e}")
                )
            time.sleep(DOWNLOAD_RETRY_DELAY)
    raise AssertionError("unreachable")


def read_header(client: httpx.Client, source: dict, folder: str) -> dict:
    """Fetch a source's header into `folder`; its `gdalinfo -json`."""
    path = os.path.join(folder, source["name"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    error = ""
    for length in HEADER_READS:
        size = _read_start(client, source["url"], path, length)
        result = subprocess.run(
            ["gdalinfo", "-json", path],
            capture_output=True,
            text=True,
            env={**os.environ, "GDAL_PAM_ENABLED": "NO"},
        )
        whole = size < length
        # Cut short, GDAL may still open it, complaining of an overview.
        if result.returncode == 0 and (whole or "ERROR" not in result.stderr):
            return json.loads(result.stdout)
        error = result.stderr.strip()[-300:]
        if whole:
            break
    raise ConversionError(400, f"Could not read {source['name']}: {error}")


def _crs(header: dict) -> str:
    return header.get("coordinateSystem", {}).get("wkt", "")


def _signature(header: dict) -> tuple:
    """Return what rasters must share to be in one VRT: CRS and bands."""
    types = tuple(band.get("type") for band in header.get("bands", []))
    return _crs(header), types


def _crs_label(header: dict) -> str:
    match = re.search(r'ID\["EPSG",(\d+)\]\]\s*$', _crs(header))
    return f"EPSG:{match.group(1)}" if match else "a different CRS"


def _why_unlike(header: dict, reference: dict) -> str:
    crs, types = _signature(header)
    expected_crs, expected = _signature(reference)
    if not crs:
        return "no coordinate reference system"
    if crs != expected_crs:
        return f"in {_crs_label(header)}, not {_crs_label(reference)}"
    if len(types) != len(expected):
        return f"{len(types)} band(s), not {len(expected)}"
    return (
        f"data type {', '.join(map(str, types))}, "
        f"not {', '.join(map(str, expected))}"
    )


def group_alike(headers: List[dict]) -> Tuple[List[int], List[dict]]:
    """Return the most rasters that can share a VRT, and why others can't.

    By their place in `headers`: ([index], [{index, reason}]). The first
    group wins a tie.
    """
    groups: dict = {}
    for index, header in enumerate(headers):
        groups.setdefault(_signature(header), []).append(index)
    best = max(groups.values(), key=len)
    left_out = [
        {
            "index": index,
            "reason": _why_unlike(headers[index], headers[best[0]]),
        }
        for group in groups.values()
        if group is not best
        for index in group
    ]
    return best, left_out


def _level(header: dict, factor: int) -> Tuple[int, int, int]:
    """Return the smallest level with the detail 1/`factor` of it needs.

    (its number, width, height): -1 is the raster itself, then its
    overviews, as GDAL's OVERVIEW_LEVEL counts them.
    """
    width, height = header["size"]
    bands = header.get("bands") or [{}]
    levels = [(-1, width, height)]
    for number, overview in enumerate(bands[0].get("overviews", [])):
        levels.append((number, *overview["size"]))
    return min(
        (level for level in levels if level[1] * factor >= width),
        key=lambda level: level[1] * level[2],
    )


def _extract(start: str, url: str, level: int, output: str) -> None:
    """Save one of a COG's levels: from its `start` if it's in there."""
    options = ["-q", "-co", "COMPRESS=ZSTD", "-co", "ZSTD_LEVEL=1"]
    if level >= 0:
        options += ["-oo", f"OVERVIEW_LEVEL={level}"]
    env = {
        **os.environ,
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "GDAL_PAM_ENABLED": "NO",
        "GDAL_HTTP_MAX_RETRY": "3",
        "GDAL_HTTP_RETRY_DELAY": "1",
    }
    result = subprocess.run(
        ["gdal_translate", *options, start, output],
        capture_output=True,
        text=True,
        timeout=OVERVIEW_TIMEOUT,
        env=env,
    )
    if result.returncode or "ERROR" in result.stderr:
        subprocess.run(
            ["gdal_translate", *options, f"/vsicurl/{url}", output],
            check=True,
            capture_output=True,
            text=True,
            timeout=OVERVIEW_TIMEOUT,
            env=env,
        )


def _read_from(source: ET.Element, path: str, scale: Tuple[float, float]):
    """Make a VRT's `source` read `path`, the same raster `scale` the size."""
    filename = source.find("SourceFilename")
    filename.text = path
    filename.set("relativeToVRT", "0")
    properties = source.find("SourceProperties")
    if properties is not None:
        source.remove(properties)
    rect = source.find("SrcRect")
    for name, factor in zip(("xOff", "yOff", "xSize", "ySize"), scale * 2):
        rect.set(name, repr(float(rect.get(name)) * factor))


def _build_overview(
    vrt: str, urls: dict, headers: dict, max_size: int, output: str
) -> bool:
    """Draw the VRT at `max_size` pixels at most; False if not worth it.

    `urls` and `headers` are its sources', by name. The level each source
    is drawn from is saved first: reading them through the VRT, GDAL
    fetches each again for every strip of the output.
    """
    root = ET.parse(vrt).getroot()
    width = int(root.get("rasterXSize"))
    height = int(root.get("rasterYSize"))
    factor = math.ceil(max(width, height) / max_size)
    if factor < 2:
        return False
    levels = {name: _level(head, factor) for name, head in headers.items()}
    pixels = sum(width * height for _, width, height in levels.values())
    if pixels > OVERVIEW_READ_MAX_PIXELS:
        logger.warning("No overview: it would read %d pixels", pixels)
        return False
    folder = os.path.dirname(vrt)
    small = {name: f"{output}.{i}.tif" for i, name in enumerate(levels)}
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        list(
            pool.map(
                lambda name: _extract(
                    os.path.join(folder, name),
                    urls[name],
                    levels[name][0],
                    small[name],
                ),
                levels,
            )
        )
    for band in root.findall("VRTRasterBand"):
        for source in band:
            name = source.findtext("SourceFilename")
            if name is None:
                continue
            _, *size = levels[name]
            full = headers[name]["size"]
            scale = (size[0] / full[0], size[1] / full[1])
            _read_from(source, small[name], scale)
    reduced = f"{output}.vrt"
    ET.ElementTree(root).write(reduced)
    subprocess.run(
        [
            "gdal_translate",
            *("-of", "COG"),
            *("-outsize", str(math.ceil(width / factor))),
            str(math.ceil(height / factor)),
            *("-co", "COMPRESS=DEFLATE", "-co", "BLOCKSIZE=512"),
            *("-co", "BIGTIFF=IF_SAFER"),
            reduced,
            output,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=OVERVIEW_TIMEOUT,
        env={
            **os.environ,
            "GDAL_PAM_ENABLED": "NO",
            "GDAL_NUM_THREADS": "ALL_CPUS",
        },
    )
    return True


def _link_overview(vrt: str, filename: str) -> None:
    """Make `filename`, beside the VRT, every band's <Overview>.

    An explicit element: GDAL only finds a `.vrt.ovr` sidecar by listing
    the folder, which reading from a bucket usually turns off.
    """
    tree = ET.parse(vrt)
    bands = tree.getroot().findall("VRTRasterBand")
    for number, band in enumerate(bands, start=1):
        overview = ET.SubElement(band, "Overview")
        source = ET.SubElement(overview, "SourceFilename", relativeToVRT="1")
        source.text = filename
        element = ET.SubElement(overview, "SourceBand")
        element.text = band.get("band", str(number))
    ET.indent(tree)
    tree.write(vrt)


def _overview(
    folder: str,
    vrt: str,
    urls: dict,
    headers: dict,
    spec: dict,
    job_id: Optional[str],
) -> Optional[dict]:
    """Build, upload and link the overview; None without one (it's extra)."""
    output = os.path.join(folder, ".overview.tif")
    try:
        if not _build_overview(vrt, urls, headers, spec["maxSize"], output):
            return None
        sent = upload_file(
            output,
            spec["upload"]["url"],
            spec["upload"]["content_type"],
            job_id,
        )
    except (subprocess.SubprocessError, OSError, ConversionError) as e:
        reason = getattr(e, "stderr", None) or e
        logger.warning("No overview: %s", redact_urls(reason))
        return None
    _link_overview(vrt, spec["name"])
    return sent


def build(
    sources: List[dict],
    name: str,
    upload: dict,
    overview: Optional[dict] = None,
    job_id: Optional[str] = None,
) -> dict:
    """Build the VRT `name` of `sources`, and upload it.

    `sources` are [{name, url}]: each COG's path relative to the VRT, and
    where to read it. Those unlike most (CRS, bands, data type) are left
    out. `overview` {name, maxSize, minSources, upload} also makes a small
    COG of it all, uploaded first, which the VRT links.

    Returns {vrt: {size, sha256}, overview: {size, sha256} or None,
    covered: how many sources it has, leftOut: [{name, reason}]}.
    """
    os.makedirs(TMP_DIR, exist_ok=True)
    folder = tempfile.mkdtemp(dir=TMP_DIR)
    total = len(sources)
    try:
        headers = []
        with (
            httpx.Client(
                timeout=DOWNLOAD_TIMEOUT, follow_redirects=True
            ) as client,
            ThreadPoolExecutor(max_workers=HEADER_WORKERS) as pool,
        ):
            for header in pool.map(
                lambda source: read_header(client, source, folder), sources
            ):
                headers.append(header)
                if len(headers) % 20 == 0 or len(headers) == total:
                    _report(
                        job_id,
                        f"Reading the GeoTIFFs: {len(headers)}/{total}",
                        0.6 * len(headers) / total,
                    )
        covered, left_out = group_alike(headers)
        _report(job_id, "Building the VRT", 0.6)
        listing = os.path.join(folder, ".sources.txt")
        with open(listing, "w", encoding="utf-8") as f:
            f.writelines(f"{sources[index]['name']}\n" for index in covered)
        vrt = os.path.join(folder, name)
        result = subprocess.run(
            ["gdalbuildvrt", "-q", "-resolution", "highest"]
            + ["-input_file_list", listing, name],
            cwd=folder,
            capture_output=True,
            text=True,
        )
        if result.returncode or not os.path.exists(vrt):
            raise ConversionError(
                502, f"gdalbuildvrt failed: {result.stderr.strip()[-500:]}"
            )
        made = None
        if overview and len(covered) >= overview["minSources"]:
            _report(job_id, "Building the low-resolution overview", 0.65)
            made = _overview(
                folder,
                vrt,
                {source["name"]: source["url"] for source in sources},
                {sources[index]["name"]: headers[index] for index in covered},
                overview,
                job_id,
            )
        _report(job_id, "Uploading the VRT", 0.95)
        return {
            "vrt": upload_file(
                vrt, upload["url"], upload["content_type"], job_id
            ),
            "overview": made,
            "covered": len(covered),
            "leftOut": [
                {
                    "name": sources[item["index"]]["name"],
                    "reason": item["reason"],
                }
                for item in left_out
            ],
        }
    finally:
        shutil.rmtree(folder, ignore_errors=True)
