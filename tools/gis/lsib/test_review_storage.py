"""Only tiny generated fixtures. Never touches the live source archive."""
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

import _world_polygons as wp
from _review_outputs import review_outputs, compressed_geojson


def example(root):
    p = root / "tiny.sqlite"
    db = sqlite3.connect(p)
    db.execute("CREATE TABLE coast (i INTEGER)")
    db.execute("INSERT INTO coast VALUES (17)")
    db.commit()
    db.close()
    body = p.read_bytes()
    p.unlink()
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("db/source.gpkg", body)
        crc = z.getinfo("db/source.gpkg").CRC
    archive = root / "WorldPolygons.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("outer/world.zip", mem.getvalue())
        z.writestr("ignore.txt", "not selected")
    receipt = dict(zipBytes=archive.stat().st_size, zipSha256=sha256(archive.read_bytes()).hexdigest(),
                   gpkgSha256=sha256(body).hexdigest(), gpkgBytes=len(body), gpkgCRC32=f"{crc:08x}",
                   outerDirectory=[dict(name="outer/world.zip")], entry=dict(name="db/source.gpkg"))
    (root/"verified-original-receipt.json").write_text(json.dumps(receipt))
    return wp.WorldPolygons(root, root/"cache", zip_sha=receipt["zipSha256"],
                            gpkg_sha=receipt["gpkgSha256"])


class ExtractionTest(unittest.TestCase):
    def test_verified_remote_archive_without_local_zip(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = example(root)
            data = source.archive.read_bytes()
            source.archive.unlink()
            parts = [data[i:i+113] for i in range(0, len(data), 113)]
            objects = {sha256(b).hexdigest(): b for b in parts}
            meta = json.dumps(dict(schema="pando-remote-file-v1", bytes=len(data),
                                   sha256=sha256(data).hexdigest(),
                                   parts=[sha256(b).hexdigest() for b in parts])).encode()
            key = sha256(meta).hexdigest()
            objects[key] = meta
            source.receipt["remoteObject"] = key
            def download(url, timeout):
                return io.BytesIO(objects[url.rsplit("/", 1)[-1]])
            with patch.object(wp._RemoteArchive, "chunk", 113), patch.object(wp.urllib.request, "urlopen", download):
                with source.acquire() as db:
                    self.assertEqual(sha256(db.read_bytes()).hexdigest(), source.receipt["gpkgSha256"])
                self.assertFalse(source.archive.exists())
                objects[sha256(parts[0]).hexdigest()] = b"corrupt"
                with self.assertRaisesRegex(ValueError, "Corrupt remote source"):
                    with source.acquire():
                        self.fail("Corrupt archive opened")
                self.assertFalse(source.path.exists())

    def test_batch_shares_one_source_and_reuses_a_verified_result(self):
        import world_boundary_batch as batch
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root/"viewer.json").write_text(json.dumps(dict(type="Polygon",
                coordinates=[[[0,0],[2,0],[2,2],[0,2],[0,0]]])))
            path = root/"jobs.json"
            task = dict(id="one",worldPolygons="11.4",owner="sample",viewer="viewer.json",point=[1,1])
            path.write_text(json.dumps(dict(schemaVersion=1,tasks=[task,dict(task,id="two",owner="other")])))
            cache = example(root)
            calls = []
            def worker(argv, **kwargs):
                calls.append(Path(argv[argv.index("--gpkg")+1]))
                self.assertTrue(calls[-1].is_file())
                Path(argv[argv.index("--out")+1]).mkdir()
                return subprocess.CompletedProcess(argv,0,"","")
            with patch.object(sys,"argv",["batch","--manifest",str(path),"--out",str(root/"results")]), \
                    patch.object(batch,"WorldPolygons",return_value=cache) as factory, \
                    patch.object(batch.subprocess,"run",side_effect=worker):
                batch.main()
                batch.main()
                factory.assert_called_once()
                self.assertEqual(calls,[cache.path,cache.path])
                self.assertFalse(cache.path.exists())
            path.write_text(json.dumps(dict(schemaVersion=1,tasks=[dict(task,kind="island",gpkg="other")])))
            with self.assertRaisesRegex(ValueError,"exactly one"):
                batch.prepare(path)

    def test_last_consumer_only_and_failure(self):
        with TemporaryDirectory() as folder:
            selected = example(Path(folder))
            with self.assertRaisesRegex(RuntimeError, "abort"):
                with selected.acquire() as p:
                    inode = p.stat().st_ino
                    with patch.object(wp, "extract", side_effect=AssertionError("duplicate extraction")):
                        with selected.connect() as con:
                            self.assertEqual(con.execute("SELECT * FROM coast").fetchone(), (17,))
                            with self.assertRaises(sqlite3.OperationalError):
                                con.execute("DELETE FROM coast")
                    self.assertEqual(inode, p.stat().st_ino)
                    raise RuntimeError("abort")
            self.assertFalse(p.exists())
            self.assertFalse(selected.owner.exists())
            self.assertTrue(selected.archive.exists())

    def test_crashed_writer_and_reader(self):
        with TemporaryDirectory() as folder:
            selected = example(Path(folder))
            code = """
import _world_polygons as w, os, sys, pathlib
s=w.WorldPolygons(pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[1])/'cache',
                  zip_sha=sys.argv[2], gpkg_sha=sys.argv[3])
def killed(raw, receipt, out):
    out.write(b'partial')
    out.flush()
    os._exit(24)
if sys.argv[4]=='writer':w.extract=killed
with s.acquire():os._exit(25)
"""
            for step, expected in (("writer", 24), ("reader", 25)):
                child = subprocess.run([sys.executable, "-B", "-c", code, folder,
                                        selected.receipt["zipSha256"],selected.receipt["gpkgSha256"],step],
                                       cwd=Path(__file__).parent, check=False)
                self.assertEqual(child.returncode, expected)
                with selected.acquire() as p:
                    self.assertFalse(selected.part.exists())
                    self.assertEqual(sha256(p.read_bytes()).hexdigest(),selected.receipt["gpkgSha256"])
                self.assertFalse(p.exists())
                self.assertFalse(list(selected.root.glob("reader-*.lease")))

    def test_corrupt_source_and_unowned_output(self):
        with TemporaryDirectory() as folder:
            selected = example(Path(folder))
            with patch.object(wp, "extract", side_effect=ValueError("bad member")):
                with self.assertRaisesRegex(ValueError, "bad member"), selected.acquire():
                    self.fail()
            self.assertFalse(selected.part.exists())
            selected.archive.write_bytes(b"damaged")
            with self.assertRaisesRegex(ValueError, "does not match"), selected.acquire():
                self.fail()
            selected.path.write_bytes(b"active edits")
            with self.assertRaisesRegex(RuntimeError, "Unowned"), selected.acquire():
                self.fail()
            self.assertEqual(selected.path.read_bytes(), b"active edits")
            self.assertEqual(selected.archive.read_bytes(), b"damaged")


