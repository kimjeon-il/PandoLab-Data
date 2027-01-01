"""Transactional, flat GIS review outputs. The receipt is the commit point."""
from contextlib import contextmanager
import gzip
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import uuid

from _world_polygons import checked, serialized, stamp
from workspace_storage import reserve_space


def digest(path):
    before = stamp(path, single=False)
    with path.open("rb") as f:
        result = file_digest(f, "sha256").hexdigest()
    if stamp(path, single=False) != before:
        raise RuntimeError(f"Input changed: {path}")
    return result


def _file(root, name):
    if (not re.fullmatch(r"[\w-][\w. -]*", name) or name.endswith((" ", "."))
            or Path(name).is_reserved()):
        raise ValueError("Expected a flat review filename")
    return checked(root / name)


def _state(path):
    if not checked(path).exists():
        return None
    stamp(path)
    return json.loads(path.read_bytes())


def _remove(path):
    if checked(path).exists():
        stamp(path)
        path.unlink()


def _finish(work, receipt, names):
    """Recover interrupted installs before considering new inputs."""
    if not checked(work).exists():
        return
    owner = _state(work/"run.json")
    if (not owner or owner["names"] != names or owner["receipt"] != receipt.name
            or not re.fullmatch("[0-9a-f]{32}",owner["id"])):
        raise RuntimeError(f"Unrecognized review work: {work}")
    plan = _state(work/"install.json")
    current = _state(receipt)
    committed = (current or {}).get("_generation", {}).get("id") == owner["id"]
    for name in names:
        old = work/("previous."+name)
        pending = _file(work, name)
        if plan:
            target = _file(receipt.parent, name)
            if checked(old).exists():
                stamp(old)
                if digest(old) != owner["before"].get(name):
                    raise RuntimeError("Changed previous review")
            if committed:
                if digest(target) != plan[name]:
                    raise RuntimeError("Changed published review")
                _remove(old)
            else:
                if not pending.exists() and target.exists():
                    actual = digest(target)
                    if not old.exists() and actual == owner["before"].get(name):
                        continue  # Rollback already restored this file before an interruption.
                    if actual != plan[name]:
                        raise RuntimeError("Unrecognized output during rollback")
                    _remove(target)
                if old.exists():
                    if target.exists():
                        raise RuntimeError("Existing work blocks rollback")
                    old.rename(target)
        _remove(pending)
    for name in ("receipt.tmp", "install.tmp", "install.json", "run.json"):
        _remove(work/name)
    work.rmdir()


@contextmanager
def review_outputs(directory, receipt_name, names, *, inputs, settings=None, peak=0,
                   verified_existing=None):
    """Yield a private staging path and receipt dict, or None for an exact hit.

    Only explicitly declared, reproducible products belong here. Perform any
    domain readback inside the context. An exception leaves the prior set live.
    For an existing set without a generation record, verified_existing must
    contain independent, previously verified hashes for every output.
    """
    directory = checked(directory)
    receipt = _file(directory, receipt_name)
    names = list(names)
    if not names or len({n.casefold() for n in [*names, receipt_name]}) != len(names)+1:
        raise ValueError("Ambiguous review names")
    if any(n.lower().startswith(("previous.", "run.", "install.", "receipt.tmp")) for n in names):
        raise ValueError("Reserved staging name")
    targets = {n: _file(directory, n) for n in names}
    inputs = [checked(p) for p in inputs]
    if set(inputs).intersection([receipt, *targets.values()]):
        raise ValueError("Review cannot overwrite its source")
    key = sha256(receipt.name.casefold().encode()).hexdigest()[:16]
    work = checked(directory / ("."+key+".pending"))
    if any(p.is_relative_to(work) for p in inputs):
        raise ValueError("Review input inside staging")
    directory.mkdir(exist_ok=True, parents=True)
    with serialized(directory/".review-publish.lock"):
        _finish(work, receipt, names)
        current = _state(receipt)
        prior = (current or {}).get("_generation", {})
        before = prior.get("outputs", {})
        if current is not None or any(p.exists() for p in targets.values()):
            if not prior and verified_existing:
                before = dict(verified_existing)
            if not before and current and len(names) == 1 and names[0].endswith(".geojson.gz"):
                proof = current.get("gzip", [])
                if len(proof) == 3 and proof[0] == names[0] and stamp(targets[proof[0]])[2] == proof[2]:
                    before = {proof[0]: proof[1]}
            if set(before) != set(names):
                raise RuntimeError("Unowned review preserved")
        for name, p in targets.items():
            if before:
                stamp(p)
                if digest(p) != before[name]:
                    raise RuntimeError(f"Modified review preserved: {name}")
        identities = [stamp(p, single=False) for p in inputs]
        signature = sha256(json.dumps([settings, [(str(p),digest(p)) for p in inputs]],
                                      sort_keys=True, allow_nan=False).encode()).hexdigest()
        if identities != [stamp(p, single=False) for p in inputs]:
            raise RuntimeError("Inputs changed while checking review identity")
        if before and prior.get("signature") == signature:
            yield None
            return
        budget = peak or 64 * 1024**2
        with reserve_space(directory, budget, "GIS review"):
            run = dict(names=names, receipt=receipt.name, before=before, id=uuid.uuid4().hex)
            work.mkdir()
            (work/"run.json").write_text(json.dumps(run), encoding="utf8")
            info = {}
            try:
                yield work, info
                if _state(receipt) != current or identities != [stamp(p, single=False) for p in inputs]:
                    raise RuntimeError("Inputs or current receipt changed during review")
                if sum(stamp(_file(work, n))[2] for n in names) > budget:
                    raise OSError("Review exceeds reserved peak. Declare peak or split the batch")
                hashes = {}
                for n in names:
                    staged = _file(work,n)
                    if not stamp(staged)[2]:
                        raise ValueError(f"Empty review output: {n}")
                    hashes[n] = digest(staged)
                info["_generation"] = dict(id=run["id"], signature=signature, outputs=hashes)
                (work/"receipt.tmp").write_text(json.dumps(info, allow_nan=False), encoding="utf8")
                (work/"install.tmp").write_text(json.dumps(hashes), encoding="utf8")
                (work/"install.tmp").rename(work/"install.json")
                for name, p in targets.items():
                    if before:
                        stamp(p)
                        if digest(p) != before[name]:
                            raise RuntimeError("Modified review preserved during install")
                        p.rename(work/("previous."+name))
                    elif p.exists():
                        raise FileExistsError(p)
                    (work/name).rename(p)
                if _state(receipt) != current:
                    raise RuntimeError("Review receipt changed during install")
                (work/"receipt.tmp").replace(receipt)
            finally:
                _finish(work, receipt, names)


@contextmanager
def compressed_geojson(path, receipt):
    """Stream UTF-8 directly to gzip and check the uncompressed bytes on readback."""
    raw = sha256()
    count = 0
    with path.open("xb") as out, gzip.GzipFile(filename="", mode="wb", fileobj=out,
                                              compresslevel=3, mtime=0) as compressed:
        def write(text):
            nonlocal count
            data = text.encode("utf8")
            raw.update(data)
            count += len(data)
            compressed.write(data)
        yield write
    with gzip.open(path, "rb") as f:
        if file_digest(f, "sha256").digest() != raw.digest() or count == 0:
            raise ValueError("Invalid compressed review")
    receipt.update(gzip=[path.name, digest(path), path.stat().st_size],
                   uncompressedSha256=raw.hexdigest(), uncompressedBytes=count)
