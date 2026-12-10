"""Save screen-scale boundary candidates through one local batch command."""
import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from shapely.geometry import Point,shape
from whole_island_screen import choose_part, digest, original_geometry, read_json

ROOT=Path(__file__).resolve().parent
SCRIPTS=("world_boundary_batch.py","whole_island_screen.py","mainland_boundary_screen.py",
         "display_coast_screen.py","display-boundary-spline.py","boundary-edition.py",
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
            island_fields={"viewer","gpkg","owner","point"}
            island=island_fields.issubset(row)
            if (reach and island_fields.intersection(row)) or reach==island:
                raise ValueError("Screen job requires exactly one input form: case, or viewer/gpkg/owner/point")
            kind="mainland" if reach else "island"
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}",ident) or ident.casefold() in seen_jobs:
            raise ValueError("Unsafe or duplicate task ID")
        seen_jobs.add(ident.casefold())
        source_files={}
        def f(k):
            q=(manifest.parent/row[k]).resolve()
            source_files[str(q)]=h(q)
            return q
        if kind=="island":
            viewer,gpkg=f("viewer"),f("gpkg")
            lon,lat=row["point"]
            p=Point(lon,lat)
            _,part=choose_part(shape(original_geometry(read_json(viewer))),p)
            key=(row["owner"],part.normalize().wkb_hex,row.get("era","modern"))
            if key in islands:
                raise ValueError("The same island occurs twice in the same edition; bundle unchanged historic variants")
            islands.add(key)
            args=["whole_island_screen.py","--viewer",str(viewer),"--gpkg",str(gpkg),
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
            era=canonical(case.get("historicalPeriod") or "modern")
            keys={(era,tuple(sorted((tuple(x),tuple(y))))) for x,y in zip(case["before"],case["before"][1:])}
            if edges & keys:
                raise ValueError("Duplicate coast or shared section; define one job and reuse its coordinates")
            edges.update(keys)
            args=["mainland_boundary_screen.py","--case",str(path)]
        elif kind in ("historical","modern"):
            if row.get("diagnosticOnly") is not True:
                raise ValueError("Legacy edition jobs require diagnosticOnly: true; use island/mainland to save a screen-scale result")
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
        sig=sha256(canonical(dict(row=row,sources=source_files,tools=tools)).encode()).hexdigest()
        jobs.append((ident,kind,args,sig))
    return jobs


def run(job,out):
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
    with TemporaryDirectory(dir=out,prefix=".review-") as d:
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
        if code:
            # A clean domain hold can be resumed without rerunning unchanged inputs.
            if not message.startswith("Held:"):
                raise RuntimeError(message)
            generated.mkdir(exist_ok=True)
        meta=dict(signature=sig,kind=kind,status="held" if code else ("diagnostic-only" if kind in ("historical","modern") else "review-only"),
                  message=message,outputs={f.name:digest(f) for f in generated.iterdir() if f.is_file()})
        write(generated/"batch-status.json",meta)
        generated.rename(dest)
    return {**meta,"id":ident,"reused":False}


def main():
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument("--manifest",type=Path,required=True)
    a.add_argument("--out",type=Path,required=True)
    a.add_argument("--jobs",type=int,default=3)
    x=a.parse_args()
    if not 1<=x.jobs<=12:
        a.error("Use one to twelve workers")
    jobs=prepare(x.manifest.resolve())
    x.out.mkdir(parents=True,exist_ok=True)
    results=[]
    with ThreadPoolExecutor(max_workers=x.jobs) as pool:
        todo={pool.submit(run,job,x.out):job[0] for job in jobs}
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
