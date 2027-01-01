"""Save screen-scale boundary candidates through one local batch command."""
import argparse
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor,as_completed
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from shapely.geometry import Point,shape
from _coast_component import choose_part, digest, original_geometry, read_json
from _coast_component import run_candidate as component_worker
from _boundary_reach import run_candidate as reach_worker
from display_coast_screen import run_coast_coverage
from _world_polygons import GPKG_SHA, ZIP_SHA, WorldPolygons
from workspace_storage import reserve_space

ROOT=Path(__file__).resolve().parent
SCRIPTS=("world_boundary_batch.py","_coast_component.py","_boundary_reach.py",
         "display_coast_screen.py","display-boundary-spline.py")
DIAGNOSTIC_SCRIPTS=("boundary-edition.py",
         "boundary-edition-geometry.py","historical-display-edition.py",
         "lsib-ne-alignment.py","ne-regional-reference.py")


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True)


def write(path,value):
    tmp=path.with_suffix(".tmp")
    tmp.write_text(canonical(value)+"\n",encoding="utf8")
    tmp.replace(path)


def checked_pinned(base,p):
    q=(base/p["file"]).resolve()
    if digest(q)!=p["sha256"]:
        raise ValueError("Input hash does not match pinned historical or source file")
    return q


def prepare(manifest):
    cfg=read_json(manifest)
    if cfg["schemaVersion"]!=1 or not cfg["tasks"]:
        raise ValueError("Expected a non-empty version 1 job list")
    seen_jobs=set(); edges=set(); islands=set()
    hashes={}; tools={p:digest(ROOT/p) for p in SCRIPTS}
    jobs=[]
    def h(p):
        if p not in hashes:hashes[p]=digest(p)
        return hashes[p]
    for row in cfg["tasks"]:
        ident,kind=row["id"],row.get("kind","screen")
        if kind=="screen":
            reach="case" in row
            coverage="coastCase" in row
            island_fields={"viewer","owner","point"}
            source_keys={"gpkg","worldPolygons"}.intersection(row)
            island=island_fields.issubset(row) and len(source_keys)==1
            if sum((reach,coverage,island))!=1 or (not island and (island_fields.intersection(row) or source_keys)):
                raise ValueError("Screen job requires exactly one input form: coastCase, case, or viewer/owner/point with gpkg or worldPolygons")
            kind="coast" if coverage else ("mainland" if reach else "island")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}",ident) or ident.casefold() in seen_jobs:
            raise ValueError("Unsafe or duplicate task ID")
        seen_jobs.add(ident.casefold())
        source_files={}
        def f(k):
            q=(manifest.parent/row[k]).resolve()
            source_files[str(q)]=h(q)
            return q
        if kind=="island":
            if len({"gpkg","worldPolygons"}.intersection(row))!=1:
                raise ValueError("Select exactly one island source")
            viewer=f("viewer")
            if "worldPolygons" in row:
                if row["worldPolygons"]!="11.4":
                    raise ValueError("No preserved World Polygons archive for this edition")
                source_files.update(archive=ZIP_SHA,geopackage=GPKG_SHA,
                                    extractor=h(ROOT/"_world_polygons.py"))
                gpkg=None  # Acquire once per batch, only for jobs that need to run.
            else:
                gpkg=f("gpkg")
            lon,lat=row["point"]
            p=Point(lon,lat)
            _,part=choose_part(shape(original_geometry(read_json(viewer))),p)
            key=(row["owner"],part.normalize().wkb_hex,row.get("era","modern"))
            if key in islands:
                raise ValueError("The same island occurs twice in the same edition; bundle unchanged historic variants")
            islands.add(key)
            args=["world_boundary_batch.py","--_worker","component","--viewer",str(viewer),"--gpkg",str(gpkg) if gpkg else None,
                  "--owner",row["owner"],"--point",str(lon),str(lat)]
            for k in ["compare","profile","variants"]:
                if k in row:
                    path=f(k)
                    if k=="variants":
                        for v in read_json(path):
                            vp=(path.parent/v["viewer"]).resolve()
                            source_files[str(vp)]=h(vp)
                            if source_files[str(vp)]!=v["viewerSha256"]:
                                raise ValueError("Historic island hash differs")
                    args+=["--"+k,str(path)]
        elif kind=="mainland":
            path=f("case"); case=read_json(path)
            if "reuseModern" in case:
                receipt=checked_pinned(path.parent,case["reuseModern"])
                source_files[str(receipt)]=h(receipt)
            era=canonical(case.get("historicalPeriod") or "modern")
            keys={(era,tuple(sorted((tuple(x),tuple(y))))) for x,y in zip(case["before"],case["before"][1:])}
            if edges & keys:
                raise ValueError("Duplicate coast or shared section; define one job and reuse its coordinates")
            edges.update(keys)
            args=["world_boundary_batch.py","--_worker","reach","--case",str(path)]
        elif kind=="coast":
            path=f("coastCase")
            case=read_json(path)
            if case.get("coordinateSpace")!="EPSG:8857-css-px":
                raise ValueError("Coast coverage requires explicit EPSG:8857-css-px geometry")
            args=["world_boundary_batch.py","--_worker","coverage","--case",str(path)]
        elif kind in ("historical","modern"):
            if row.get("diagnosticOnly") is not True:
                raise ValueError("Legacy edition jobs require diagnosticOnly: true; use a screen job to save a screen-scale result")
            p=f("case"); case=read_json(p)
            if case.get("mode","lsib")!=("historical-detail" if kind=="historical" else "lsib"):
                raise ValueError("Batch type does not match the edition mode")
            specifications=[case[k] for k in ("viewer","naturalEarth")]
            if kind=="modern":
                specifications += [case["lsib"],*case.get("sources",[]),*case.get("historicalReferences",[])]
            for x in specifications:
                q=(p.parent/x["file"]).resolve()
                source_files[str(q)]=h(q)
                if source_files[str(q)]!=x["sha256"]:
                    raise ValueError("Edition input SHA-256 does not match the job manifest")
            args=["boundary-edition.py","inventory","--manifest",str(p)]
        else:
            raise ValueError("Unknown task kind")
        dependencies = tools
        if kind in ("historical","modern"):
            dependencies = {**tools, **{p:h(ROOT/p) for p in DIAGNOSTIC_SCRIPTS}}
        sig=sha256(canonical(dict(row=row,sources=source_files,tools=dependencies)).encode()).hexdigest()
        jobs.append((ident,kind,args,sig))
    return jobs


