# CloudNativeGIS Lite

A standalone, database-free service that converts:

- a shapefile (zipped `.shp`/`.shx`/`.dbf`/...) or GeoPackage into a
  [PMTiles](https://github.com/protomaps/PMTiles) file (web-map tiles, via
  `ogr2ogr` and `tippecanoe`) plus a
  [GeoParquet](https://geoparquet.org) 1.1 file (the full data, in the
  source's own CRS) per vector layer. The GeoParquet is zstd-compressed,
  bbox-sorted, and carries a bbox covering column, as the
  [Portolan spec](https://github.com/portolan-sdi/portolan-spec) requires.
- a TIFF into a Cloud Optimized GeoTIFF (COG), using `gdal_translate`.

No Django, no PostGIS — just an HTTP API wrapped in a single Docker
container. It's built on the official `ghcr.io/osgeo/gdal` "full" image,
since GDAL's (Geo)Parquet driver needs Arrow.

## Build

```bash
docker build -t cloudnativegis-processing processing/
```

Or with docker compose via the Makefile in this folder. Settings live in
`processing/.env` (created from `.env.template` on first `make up`/`make run`;
all variables are documented there). Variables on the command line win,
e.g. `make build TAG=dev`.

```bash
cd processing
make build        # docker compose build -> $IMAGE:$TAG (cloudnativegis-processing:latest)
make up           # start in background on $PORT, $DATA_DIR mounted at /data
make run          # same, in the foreground
make logs         # follow logs
make shell        # bash inside the running container
make down         # stop
make smoke-test   # run $IMAGE:$TAG and wait for /health (used by CI)
make clean        # stop and remove the image
```

## Run

```bash
docker run --rm -p 8000:8000 cloudnativegis-processing
```

To convert a shapefile from a local path instead of a URL, mount it into
the container and pass the in-container absolute path as `source`:

```bash
docker run --rm -p 8000:8000 -v /host/data:/data cloudnativegis-processing
```

## Usage

Health check:

```bash
curl http://localhost:8000/health
```

Conversions run as background jobs, since shapefile/TIFF processing
can take a while: `POST /api/v1/pmtiles` or `/api/v1/cog` returns
immediately with a `job_id`, which you poll until it's done, then
collect the result. There's no Celery/broker involved — jobs run in a
thread pool inside the same process, so job state doesn't survive a
container restart and isn't shared across multiple replicas.

1. Submit the job:

    ```bash
    curl -X POST http://localhost:8000/api/v1/pmtiles \
        -H "Content-Type: application/json" \
        -d '{"source": "/data/my-shapefile.zip"}'
    # => {"job_id": "...", "status": "processing"}  (HTTP 202)
    ```

2. Poll its status:

    ```bash
    curl http://localhost:8000/api/v1/jobs/<job_id>
    ```

    - Still running: `{"job_id": "...", "status": "processing"}`
    - Failed: `{"job_id": "...", "status": "failed", "detail": "..."}`,
      with the same HTTP status the conversion would have returned
      (400 for bad/invalid input, 502 if `ogr2ogr`/`tippecanoe`/
      `gdal_translate` fail).
    - Done (streamed result): `{"job_id": "...", "status": "done", "result_url": "/api/v1/jobs/<job_id>/result"}`
    - Done (uploaded to S3, see `destination` below): `{"job_id": "...", "status": "done", "stored": "s3://..."}`

3. If `result_url` was given, fetch the file — this also discards the
   job and its temp files:

    ```bash
    curl http://localhost:8000/api/v1/jobs/<job_id>/result -o output.pmtiles
    ```

A finished job whose result is never collected is discarded
automatically after `LITE_JOB_RESULT_TTL` seconds (default 1 hour), so
temp files don't accumulate if a caller never polls.

`source` may be an `http(s)://` URL, an in-container local path, or an
`s3://bucket/key` reference — the server uses its own configured S3
credentials, so no bucket credentials need to be shared with the
caller:

```bash
curl -X POST http://localhost:8000/api/v1/pmtiles \
    -H "Content-Type: application/json" \
    -d '{"source": "s3://my-bucket/path/to/shapefile.zip"}'
```

...or directly to a loose `.shp` object — cng-lite lists and bundles
the sibling `.shx`/`.dbf`/etc. files sharing the same base name in the
same S3 "directory":

```bash
curl -X POST http://localhost:8000/api/v1/pmtiles \
    -H "Content-Type: application/json" \
    -d '{"source": "s3://my-bucket/path/to/shapefile.shp"}'
```

A non-S3 `source` must point to a `.zip` archive containing a complete
`.shp`/`.shx`/`.dbf` set.

By default the finished result is left for you to collect via
`result_url`. To have cng-lite upload it to S3 instead (e.g. writing
back into the same bucket), pass `destination` as an `s3://bucket/key`
URI — the job's `done` status then reports `stored` instead of a
`result_url`:

```bash
curl -X POST http://localhost:8000/api/v1/pmtiles \
    -H "Content-Type: application/json" \
    -d '{
          "source": "s3://my-bucket/path/to/shapefile.shp",
          "destination": "s3://my-bucket/path/to/shapefile.pmtiles"
        }'
```

### TIFF -> COG

Same request/job shape as `/api/v1/pmtiles`, on `/api/v1/cog`. `source`
may be a local path, an http(s) URL, or an `s3://bucket/key` reference
to a single TIFF object; `destination` works the same way:

```bash
curl -X POST http://localhost:8000/api/v1/cog \
    -H "Content-Type: application/json" \
    -d '{"source": "s3://my-bucket/path/to/raster.tif"}'
# => {"job_id": "...", "status": "processing"}

curl http://localhost:8000/api/v1/jobs/<job_id>
# => {"job_id": "...", "status": "done", "result_url": "/api/v1/jobs/<job_id>/result"}

curl http://localhost:8000/api/v1/jobs/<job_id>/result -o output_cog.tif
```

COGs are ZSTD-compressed (lossless). With `"maxZError": 0.001`, a
floating-point raster is stored with LERC instead, every value within
0.001 of the original — much smaller, but no longer bit-exact. Integer
rasters stay lossless. A COG stored that way has `maxZError` in its `info`.

### Uploading results straight to a bucket

`/api/v1/pmtiles` and `/api/v1/cog` can upload their results themselves
instead of keeping them for `/api/v1/jobs/{job_id}/result/...`: give
`uploads`, a presigned PUT URL per layer and role, and each file goes
straight to the caller's bucket (without this service holding its
credentials). `layer` names a GeoPackage layer or raster table as
requested; omit it for a shapefile or a TIFF. Roles are `data`
(GeoParquet / COG), `visual` (PMTiles / EPSG:3857 COG) and `thumbnail`;
`content_type` is the one each URL was signed for, sent as is.

```bash
curl -X POST http://localhost:8000/api/v1/pmtiles \
    -H "Content-Type: application/json" \
    -d '{
      "source": "<presigned GET>",
      "thumbnail": true,
      "uploads": [{"files": {
        "data": {"url": "<presigned PUT>", "content_type": "application/vnd.apache.parquet"},
        "visual": {"url": "<presigned PUT>", "content_type": "application/vnd.pmtiles"},
        "thumbnail": {"url": "<presigned PUT>", "content_type": "image/png"}
      }}]
    }'

curl http://localhost:8000/api/v1/jobs/<job_id>
# => {"status": "done", "results": [], "errors": [], "outputs": {"layers": [
#      {"files": {"data": {"size": ..., "sha256": "...", "info": {...}}, ...}}]}}
```

Nothing is kept to collect: the job's workdir goes once its uploads are
done. A converted layer the caller gave no URLs for is listed in `errors`.

### GeoTIFF tiles -> mosaic

`/api/v1/mosaic` turns several GeoTIFF tiles into one mosaic in a single
job: every tile becomes a COG, then the tiles together get a GDAL VRT
(tile paths relative to it: `<tile id>/<tile id>.tif`), a web rendering
(one merged EPSG:3857 COG with embedded statistics, or each tile's own
EPSG:3857 COG when `merged` is omitted) and a PNG thumbnail. Tiles convert
in parallel (`LITE_MOSAIC_TILE_WORKERS`).

Unlike the other endpoints, nothing is kept for download: every output is
uploaded to the presigned PUT URL given for it, so the files go straight
to the caller's bucket (without this service holding its credentials).
The finished job reports each file's `size` and `sha256`, and each tile's
WGS84 `bbox`, under `outputs`:

```bash
curl -X POST http://localhost:8000/api/v1/mosaic \
    -H "Content-Type: application/json" \
    -d '{
      "tiles": [
        {"id": "tile-1", "source": "<presigned GET>", "data_upload": "<presigned PUT>"},
        {"id": "tile-2", "source": "<presigned GET>", "data_upload": "<presigned PUT>"}
      ],
      "vrt": {"name": "dem.vrt", "upload": "<presigned PUT>"},
      "merged": {"name": "dem_3857.tif", "upload": "<presigned PUT>"},
      "thumbnail": {"upload": "<presigned PUT>"}
    }'
# => {"job_id": "...", "status": "processing"}

curl http://localhost:8000/api/v1/jobs/<job_id>
# => {"status": "done", "results": [], "errors": [], "outputs": {
#      "tiles": [{"id": "tile-1", "bbox": [...], "data": {"size": ..., "sha256": "..."}}, ...],
#      "vrt": {...}, "merged": {...}, "thumbnail": {...}}}
```

Without `merged`, every tile also needs a `web_upload` for its EPSG:3857
COG (reported as its `web`). The tiles must share CRS, bands, data type
and nodata; the caller is expected to check that before submitting.

### Raster dataset -> VRT

`/api/v1/raster-vrt` builds the GDAL VRT of COGs already in the caller's
bucket, reading only the start of each, and uploads it. Each source's `name` is
its path relative to the VRT. Sources unlike most (CRS, bands, data type) are
left out. With `overview`, `minSources` or more also get one low-resolution COG
(its longest side at most `maxSize` pixels), which the VRT links.

```bash
curl -X POST http://localhost:8000/api/v1/raster-vrt \
  -H "Content-Type: application/json" \
  -d '{
        "name": "waterdepth.vrt",
        "sources": [{"name": "a/a.tif", "url": "<presigned GET URL>"}, ...],
        "upload": {"url": "<presigned PUT URL>", "content_type": "application/xml"},
        "overview": {"name": "waterdepth_overview.tif", "maxSize": 4096, "minSources": 50,
                     "upload": {"url": "<presigned PUT URL>", "content_type": "image/tiff"}}
      }'
# => {"job_id": "...", "status": "processing"}, whose outputs are then
#    {"vrt": {"size": ..., "sha256": "..."}, "overview": {...} or null,
#     "covered": 120, "leftOut": [{"name": "b/b.tif", "reason": "2 band(s), not 1"}]}
```

### Raster dataset -> PMTiles

`/api/v1/raster-pmtiles` draws a raster dataset - a GDAL VRT of COGs,
its sources readable from here (e.g. `/vsicurl/` presigned URLs) - as
one PMTiles of coloured 256x256 web mercator tiles. 
The VRT's first band is coloured with `colorRamp`. The top zoom is
warped from the VRT in blocks, in parallel, only where a source lies;
each zoom below is drawn from the tiles under it. The file goes to the
caller's multipart upload, one presigned URL per part; 
the caller completes the upload with the parts reported.

```bash
curl -X POST http://localhost:8000/api/v1/raster-pmtiles \
  -H "Content-Type: application/json" \
  -d '{
        "vrt": "<VRTDataset ...>...</VRTDataset>",
        "colorRamp": [{"value": 0, "color": "#c6dbef00"},
                      {"value": 0.5, "color": "#2171b5"},
                      {"value": 2, "color": "#08306b"}],
        "steps": false,
        "minZoom": 0, "maxZoom": 16, "format": "webp",
        "name": "waterdepth",
        "upload": {"partSize": 536870912, "parts": ["<part 1 URL>", "..."]}
      }'
# => {"job_id": "...", "status": "processing"}

curl http://localhost:8000/api/v1/jobs/<job_id>
# => {"status": "done", "results": [], "errors": [], "outputs": {"pmtiles": {
#      "size": ..., "sha256": "...", "parts": [{"partNumber": 1, "etag": "..."}],
#      "info": {"tiles": ..., "bounds": [...], "minZoom": 0, "maxZoom": 16, ...}}}}
```

The tiles are appended to one file as they're drawn, which goes into the
PMTiles as it is (unclustered): the disk needs about the PMTiles' size
free, and no inode per tile. Each tile takes some 300-500 bytes of memory. 
A job fails with 507 if the disk fills up, or if the file needs more parts than it was given.

## S3 / MinIO configuration

`s3://bucket/key` sources require these environment variables (unset by
default, so `s3://` sources are rejected until configured):

| Variable                | Required | Default       | Notes                                              |
|--------------------------|----------|---------------|-----------------------------------------------------|
| `S3_ACCESS_KEY_ID`       | yes      | —             |                                                       |
| `S3_SECRET_ACCESS_KEY`   | yes      | —             |                                                       |
| `S3_ENDPOINT_URL`        | no       | AWS default   | Set to your MinIO endpoint, e.g. `http://minio:9000` |
| `S3_REGION`              | no       | `us-east-1`   |                                                       |
| `S3_ADDRESSING_STYLE`    | no       | `path`        | `path` works for MinIO and AWS alike                 |
| `S3_PRESIGN_EXPIRY`      | no       | `300`         | Seconds the presigned URL stays valid                |

## Authentication

Every endpoint except `/health` requires `Authorization: Bearer <token>` if
`LITE_API_TOKEN` is set — left unset (the default), no auth is enforced, so
only run without it in local dev. This is a single static shared secret for
now (it never expires); CloudBench's Django backend sends it as
`CLOUDNATIVEGIS_API_TOKEN`.

| Variable         | Default | Notes                                            |
|------------------|---------|---------------------------------------------------|
| `LITE_API_TOKEN` | unset   | Required bearer token; unset disables auth entirely |

## Job configuration

| Variable                | Default | Notes                                                        |
|--------------------------|---------|---------------------------------------------------------------|
| `LITE_JOB_MAX_WORKERS`   | `4`     | Max conversions running concurrently in background threads    |
| `LITE_JOB_RESULT_TTL`    | `3600`  | Seconds a finished, uncollected job's result is kept before being discarded |
| `LITE_MOSAIC_TILE_WORKERS` | `2`   | Tiles of one mosaic converting at once, within its job        |
| `LITE_RASTER_TILE_WORKERS` | CPUs | Blocks of tiles a raster PMTiles draws at once |
| `LITE_RASTER_TILE_ATTEMPTS` | `3` | Tries at reading one block from the VRT's sources |
| `LITE_UPLOAD_TIMEOUT`    | `1800`  | Seconds allowed for uploading one output to its presigned URL |

Source files have no size limit: the disk `LITE_TMP_DIR` (default
`/tmp/cng-lite`) is on is the limit. A download is refused, or stopped,
before it would leave less than 10% of that disk (or 1 GB, if less) free
for the conversion's outputs and other jobs. Mount a volume there sized for
your largest files - about three times a file's size while it converts -
rather than leaving it on the container's own filesystem.

Example run against a local MinIO instance:

```bash
docker run --rm -p 8000:8000 \
    -e S3_ENDPOINT_URL=http://minio:9000 \
    -e S3_ACCESS_KEY_ID=minioadmin \
    -e S3_SECRET_ACCESS_KEY=minioadmin \
    --network minio-net \
    cloudnativegis-processing
```
