"""One transient, verified, read-only World Polygons extraction per source."""
from contextlib import closing, contextmanager
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import sys
import sqlite3
import stat
import time
import uuid
import zipfile
import io
import urllib.request

LIBRARY = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(LIBRARY / "tools/gis"))
from workspace_storage import reserve_space

SOURCES = LIBRARY / "geography/global/reference-maps/.private/lsib"
ZIP_SHA = "6b1bbad9d2c8ad4326db957756aa197d9bb0db907e1cdd36aa86a4bbf758e421"
GPKG_SHA = "55fab422ef09e35eb48d68141b9ece0ace86d4276dfe332a04dfd401c0bfc80c"
WORLD_RECEIPT = {
    "remoteObject": "8820f61acbe1819c0dafc5e0c7ad6dcf5bf74d78f8012b50b6e1d5bdae66878f",
    "zipBytes": 2438845406, "zipSha256": ZIP_SHA,
    "gpkgBytes": 3529072640, "gpkgSha256": GPKG_SHA, "gpkgCRC32": "a920703f",
    "outerDirectory": [{"name": "WorldPolygons/WorldPolygon_11_4_BETA_24Feb2025.zip"}],
    "entry": {"name": "WorldPolygon_11_4_BETA_24Feb2025/WorldPolygons11_4.gpkg"},
}