class OutputTest(unittest.TestCase):
    def test_existing_review_and_crash_between_replacement_and_receipt(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            result = root/"compare.html"
            result.write_bytes(b"delivered")
            proof = {result.name:sha256(b"delivered").hexdigest()}
            def publish():
                return review_outputs(root,"compare.json",[result.name],inputs=[],verified_existing=proof)
            with self.assertRaisesRegex(RuntimeError,"Unowned"), \
                    review_outputs(root,"compare.json",[result.name],inputs=[]):
                self.fail()
            with publish() as (d,_):
                (d/result.name).write_bytes(b"verified")
            code = """
from pathlib import Path
from _review_outputs import review_outputs
import os,sys
with review_outputs(Path(sys.argv[1]),'compare.json',['compare.html'],inputs=[],settings=2) as (d,_):
    (d/'compare.html').write_bytes(b'incomplete')
    Path.replace=lambda *args: os._exit(35)
"""
            child = subprocess.run([sys.executable,"-B","-c",code,folder],
                                   cwd=Path(__file__).parent,check=False)
            self.assertEqual(child.returncode,35)
            with publish() as hit:
                self.assertIsNone(hit)
                self.assertEqual(result.read_bytes(),b"verified")
            self.assertFalse(list(root.glob("*.pending")))

    def test_commit_reuse_rollback_and_edits(self):
        with TemporaryDirectory() as folder:
            root=Path(folder)
            source=root/"input"
            source.write_bytes(b"first")
            def generate():
                return review_outputs(root,"test.receipt.json",["line.gz","view.html"],inputs=[source])
            with generate() as (d,meta):
                with compressed_geojson(d/"line.gz",meta) as write:
                    write('{"type":"FeatureCollection","features":[]}')
                (d/"view.html").write_bytes(b"ok")
            original=(root/"line.gz").read_bytes()
            with generate() as hit:
                self.assertIsNone(hit)
            source.write_bytes(b"second")
            with self.assertRaisesRegex(RuntimeError, "failed"), generate() as (d,meta):
                (d/"view.html").write_bytes(b"partial")
                raise RuntimeError("failed")
            with self.assertRaises(PermissionError), patch.object(Path,"replace",side_effect=PermissionError), generate() as (d,meta):
                (d/"view.html").write_bytes(b"new")
                (d/"line.gz").write_bytes(b"new")
            self.assertEqual(original,(root/"line.gz").read_bytes())
            self.assertEqual(b"ok",(root/"view.html").read_bytes())
            with generate() as (d,meta):
                (d/"view.html").write_bytes(b"new")
                with compressed_geojson(d/"line.gz",meta) as write:
                    write('{"type":"Feature","geometry":null}')
            self.assertNotEqual(original,(root/"line.gz").read_bytes())
            self.assertFalse(list(root.glob("*.pending")))
            (root/"view.html").write_bytes(b"edits")
            with self.assertRaisesRegex(RuntimeError,"Modified review"),generate():
                self.fail()
            self.assertEqual(b"edits",(root/"view.html").read_bytes())

    def test_link_and_path_protection(self):
        with TemporaryDirectory() as folder:
            root=Path(folder)
            src=root/"raw"
            src.write_bytes(b"protected")
            with self.assertRaises(ValueError),review_outputs(root,"a.json",["../raw"],inputs=[src]):
                self.fail()
            with self.assertRaises(ValueError),review_outputs(root,"a.json",["view"],inputs=[src]) as (d,_):
                os.link(src,d/"view")
            self.assertEqual(src.read_bytes(),b"protected")

    def test_dead_staging_is_not_a_success(self):
        with TemporaryDirectory() as folder:
            root=Path(folder)
            code="""
from _review_outputs import review_outputs
from pathlib import Path
import os, sys
with review_outputs(Path(sys.argv[1]),'t.json',['trial'],inputs=[]) as (d,_):
    (d/'trial').write_bytes(b'unfinished')
    os._exit(43)
"""
            child=subprocess.run([sys.executable,"-B","-c",code,folder],cwd=Path(__file__).parent,check=False)
            self.assertEqual(child.returncode,43)
            with review_outputs(root,'t.json',['trial'],inputs=[]) as (d,_):
                self.assertFalse((d/'trial').exists())
                (d/'trial').write_bytes(b"done")
            self.assertEqual((root/'trial').read_bytes(),b"done")
