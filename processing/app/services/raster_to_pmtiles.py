"""A raster dataset (a VRT of COGs) -> one PMTiles of coloured image tiles."""

import errno
import io
import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Set, Tuple

import numpy as np
from PIL import Image
from pmtiles.tile import Compression, Entry, TileType, zxy_to_tileid
from pmtiles.writer import finalize_header

from app import jobs
from app.config import (
    RASTER_TILE_ATTEMPTS,
    RASTER_TILE_WORKERS,
    TMP_DIR,
)
from app.errors import ConversionError
from app.utils.redact import redact_urls

logger = logging.getLogger(__name__)

TILE_SIZE = 256
METATILE = 8
ORIGIN = 20037508.342789244
FORMATS = {
    "webp": (TileType.WEBP, "image/webp"),
    "png": (TileType.PNG, "image/png"),
}

DEDUPE_BELOW = 512

Tile = Tuple[int, int]


def _gdal_env() -> dict:
    return {
        **os.environ,
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "GDAL_PAM_ENABLED": "NO",
        "VSI_CACHE": "TRUE",
        "GDAL_HTTP_MULTIPLEX": "YES",
        "GDAL_HTTP_MAX_RETRY": "5",
        "GDAL_HTTP_RETRY_DELAY": "2",
        "GDAL_CACHEMAX": "256",
    }


def _run(cmd: list, **kwargs) -> str:
    try:
        result = subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            env=_gdal_env(),
            **kwargs,
        )
    except subprocess.CalledProcessError as e:
        error = e.stderr.strip() or f"exit status {e.returncode}"
        raise ConversionError(502, redact_urls(f"{cmd[0]} failed: {error}"))
    return result.stdout


def parse_ramp(
    stops: List[dict],
) -> Tuple[np.ndarray, np.ndarray]:
    """Return the ramp's values and their RGBA colours (0-255).

    `stops` are [{value, color: "#rrggbb" or "#rrggbbaa"}], values going up.
    """
    values = np.array([float(stop["value"]) for stop in stops])
    colours = []
    for stop in stops:
        hex_colour = stop["color"].lstrip("#")
        if len(hex_colour) == 6:
            hex_colour += "ff"
        colours.append(
            [int(hex_colour[i:i + 2], 16) for i in range(0, 8, 2)]
        )
    return values, np.array(colours, dtype=float)


def colourize(
    data: np.ndarray, values: np.ndarray, colours: np.ndarray, steps: bool
) -> np.ndarray:
    """Colour `data` through the ramp as RGBA (uint8); NaN is transparent."""
    rgba = np.zeros(data.shape + (4,), dtype=np.uint8)
    valid = np.isfinite(data)
    if not valid.any():
        return rgba
    picked = data[valid]
    if steps:
        index = np.searchsorted(values, picked, side="right") - 1
        rgba[valid] = colours[np.clip(index, 0, len(values) - 1)].astype(
            np.uint8
        )
    else:
        alpha = colours[:, 3:] / 255
        premultiplied = np.hstack([colours[:, :3] * alpha, colours[:, 3:]])
        blended = np.stack(
            [
                np.interp(picked, values, premultiplied[:, channel])
                for channel in range(4)
            ],
            axis=-1,
        )
        opacity = blended[:, 3:] / 255
        blended[:, :3] = np.divide(
            blended[:, :3],
            opacity,
            out=np.zeros_like(blended[:, :3]),
            where=opacity > 0,
        )
        rgba[valid] = blended.clip(0, 255).round().astype(np.uint8)
    return rgba


def tile_metres(zoom: int) -> float:
    """Return the width of one tile at `zoom`, in EPSG:3857 metres."""
    return 2 * ORIGIN / (1 << zoom)