class _RemoteArchive(io.RawIOBase):
    """Seek within the published ZIP while retaining just one verified part."""
    chunk = 32 * 1024**2
    base = "https://github.com/kimjeon-il/PandoLab-Data/releases/download/library-data-sources-3a98cea608d5/"

    @classmethod
    def _fetch(cls, key, limit):
        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError("Invalid source digest")
        with urllib.request.urlopen(cls.base + key, timeout=180) as response:
            data = response.read(limit + 1)
        if len(data) > limit or sha256(data).hexdigest() != key:
            raise ValueError("Corrupt remote source")
        return data

    def __init__(self, receipt):
        super().__init__()
        meta = json.loads(self._fetch(receipt["remoteObject"], 1024**2))
        self.size = receipt["zipBytes"]
        self.parts = meta["parts"]
        if (meta["schema"] != "pando-remote-file-v1" or meta["bytes"] != self.size
                or meta["sha256"] != receipt["zipSha256"]
                or len(self.parts) != (self.size+self.chunk-1)//self.chunk):
            raise ValueError("Wrong World Polygons edition")
        self.at = 0
        self.cached = None

    def seekable(self):
        return True

    def tell(self):
        return self.at

    def seek(self, offset, whence=0):
        pos = (0, self.at, self.size)[whence] + offset
        if pos < 0 or pos > self.size:
            raise OSError("Outside World Polygons archive")
        self.at = pos
        return pos

    def read(self, count=-1):
        end = self.size if count < 0 else min(self.size, self.at + count)
        result = bytearray()
        while self.at < end:
            part, offset = divmod(self.at, self.chunk)
            if self.cached != part:
                length = min(self.chunk, self.size-part*self.chunk)
                data = self._fetch(self.parts[part], length)
                if len(data) != length:
                    raise ValueError("Short World Polygons part")
                self.data, self.cached = data, part
            n = min(end-self.at, len(self.data)-offset)
            result.extend(self.data[offset:offset+n])
            self.at += n
        return bytes(result)


def checked(path):
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError("Relative traversal is not a source path")
    for p in reversed((path, *path.parents)):
        try:
            s = p.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Linked GIS path: {p}")
    return path


def stamp(path, *, single=True):
    s = checked(path).lstat()
    if not stat.S_ISREG(s.st_mode) or (single and s.st_nlink != 1):
        raise ValueError(f"Unexpected GIS file identity: {path}")
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def try_lock(handle):
    # The kernel drops a crashed worker's lock, even if the PID is later reused.
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (BlockingIOError, PermissionError):
        return False


@contextmanager
def serialized(lock):
    checked(lock)
    with lock.open("a+b") as handle:
        stamp(lock)
        deadline = time.monotonic() + 900
        while not try_lock(handle):
            if time.monotonic() > deadline:
                raise TimeoutError(f"Active GIS writer: {lock}")
            time.sleep(.1)
        yield


class _Member:
    """Seek inside a ZIP_STORED inner archive without copying its bytes to disk."""
    def __init__(self, raw, offset, length):
        self.raw, self.start, self.length = raw, offset, length
        self.seek(0)

    def seekable(self):
        return True

    def tell(self):
        return self.raw.tell() - self.start

    def seek(self, pos, whence=0):
        target = (0, self.tell(), self.length)[whence] + pos
        if not 0 <= target <= self.length:
            raise OSError("Outside nested source ZIP")
        self.raw.seek(self.start + target)
        return target

    def read(self, count=-1):
        remaining = self.length - self.tell()
        return self.raw.read(remaining if count < 0 else min(remaining, count))


def extract(raw, receipt, out):
    with zipfile.ZipFile(raw) as outer:
        nested, = [f for f in outer.infolist() if f.filename.endswith(".zip")]
        if nested.compress_type != zipfile.ZIP_STORED or nested.filename != receipt["outerDirectory"][0]["name"]:
            raise ValueError("Unexpected nested World Polygons archive")
        with outer.open(nested):
            member = _Member(raw, raw.tell(), nested.file_size)
            with zipfile.ZipFile(member) as inner:
                info = inner.getinfo(receipt["entry"]["name"])
                if info.file_size != receipt["gpkgBytes"] or f"{info.CRC:08x}" != receipt["gpkgCRC32"]:
                    raise ValueError("Unexpected GeoPackage member")
                digest = sha256()
                with inner.open(info) as stream:
                    while chunk := stream.read(4 * 1024 * 1024):
                        digest.update(chunk)
                        out.write(chunk)
                if digest.hexdigest() != receipt["gpkgSha256"] or out.tell() != info.file_size:
                    raise ValueError("GeoPackage digest mismatch")


class WorldPolygons:
    def __init__(self, sources=SOURCES, cache=LIBRARY / ".pando-cache/world-polygons",
                 *, zip_sha=ZIP_SHA, gpkg_sha=GPKG_SHA):
        self.archive = checked(sources / "WorldPolygons.zip")
        self.receipt = (dict(WORLD_RECEIPT) if sources == SOURCES else
                        json.loads(checked(sources / "verified-original-receipt.json").read_bytes()))
        if (self.receipt["zipSha256"] != zip_sha or self.receipt["gpkgSha256"] != gpkg_sha
                or len(gpkg_sha) != 64 or any(c not in "0123456789abcdef" for c in gpkg_sha)):
            raise ValueError("World Polygons receipt is not the selected edition")
        self.root = checked(cache / gpkg_sha)
        self.path = self.root / "source.gpkg"
        self.part = self.root / "source.part"
        self.owner = self.root / "owner.json"
        self.lock = self.root / "gate.lock"

    def _readers(self):
        for marker in self.root.glob("reader-*.lease"):
            if marker.name != f"reader-{uuid.UUID(marker.stem[7:]).hex}.lease":
                raise ValueError("Unexpected GIS lease")
            before = stamp(marker)
            with marker.open("r+b") as lease:
                if not try_lock(lease):
                    return True
            if stamp(marker) != before:
                raise RuntimeError("Reader lease changed")
            marker.unlink()
        return False

    def _write(self, **state):
        tmp = checked(self.owner.with_suffix(".pending"))
        with tmp.open("x", encoding="utf8") as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.owner)

    def _state(self):
        pending = checked(self.owner.with_suffix(".pending"))
        if pending.exists():
            stamp(pending)
            # Only this writer owns the control file. Never infer body ownership
            # from its extension after an interrupted rename.
            if self.owner.exists():
                pending.unlink()
            else:
                json.loads(pending.read_bytes())
                pending.replace(self.owner)
        if not checked(self.owner).exists():
            if checked(self.path).exists() or checked(self.part).exists():
                raise RuntimeError("Unowned extraction preserved")
            return None
        stamp(self.owner)
        return json.loads(self.owner.read_bytes())

    def _discard(self, state):
        for p in (self.path, self.part):
            if not checked(p).exists():
                continue
            actual = stamp(p)
            if actual[:2] != state["identity"] or ("complete" in state and actual != state["complete"]):
                raise RuntimeError("Modified extraction preserved")
            if p == self.path:
                if any(checked(Path(str(p) + end)).exists() for end in ("-wal", "-journal", "-shm")):
                    raise RuntimeError("Database in use")
            readonly = os.name == "nt" and not p.stat().st_mode & stat.S_IWRITE
            if readonly:
                p.chmod(0o600)
            try:
                p.unlink()
            except OSError:
                if readonly and stamp(p)[:2] == state["identity"]:
                    p.chmod(0o400)
                raise
        self.owner.unlink()

    def _archive_identity(self):
        if not checked(self.archive).exists() and "remoteObject" in self.receipt:
            return self.receipt["remoteObject"]
        return stamp(self.archive, single=False)

    def _prepare(self):
        state = self._state()
        original = self._archive_identity()
        remote = isinstance(original, str)
        if state and "complete" in state and checked(self.path).exists():
            if (state["complete"] != stamp(self.path) or state["archive"] != original
                    or state["sha256"] != self.receipt["gpkgSha256"]):
                raise RuntimeError("Source or working copy changed")
            return
        if self._readers():
            raise RuntimeError("Incomplete extraction has active readers")
        if state:
            self._discard(state)
        with (_RemoteArchive(self.receipt) if remote else self.archive.open("rb")) as raw:
            if not remote and (original[2] != self.receipt["zipBytes"]
                               or file_digest(raw, "sha256").hexdigest() != self.receipt["zipSha256"]):
                raise ValueError("Local WorldPolygons.zip does not match the selected source")
            with self.part.open("xb") as out:
                identity = stamp(self.part)[:2]
                self._write(identity=identity)
                extract(raw, self.receipt, out)
                out.flush()
                os.fsync(out.fileno())
            if self._archive_identity() != original or stamp(self.part)[:2] != identity:
                raise RuntimeError("Source changed during extraction")
            self.part.chmod(0o400)
            self.part.rename(self.path)
            self._write(identity=identity, archive=original, complete=stamp(self.path),
                        sha256=self.receipt["gpkgSha256"])

    @contextmanager
    def acquire(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with reserve_space(self.root, self.receipt["gpkgBytes"], "WorldPolygons", resource=self.receipt["gpkgSha256"]):
            marker = self.root / f"reader-{uuid.uuid4().hex}.lease"
            with serialized(self.lock):
                try:
                    self._prepare()
                except BaseException:
                    state = self._state()
                    if state and "complete" not in state and not self._readers():
                        self._discard(state)
                    raise
                handle = marker.open("x+b")
                if not try_lock(handle):
                    handle.close()
                    raise RuntimeError("Cannot claim extraction")
            try:
                yield self.path
            finally:
                with serialized(self.lock):
                    handle.close()
                    marker.unlink()
                    if not self._readers():
                        state = self._state()
                        if state and state.get("archive") == self._archive_identity():
                            self._discard(state)

    @contextmanager
    def connect(self):
        with self.acquire() as path:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                yield db