def run(job,out,world=None,peak=64*1024**2):
    ident,kind,args,sig=job
    dest=out/ident
    def call(q):
        p=subprocess.run([sys.executable,str(ROOT/q[0]),*q[1:]],capture_output=True,encoding="utf8",errors="replace",check=False)
        return p.returncode,(p.stdout+"\n"+p.stderr).strip()
    if dest.exists():
        meta=read_json(dest/"batch-status.json")
        if meta["signature"]!=sig or any(digest(dest/name)!=h for name,h in meta["outputs"].items()):
            raise ValueError("Existing result differs; choose a new output folder, not an overwrite")
        return {**meta,"id":ident,"reused":True}
    if kind=="island" and args[args.index("--gpkg")+1] is None:
        if world is None:
            raise ValueError("Missing verified World Polygons lease")
        args=[str(world) if arg is None else arg for arg in args]
    with reserve_space(out, peak, "boundary batch"), TemporaryDirectory(dir=out,prefix=".review-") as d:
        generated=Path(d)/"result"
        extra={}
        if kind in ("historical","modern"):
            inventory=Path(d)/"inventory.json"
            code,message=call(args+["--output",str(inventory)])
            tail=[*args[2:],"--inventory",str(inventory),"--output",str(generated)]
            if not code:code,message=call([args[0],"build",*tail])
            if not code:code,message=call([args[0],"verify",*tail])
            if not code:
                (generated/"inventory.json").write_bytes(inventory.read_bytes())
        else:
            code,message=call(args+["--out",str(generated)])
            if not code and kind=="coast":
                receipt=read_json(generated/"receipt.json")
                if receipt.get("heldStages"):
                    code,message=1,"Held: "+canonical(receipt["heldStages"])
        if code:
            # A clean domain hold can be resumed without rerunning unchanged inputs.
            if not message.startswith("Held:"):
                raise RuntimeError(message)
            generated.mkdir(exist_ok=True)
        diagnostic=kind in ("historical","modern") or (kind=="coast" and not code and receipt["reviewCrop"])
        meta=dict(signature=sig,kind=kind,status="held" if code else ("diagnostic-only" if diagnostic else "review-only"),
                  message=message,outputs={f.name:digest(f) for f in generated.iterdir() if f.is_file()})
        write(generated/"batch-status.json",meta)
        if sum(f.stat().st_size for f in Path(d).rglob("*") if f.is_file()) > peak:
            raise OSError("Boundary batch exceeds --peak-mib per worker")
        generated.rename(dest)
    return {**meta,"id":ident,"reused":False}


def main():
    if len(sys.argv)>2 and sys.argv[1]=="--_worker":
        workers={"component":component_worker,"reach":reach_worker,"coverage":run_coast_coverage}
        worker=workers.get(sys.argv[2])
        if worker is None:
            raise SystemExit("Unknown internal boundary worker")
        return worker(sys.argv[3:])
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument("--manifest",type=Path,required=True)
    a.add_argument("--out",type=Path,required=True)
    a.add_argument("--jobs",type=int,default=3)
    a.add_argument("--peak-mib",type=int,default=64,help="Peak temporary MiB per running worker")
    x=a.parse_args()
    if x.peak_mib<1:
        a.error("Declare a positive peak")
    if not 1<=x.jobs<=12:
        a.error("Use one to twelve workers")
    jobs=prepare(x.manifest.resolve())
    x.out.mkdir(parents=True,exist_ok=True)
    results=[]
    with ExitStack() as leases, ThreadPoolExecutor(max_workers=x.jobs) as pool:
        needed=any(kind=="island" and None in args and not (x.out/ident).exists()
                   for ident,kind,args,_ in jobs)
        world=leases.enter_context(WorldPolygons().acquire()) if needed else None
        todo={pool.submit(run,job,x.out,world,x.peak_mib*1024**2):job[0] for job in jobs}
        for future in as_completed(todo):
            try:
                row=future.result()
            except (OSError,ValueError,RuntimeError) as e:
                row={"id":todo[future],"status":"failed","message":str(e)}
            results.append(row)
            write(x.out/"summary.json",sorted(results,key=lambda r:r["id"]))
    if any(r["status"]=="failed" for r in results):
        sys.exit(1)


if __name__=="__main__":
    main()