def _tile_range(
    bbox: Tuple[float, float, float, float], zoom: int
) -> Tuple[int, int, int, int]:
    """Return the tiles (x0, y0, x1, y1, inclusive) a 3857 bbox touches."""
    size = tile_metres(zoom)
    last = (1 << zoom) - 1
    minx, miny, maxx, maxy = bbox

    def clamp(value: float) -> int:
        return min(max(int(math.floor(value)), 0), last)

    return (
        clamp((minx + ORIGIN) / size),
        clamp((ORIGIN - maxy) / size),
        clamp((maxx + ORIGIN) / size),
        clamp((ORIGIN - miny) / size),
    )


def source_footprints(
    vrt_path: str,
) -> List[Tuple[float, float, float, float]]:
    """Return each VRT source's EPSG:3857 bbox, from its place in the VRT."""
    root = ET.parse(vrt_path).getroot()
    rects = []
    for band in root.findall("VRTRasterBand")[:1]:
        for source in band:
            rect = source.find("DstRect")
            if rect is None:
                continue
            x, y = float(rect.get("xOff")), float(rect.get("yOff"))
            w, h = float(rect.get("xSize")), float(rect.get("ySize"))
            rects.append([(x, y), (x + w, y), (x, y + h), (x + w, y + h)])
    if not rects:
        raise ConversionError(400, "The VRT lists no source rasters.")
    points = "\n".join(f"{px} {py}" for rect in rects for px, py in rect)
    output = _run(
        ["gdaltransform", "-t_srs", "EPSG:3857", vrt_path],
        input=points + "\n",
    )
    coords = [
        tuple(float(v) for v in line.split()[:2])
        for line in output.splitlines()
        if line.strip()
    ]
    if len(coords) != 4 * len(rects):
        raise ConversionError(
            502, "gdaltransform didn't place every source raster."
        )
    footprints = []
    for i in range(len(rects)):
        corners = coords[4 * i:4 * i + 4]
        xs = [c[0] for c in corners]
        ys = [c[1] for c in corners]
        footprints.append((min(xs), min(ys), max(xs), max(ys)))
    return footprints


