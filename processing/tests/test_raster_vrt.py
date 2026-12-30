"""The raster VRT service. Run: python -m unittest (needs GDAL)."""

import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import numpy
from PIL import Image
from pydantic import ValidationError

from app.routers.raster_vrt import RasterVRTRequest
from app.services import raster_vrt


class Bucket(BaseHTTPRequestHandler):
    """Serves `objects` {path: (etag, body)}, by Range as GDAL needs."""

    objects: dict = {}

    def log_message(self, *args):
        """Stay quiet."""

    def do_PUT(self):  # noqa: N802
        """Keep the object."""
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.objects[self.path.partition("?")[0]] = ('"put"', body)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):  # noqa: N802
        """Answer without the body."""
        _, body = self.objects[self.path.partition("?")[0]]
        self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()

    def do_GET(self):  # noqa: N802
        """Answer a part of the object."""
        _, body = self.objects[self.path.partition("?")[0]]
        first, _, last = self.headers.get("Range", "bytes=0-")[6:].partition(
            "-"
        )
        end = min(int(last or len(body)), len(body) - 1)
        part = body[int(first):end + 1]
        self.send_response(206)
        self.send_header(
            "Content-Range", f"bytes {first}-{end}/{len(body)}"
        )
        self.send_header("Content-Length", str(len(part)))
        self.end_headers()
        self.wfile.write(part)


def cog(path, x, value, epsg=28992):
    """Write a 600x600 COG of `value` at `x`."""
    subprocess.run(
        ["gdal_create", "-q", "-of", "COG", "-ot", "Float32"]
        + ["-burn", str(value)]
        + ["-outsize", "600", "600", "-a_srs", f"EPSG:{epsg}"]
        + ["-a_ullr", str(x), "600", str(x + 600), "0", path],
        check=True,
    )


class RasterVRTTest(unittest.TestCase):
    """Builds VRTs of COGs in a fake bucket."""

    def setUp(self):
        """Put three alike COGs, and one in another CRS, in the bucket."""
        Bucket.objects = {}
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = scratch.name
        with tempfile.TemporaryDirectory() as folder:
            for index, name in enumerate("abcd"):
                path = os.path.join(folder, f"{name}.tif")
                epsg = 28992 if name != "d" else 3857
                cog(path, 600 * index, index + 1, epsg)
                with open(path, "rb") as f:
                    Bucket.objects[f"/b/{name}.tif"] = ('"1"', f.read())
        server = ThreadingHTTPServer(("127.0.0.1", 0), Bucket)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}/b"

    def build(self, names="abcd", **overview):
        """Build the VRT of `names`."""
        spec = {
            "name": "out_overview.tif",
            "maxSize": 256,
            "minSources": 2,
            "upload": self.upload("out_overview.tif"),
            **overview,
        }
        return raster_vrt.build(
            [
                {"name": f"{n}/{n}.tif", "url": f"{self.base}/{n}.tif?ok&x=1"}
                for n in names
            ],
            "out.vrt",
            self.upload("out.vrt"),
            spec,
        )

    def upload(self, name):
        """Return where an output goes."""
        return {"url": f"{self.base}/{name}?ok", "content_type": "x/y"}

    def test_builds_the_vrt_and_overview(self):
        """Relative paths, the odd one left out, the overview linked."""
        built = self.build()
        self.assertEqual(built["covered"], 3)
        self.assertEqual(
            built["leftOut"],
            [{"name": "d/d.tif", "reason": "in EPSG:3857, not EPSG:28992"}],
        )
        vrt = Bucket.objects["/b/out.vrt"][1].decode()
        self.assertEqual(built["vrt"]["size"], len(vrt))
        self.assertIn('relativeToVRT="1">a/a.tif<', vrt)
        self.assertNotIn("d/d.tif", vrt)
        self.assertNotIn("http", vrt)
        self.assertIn('relativeToVRT="1">out_overview.tif<', vrt)
        overview = Bucket.objects["/b/out_overview.tif"][1]
        self.assertEqual(built["overview"]["size"], len(overview))
        # 1800x600 at an eighth, each COG at its place.
        path = os.path.join(self.folder, "overview.tif")
        with open(path, "wb") as f:
            f.write(overview)
        with Image.open(path) as image:
            self.assertEqual(image.size, (225, 75))
            row = numpy.array(image)[40]
        self.assertEqual([row[37], row[112], row[187]], [1, 2, 3])
        self.assertEqual(set(row), {1, 2, 3})

    def test_few_sources_need_no_overview(self):
        """Below minSources there's only the VRT."""
        built = self.build("ab", minSources=3)
        self.assertIsNone(built["overview"])
        self.assertNotIn(b"<Overview>", Bucket.objects["/b/out.vrt"][1])

    def test_a_failed_overview_leaves_the_vrt(self):
        """The overview is extra: without it the VRT still works."""
        with mock.patch.object(
            raster_vrt,
            "_build_overview",
            side_effect=subprocess.TimeoutExpired("gdal_translate", 1),
        ):
            built = self.build("ab")
        self.assertIsNone(built["overview"])
        self.assertIn("/b/out.vrt", Bucket.objects)

    def test_a_header_cut_short_is_read_again(self):
        """Too little of a COG to open is read again, bigger."""
        with mock.patch.object(raster_vrt, "HEADER_READS", (64, 1 << 20)):
            self.assertEqual(self.build("ab")["covered"], 2)

    def test_paths_stay_below_the_vrt(self):
        """A source can't be written outside the job's folder."""
        for name in ("../a.tif", "/a.tif", "a/../../b.tif", ".x", "a\nb"):
            with self.assertRaises(ValidationError, msg=name):
                RasterVRTRequest(
                    name="out.vrt",
                    sources=[{"name": name, "url": "http://b/a.tif"}],
                    upload=self.upload("out.vrt"),
                )


if __name__ == "__main__":
    unittest.main()