def metatiles(
    footprints: List[Tuple[float, float, float, float]], zoom: int
) -> List[Tile]:
    """Return the METATILE blocks at `zoom` any footprint touches, by row."""
    blocks: Set[Tile] = set()
    for bbox in footprints:
        x0, y0, x1, y1 = _tile_range(bbox, zoom)
        for bx in range(x0 // METATILE, x1 // METATILE + 1):
            for by in range(y0 // METATILE, y1 // METATILE + 1):
                blocks.add((bx, by))
    return sorted(blocks, key=lambda block: (block[1], block[0]))


class TileStore:
    """The rendered tiles, appended to one file as they're drawn.

    `levels[z][(x, y)]` is a tile's (offset, length) in the file. Safe to
    add to from several threads, and to read a zoom once it's drawn.
    """

    def __init__(self, path: str):
        """Start an empty store in a new file at `path`."""
        self.path = path
        self.size = 0
        self.contents = 0
        self.levels: Dict[int, Dict[Tile, Tuple[int, int]]] = {}
        self._small: Dict[bytes, int] = {}
        self._lock = threading.Lock()
        self._fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)

    def put(self, z: int, x: int, y: int, data: bytes) -> None:
        """Add tile z/x/y."""
        small = len(data) < DEDUPE_BELOW
        with self._lock:
            offset = self._small.get(data) if small else None
            if offset is None:
                offset = self.size
                view = memoryview(data)
                while view:
                    view = view[os.write(self._fd, view):]
                self.size += len(data)
                self.contents += 1
                if small:
                    self._small[data] = offset
            self.levels.setdefault(z, {})[(x, y)] = (offset, len(data))

    def get(self, z: int, x: int, y: int) -> bytes:
        """Return tile z/x/y."""
        offset, length = self.levels[z][(x, y)]
        return os.pread(self._fd, length, offset)

    def close(self) -> None:
        """Close the file (it stays on disk)."""
        os.close(self._fd)


def encode(rgba: np.ndarray, fmt: str) -> bytes:
    """Encode an RGBA tile as `fmt` (lossless)."""
    buffer = io.BytesIO()
    image = Image.fromarray(rgba, "RGBA")
    if fmt == "webp":
        image.save(buffer, "WEBP", lossless=True, method=4)
    else:
        image.save(buffer, "PNG", compress_level=6)
    return buffer.getvalue()


def _warp_block(
    vrt_path: str, zoom: int, block: Tile, scratch: str
) -> Tuple[np.ndarray, int, int]:
    """Warp the VRT's values over a block of tiles: (data, cols, rows)."""
    size = tile_metres(zoom)
    count = 1 << zoom
    bx, by = block
    x0, y0 = bx * METATILE, by * METATILE
    cols = min(METATILE, count - x0)
    rows = min(METATILE, count - y0)
    minx = -ORIGIN + x0 * size
    maxy = ORIGIN - y0 * size
    maxx = minx + cols * size
    miny = maxy - rows * size
    width, height = cols * TILE_SIZE, rows * TILE_SIZE
    output = os.path.join(scratch, f"{zoom}_{bx}_{by}.tif")
    command = [
        "gdalwarp",
        "-q",
        "-overwrite",
        *("-t_srs", "EPSG:3857"),
        *("-te", repr(minx), repr(miny), repr(maxx), repr(maxy)),
        *("-ts", str(width), str(height)),
        *("-r", "average"),
        *("-ot", "Float32"),
        *("-dstnodata", "nan"),
        *("-b", "1"),
        *("-of", "GTiff", "-co", "COMPRESS=NONE", "-co", "TILED=NO"),
        vrt_path,
        output,
    ]
    try:
        for attempt in range(1, RASTER_TILE_ATTEMPTS + 1):
            try:
                _run(command)
                break
            except ConversionError:
                if attempt == RASTER_TILE_ATTEMPTS:
                    raise
                logger.warning(
                    "Warping block %s at zoom %d failed, trying again",
                    block,
                    zoom,
                )
        with Image.open(output) as image:
            data = np.array(image, dtype=np.float32)
    finally:
        if os.path.exists(output):
            os.remove(output)
    return data, cols, rows


def render_block(
    vrt_path: str,
    zoom: int,
    block: Tile,
    ramp: Tuple[np.ndarray, np.ndarray],
    steps: bool,
    fmt: str,
    store: TileStore,
    scratch: str,
) -> int:
    """Warp, colour and store one block's tiles; how many weren't empty."""
    data, cols, rows = _warp_block(vrt_path, zoom, block, scratch)
    if not np.isfinite(data).any():
        return 0
    rgba = colourize(data, ramp[0], ramp[1], steps)
    written = 0
    for j in range(rows):
        for i in range(cols):
            top, left = j * TILE_SIZE, i * TILE_SIZE
            tile = rgba[top:top + TILE_SIZE, left:left + TILE_SIZE]
            if not tile[..., 3].any():
                continue
            x, y = block[0] * METATILE + i, block[1] * METATILE + j
            store.put(zoom, x, y, encode(tile, fmt))
            written += 1
    return written


def render_parent(
    store: TileStore, zoom: int, parent: Tile, children: Dict[Tile, tuple],
    fmt: str,
) -> bool:
    """Draw tile `parent` at `zoom` from its children at zoom + 1."""
    canvas = Image.new("RGBa", (2 * TILE_SIZE, 2 * TILE_SIZE))
    px, py = parent
    drawn = False
    for dx in (0, 1):
        for dy in (0, 1):
            child = (2 * px + dx, 2 * py + dy)
            if child not in children:
                continue
            data = store.get(zoom + 1, *child)
            with Image.open(io.BytesIO(data)) as image:
                canvas.paste(
                    image.convert("RGBA").convert("RGBa"),
                    (dx * TILE_SIZE, dy * TILE_SIZE),
                )
            drawn = True
    if not drawn:
        return False
    tile = canvas.resize((TILE_SIZE, TILE_SIZE), Image.BOX).convert("RGBA")
    rgba = np.asarray(tile)
    if not rgba[..., 3].any():
        return False
    store.put(zoom, px, py, encode(rgba, fmt))
    return True


def _lonlat(x: float, y: float) -> Tuple[float, float]:
    lon = x / ORIGIN * 180
    lat = math.degrees(
        2 * math.atan(math.exp(y / ORIGIN * math.pi)) - math.pi / 2
    )
    return lon, lat


def _bounds(
    footprints: List[Tuple[float, float, float, float]],
) -> Tuple[float, float, float, float]:
    minx = min(f[0] for f in footprints)
    miny = min(f[1] for f in footprints)
    maxx = max(f[2] for f in footprints)
    maxy = max(f[3] for f in footprints)
    west, south = _lonlat(minx, miny)
    east, north = _lonlat(maxx, maxy)
    return west, south, east, north


def _center_zoom(
    footprints: List[Tuple[float, float, float, float]],
    min_zoom: int,
    max_zoom: int,
) -> int:
    width = max(f[2] for f in footprints) - min(f[0] for f in footprints)
    height = max(f[3] for f in footprints) - min(f[1] for f in footprints)
    extent = max(width, height, 1.0)
    return min(max(int(math.log2(2 * ORIGIN / extent)), min_zoom), max_zoom)


def pack(store: TileStore, head: str, header: dict, metadata: dict) -> int:
    """Write the PMTiles' header and directories to `head`; the tile count.

    The PMTiles is `head` followed by the store's file, its tile data as
    drawn (not in tile id order: unclustered). Empties `store.levels`.
    """
    entries: List[Entry] = []
    count = 0
    for z in sorted(store.levels):
        tiles = store.levels.pop(z)
        count += len(tiles)
        for tile_id, (offset, length) in sorted(
            (zxy_to_tileid(z, x, y), where) for (x, y), where in tiles.items()
        ):
            last = entries[-1] if entries else None
            if (
                last is not None
                and last.offset == offset
                and tile_id == last.tile_id + last.run_length
            ):
                last.run_length += 1
            else:
                entries.append(Entry(tile_id, offset, length, 1))
        del tiles
    parts = finalize_header(
        header, count, entries, store.contents, metadata, False, store.size
    )
    with open(head, "wb") as f:
        for part in parts:
            f.write(part)
    return count


def render(
    vrt: str,
    color_ramp: List[dict],
    steps: bool,
    min_zoom: int,
    max_zoom: int,
    fmt: str,
    name: str,
    job_id: Optional[str] = None,
) -> Tuple[List[str], str, dict]:
    """Render the VRT `vrt` (its XML) to PMTiles.

    Returns (the files that make up the PMTiles, in order - see pack - their
    workdir - the caller removes it - and info: tile count, bounds, zooms,
    format).
    """
    if fmt not in FORMATS:
        raise ConversionError(400, f"Unknown tile format {fmt!r}.")
    if min_zoom > max_zoom:
        raise ConversionError(400, "minZoom is above maxZoom.")
    os.makedirs(TMP_DIR, exist_ok=True)
    workdir = tempfile.mkdtemp(dir=TMP_DIR)
    try:
        return _render(
            workdir,
            vrt,
            color_ramp,
            steps,
            min_zoom,
            max_zoom,
            fmt,
            name,
            job_id,
        )
    except OSError as e:
        shutil.rmtree(workdir, ignore_errors=True)
        if e.errno == errno.ENOSPC:
            raise ConversionError(
                507, "The disk filled up rendering the tiles."
            )
        raise
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise


def _report(job_id: Optional[str], detail: str, progress: float) -> None:
    logger.info("Job %s: %s", job_id, detail)
    if job_id:
        jobs.update_detail(job_id, detail, progress=progress)


def _render(
    workdir: str,
    vrt: str,
    color_ramp: List[dict],
    steps: bool,
    min_zoom: int,
    max_zoom: int,
    fmt: str,
    name: str,
    job_id: Optional[str],
) -> Tuple[List[str], str, dict]:
    vrt_path = os.path.join(workdir, "source.vrt")
    with open(vrt_path, "w", encoding="utf-8") as f:
        f.write(vrt)
    scratch = os.path.join(workdir, "scratch")
    os.makedirs(scratch)
    ramp = parse_ramp(color_ramp)
    footprints = source_footprints(vrt_path)
    store = TileStore(os.path.join(workdir, "tiles.bin"))
    try:
        _draw(
            store,
            vrt_path,
            footprints,
            ramp,
            steps,
            min_zoom,
            max_zoom,
            fmt,
            scratch,
            job_id,
        )
    finally:
        store.close()
    shutil.rmtree(scratch, ignore_errors=True)

    west, south, east, north = _bounds(footprints)
    center_zoom = _center_zoom(footprints, min_zoom, max_zoom)
    tile_type, media_type = FORMATS[fmt]
    header = {
        "tile_type": tile_type,
        "tile_compression": Compression.NONE,
        "min_lon_e7": int(west * 1e7),
        "min_lat_e7": int(south * 1e7),
        "max_lon_e7": int(east * 1e7),
        "max_lat_e7": int(north * 1e7),
        "center_zoom": center_zoom,
        "center_lon_e7": int((west + east) / 2 * 1e7),
        "center_lat_e7": int((south + north) / 2 * 1e7),
    }
    metadata = {
        "name": name,
        "type": "overlay",
        "format": fmt,
        "minzoom": min_zoom,
        "maxzoom": max_zoom,
        "bounds": f"{west},{south},{east},{north}",
        "colorRamp": color_ramp,
        "steps": steps,
    }
    head = os.path.join(workdir, "head.bin")
    _report(job_id, "Indexing the tiles", 0.85)
    count = pack(store, head, header, metadata)
    info = {
        "tiles": count,
        "bounds": [west, south, east, north],
        "minZoom": min_zoom,
        "maxZoom": max_zoom,
        "format": fmt,
        "mediaType": media_type,
    }
    return [head, store.path], workdir, info


def _draw(
    store: TileStore,
    vrt_path: str,
    footprints: List[Tuple[float, float, float, float]],
    ramp: Tuple[np.ndarray, np.ndarray],
    steps: bool,
    min_zoom: int,
    max_zoom: int,
    fmt: str,
    scratch: str,
    job_id: Optional[str],
) -> None:
    blocks = metatiles(footprints, max_zoom)
    _report(job_id, f"Rendering zoom {max_zoom}: 0/{len(blocks)} blocks", 0)
    drawn = 0
    with ThreadPoolExecutor(max_workers=RASTER_TILE_WORKERS) as pool:
        futures = [
            pool.submit(
                render_block,
                vrt_path,
                max_zoom,
                block,
                ramp,
                steps,
                fmt,
                store,
                scratch,
            )
            for block in blocks
        ]
        for done, future in enumerate(futures, start=1):
            drawn += future.result()
            if done % 10 == 0 or done == len(futures):
                _report(
                    job_id,
                    f"Rendering zoom {max_zoom}: {done}/{len(blocks)} blocks",
                    0.75 * done / len(blocks),
                )
    if not drawn:
        raise ConversionError(
            400, "Nothing to draw: every pixel is nodata or outside the ramp."
        )

    zooms = list(range(max_zoom - 1, min_zoom - 1, -1))
    for index, zoom in enumerate(zooms):
        children = store.levels.get(zoom + 1, {})
        parents = sorted({(x // 2, y // 2) for x, y in children})
        _report(
            job_id,
            f"Drawing zoom {zoom}: {len(parents)} tiles",
            0.75 + 0.1 * index / max(len(zooms), 1),
        )
        with ThreadPoolExecutor(max_workers=RASTER_TILE_WORKERS) as pool:
            list(
                pool.map(
                    lambda parent: render_parent(
                        store, zoom, parent, children, fmt
                    ),
                    parents,
                )
            )
