"""Batch client for the canonical local map review workbench.

Use the running workbench's existing review, preview and save operations.
The CLI accepts JSON on stdin and prints compact results; approved drafts can
be stored in the caller's existing work directory for subsequent sessions.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import re
import sys
from datetime import date
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

# Use the review workbench parent modules in every standalone CLI phase.
common = str(Path(__file__).resolve().parents[1])
if common not in sys.path:
    sys.path.insert(0,common)
from workbench import endpoint


class Workbench:
    origin = endpoint.ORIGIN

    def __init__(self, *, timeout=300):
        self.timeout = timeout

    def call(self, endpoint, payload=None):
        if os.environ.get("PANDO_MAP_WORK") and not os.environ.get("PANDO_REVIEW_TEST_BRANCH"):
            # A running server may own a different work. Execute the very same
            # request handler here so its journal and Node workers inherit ours.
            import review
            return review.request("/" + endpoint, payload or {})
        headers = {"Content-Type": "application/json"}
        if endpoint in ("save", "rooms"):
            headers["Origin"] = self.origin
            headers["X-Review"] = self.call("session")["token"]
        request = Request(self.origin + "/" + endpoint,
                          data=None if payload is None else json.dumps(payload).encode(),
                          headers=headers)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.load(response)
        except HTTPError as error:
            raise RuntimeError(error.read(4096).decode("utf-8", errors="replace")) from error

    def catalog(self, revision=None):
        head = self.call("head") if revision is None else None
        wire = revision or head["rev"]
        if ":" not in wire:
            wire = f"{wire}:{wire}"
        catalog = self.call("catalog", {"rev": wire, "revision": wire.split(":")[0]})
        if catalog["rev"] != wire:
            raise ValueError("Review catalog revision changed")
        return catalog

    @staticmethod
    def binding(catalog, owner, day):
        date.fromisoformat(day)
        row = next((r for r in catalog["rows"] if r["id"] == owner), None)
        if row is None:
            raise ValueError(f"Unknown object: {owner}")
        # Use the review server's inclusive partial-date semantics.
        from compare import active
        bound = active(row["geo"], day)
        if not bound or not active(row["life"], day):
            raise ValueError(f"No live geometry: {owner} {day}")
        return bound

    def batch(self, targets, revision=None, *, recommend=False, compact=True):
        catalog = self.catalog(revision)
        rev = catalog["rev"]
        results, repairs, seen, operations = [], [], set(), set()
        for target in targets:
            owner, day = target["id"], target["date"]
            binding = self.binding(catalog, owner, day)
            # Deduplicate exact requests only. A different date can change
            # neighbors, ownership and physical context for the same shape.
            request = {**target, "rev": rev, "revision": rev.split(":")[0]}
            key = json.dumps(request, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            result = self.call("review", {**request, "compact": compact and not recommend})
            if not recommend:
                results.append({"id": owner, "date": day, **result})
                continue
            entries = [e for e in result.get("issues", [])
                       if e.get("kind") in ("gap", "overlap", "collapsed-component") and e.get("issueNumber")]
            items = list({(e["kind"], e.get("peer", ""), e["issueNumber"]):
                          {k: e[k] for k in ("kind", "peer", "issueNumber") if k in e}
                          for e in entries}.values())
            recommendations = self.call("review", {**request, "mode": "repair-batch", "items": items}) if items else []
            if len(recommendations) != len(items):
                raise ValueError("Incomplete repair recommendation")
            unresolved = []
            for issue, row in zip(items, recommendations):
                selected = row.get("recommended")
                if not selected:
                    unresolved.append({**issue, "reason": row.get("blocked") or "Evidence insufficient"})
                    continue
                kind = {"gap": "fill", "overlap": "subtract", "collapsed-component": "collapsed-component"}[issue["kind"]]
                op = {"date": day, "id": selected,
                      "source": owner, "kind": kind, "issueNumber": issue["issueNumber"]}
                if kind == "subtract":
                    op["peer"] = issue["peer"] if selected == owner else owner
                # Same shape and exact error can safely be submitted once;
                # the canonical batch planner propagates to shared periods.
                identity = (op["id"], day, kind, op["issueNumber"], op.get("peer"))
                if identity not in operations:
                    operations.add(identity)
                    repairs.append(op)
            results.append({"id": owner, "date": day, "hash": binding[2],
                            "summary": result.get("summary"), "issueCount": len(result.get("issues", [])),
                            "cached": result.get("cached", False), "unresolved": unresolved,
                            "otherIssues": [e for e in result.get("issues", [])
                                            if e.get("kind") not in ("gap", "overlap", "collapsed-component") or not e.get("issueNumber")]})
        return {"revision": rev, "results": results, "repairs": repairs}

    def preview(self, request):
        request = dict(request)
        if not request.get("rev"):
            # New complete outlines can be bound here. Never reinterpret an
            # earlier selection's numeric face/run IDs against a newer head.
            revision = request.get("revision")
            if not revision:
                fresh = (request.get("faceAction") == "territories" and request.get("territories")
                         and "faceGeneration" not in request and "seams" not in request
                         and all("sourceFace" not in row and "selection" not in row
                                 for row in request["territories"]))
                if not fresh:
                    raise ValueError("Use the original selection to preview a shared path or face")
                revision = self.call("head")["rev"]
            request["rev"] = revision if ":" in revision else f"{revision}:{revision}"
        if request.get("repairs") and "faceGeneration" not in request:
            first=request["repairs"][0]
            request["faceGeneration"]=selection_generation(self,dict(rev=request["rev"],date=first["date"],id=first["id"]),request)
        if "faceGeneration" not in request and request.get("faceAction") == "territories":
            if "seams" in request or any("sourceFace" in row or "selection" in row
                                         for row in request["territories"]):
                raise ValueError("Use the face generation from the original selection")
            base = {"rev": request["rev"], "date": request["date"], "id": request["id"]}
            request["faceGeneration"] = selection_generation(self, base, request)
        # Keep the exact reviewed request with the stamp. Do not re-create
        # geometry or approval logic in this client.
        result = self.call("preview", request)
        if not request.get("display") and not request.get("export"):
            # Large coordinate arrays are available on explicit request;
            # the approval stamp and target list suffice for a summary.
            result = {k: v for k, v in result.items()
                      if k not in ("line", "anchors", "pins", "repairAreas", "display", "shapes")}
        return {"request": request, "preview": result}

    def save(self, draft, approval, reason):
        if not reason.strip() or not draft["preview"].get("stamp"):
            raise ValueError("Preview and reason are required")
        stamp = draft["preview"]["stamp"]
        if approval.get("stamp") != stamp or approval.get("confirmed") is not True:
            raise ValueError("Approval must refer to the reviewed preview")
        return self.call("save", {**draft["request"], "stamp": stamp,
                                  "approval": approval, "reason": reason})


def toolkit_export(directory):
    """Read an existing successful Map Toolkit export, without rerunning OCR."""
    directory = Path(directory)
    receipt = json.loads((directory / "complete.json").read_text(encoding="utf-8"))
    names = {"features.geojson", "analysis.json", "preview.png", "report.md"}
    if set(receipt["hashes"]) != names:
        raise ValueError("Incomplete Map Toolkit export")
    verified = {}
    for name in sorted(names):
        data = (directory / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != receipt["hashes"][name]:
            raise ValueError(f"Map Toolkit export changed: {name}")
        if name.endswith(".json") or name.endswith(".geojson"):
            verified[name] = json.loads(data)
    job = verified["analysis.json"]
    review = job.get("review") or {}
    if (job["id"] != receipt["jobId"] or job["revision"] != receipt["revision"]
            or review.get("revision") != job["revision"]
            or not review.get("georeference") or not review.get("boundaries")):
        raise ValueError("Map Toolkit review does not match export")
    features = verified["features.geojson"]["features"]
    selected = review.get("selectedIds", [])
    ids = [f["properties"]["source"]["details"]["candidateId"] for f in features]
    if not ids or len(ids) != len(set(ids)) or set(ids) != set(selected):
        raise ValueError("Map Toolkit feature selection differs from review")
    for feature in features:
        details = feature["properties"]["source"]["details"]
        if (details["imageSha256"] != job["source"]["sha256"]
                or details["jobId"] != job["id"] or details["revision"] != job["revision"]):
            raise ValueError("Map Toolkit feature source differs from review")
    return {"receipt": receipt, "source": job["source"], "review": review,
            "quality": job.get("quality"), "features": features}


def toolkit_line(exported, candidate_id):
    feature = next((f for f in exported["features"]
                    if f["properties"]["source"]["details"]["candidateId"] == candidate_id), None)
    if not feature or feature["geometry"]["type"] != "LineString":
        raise ValueError("Select one reviewed line from the export")
    return feature["geometry"]["coordinates"]


def prepare_line(coords, crs, kind, fixed_indices=()):
    """Prepare a candidate using the existing LSIB display fitting functions.

    The caller supplies a suitable local metric CRS and the evidence-based
    fixed vertices. This is a display candidate, subject to workbench review.
    """
    from pyproj import CRS, Transformer
    from shapely.geometry import LineString
    if kind not in ("land", "coast"):
        raise ValueError("Choose land or coast")
    projection = CRS.from_user_input(crs)
    if not projection.is_projected or any(axis.unit_conversion_factor != 1 for axis in projection.axis_info[:2]):
        raise ValueError("A local projected metre CRS is required")
    path = Path(__file__).resolve().parents[3] / "lsib" / "display-boundary-spline.py"
    spec = importlib.util.spec_from_file_location("display_boundary_spline", path)
    fitting = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fitting)
    helper = fitting.load_tool("lsib-ne-alignment")
    forward = Transformer.from_crs(4326, projection, always_xy=True)
    inverse = Transformer.from_crs(projection, 4326, always_xy=True)
    raw = [forward.transform(*p, errcheck=True) for p in coords]
    if len(raw) < 2 or not LineString(raw).is_simple:
        raise ValueError("A simple source line is required")
    stops = sorted({0, len(raw)-1, *fixed_indices})
    if stops[0] != 0 or stops[-1] != len(raw)-1:
        raise ValueError("Invalid fixed vertex index")
    fit = fitting.fit_arc if kind == "coast" else fitting.fit_land_arc
    result, diagnostics = [], []
    for start, end in zip(stops, stops[1:]):
        section = raw[start:end+1]
        ref = helper.IndexedBoundary(LineString(section))
        options = []
        for strength in fitting.STRENGTHS:
            try:
                points = fit(section, section[0], section[-1], strength)
                geographic = [list(inverse.transform(*p, errcheck=True)) for p in points]
                geographic[0], geographic[-1] = coords[start], coords[end]
                encoded = [forward.transform(*p, errcheck=True) for p in geographic]
                metrics = fitting.reach_metrics(helper, encoded, ref)
                if fitting.acceptable(metrics):
                    angle = fitting.angularity(helper, encoded)
                    rank = fitting.candidate_rank(metrics, angle, len(geographic))
                    options.append((rank, geographic, strength, metrics))
            except (ValueError, RuntimeError):
                continue
        if options:
            _, points, strength, metrics = min(options, key=lambda row: row[0])
            diagnostics.append({"start": start, "end": end, "strength": strength, "metrics": metrics})
        else:
            # A short straight section or an unsafe fit keeps its evidence.
            points = coords[start:end+1]
            diagnostics.append({"start": start, "end": end, "retained": True})
        result.extend(points if not result else points[1:])
    if not LineString(result).is_simple:
        raise ValueError("Combined candidate crosses itself")
    return {"displayCoordinates": result, "diagnostics": diagnostics,
            "crs": projection.to_string(), "kind": kind,
            "algorithmSha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def toolkit_line_preview(client, payload):
    """Stage a reviewed, display-prepared line against an explicitly selected ring.

    Endpoint changes and polygon creation still require their respective
    workbench operations. This uses the current directed ring edit contract.
    """
    from pyproj import Transformer
    import math
    exported = toolkit_export(payload["directory"])
    toolkit_line(exported, payload["candidateId"])
    # The exported line is evidence; the selected display derivative must
    # be explicitly supplied after applying the existing GIS policy.
    prepared = payload.get("prepared")
    if prepared is not None:
        if (prepared.get("sourceReceipt") != exported["receipt"]
                or prepared.get("candidateId") != payload["candidateId"]):
            raise ValueError("Prepared line belongs to a different Map Toolkit export")
        coords = prepared["displayCoordinates"]
    else:
        coords = payload["displayCoordinates"]
    if len(coords) < 2 or any(len(p) != 2 or not all(math.isfinite(n) for n in p)
                               or not (-180 <= p[0] <= 180 and -90 <= p[1] <= 90) for p in coords):
        raise ValueError("Invalid WGS84 display line")
    catalog = client.catalog(payload.get("revision"))
    revision = catalog["rev"]
    owner, day = payload["id"], payload["date"]
    client.binding(catalog, owner, day)
    # Same screen coordinate contract as the existing workbench.
    from compare import U
    project = Transformer.from_crs(4326, 8857, always_xy=True)
    def screen(point):
        return [v / U for v in project.transform(*point, errcheck=True)]
    start, end = screen(coords[0]), screen(coords[-1])
    base = {"rev": revision, "revision": revision.split(":")[0],
            "id": owner, "date": day}
    if catalog.get("worldFaces"):
        base["faceGeneration"]=selection_generation(client,base,payload)
    a = client.call("vertices", {**base, "position": start})
    b = client.call("vertices", {**base, "position": end})
    if (a["boundary"] != b["boundary"] or a["index"] == b["index"]
            # Match the workbench's inverse-projection round-trip tolerance.
            # The server itself uses the exact original endpoint coordinates.
            or math.dist(a["points"][a["index"]], start) > 1e-6
            or math.dist(b["points"][b["index"]], end) > 1e-6):
        raise ValueError("Display line endpoints must match exact existing ring vertices")
    if a["index"] > b["index"]:
        a,b=b,a
        coords=coords[::-1]
    result = client.preview({**base, "boundary": a["boundary"], "section": a["source"][a["index"]:b["index"]+1],
                             "inside": [screen(p) for p in coords[1:-1]]})
    return {**result, "sourceReceipt": exported["receipt"], "candidateId": payload["candidateId"]}


def selection_generation(client,base,payload):
    generation=client.call("faces",{**base,"ids":[]})["generation"]
    start=payload.get("faceGeneration",generation)
    if type(start) is not int or not 0<=start<=generation:
        raise ValueError("Unknown face generation")
    return start


def source_plan(client, payload):
    """Resolve one immutable selection and discover reusable sources in one call."""
    catalog = client.catalog(payload.get("revision"))
    revision = catalog["rev"]
    base = {"rev": revision, "revision": revision.split(":")[0],
            "id": payload["id"], "date": payload["date"]}
    selection = {**base, **{k: payload[k] for k in ("boundary", "section")}}
    if catalog.get("worldFaces"):
        selection["faceGeneration"]=selection_generation(client,base,payload)
    if "periodRange" in payload:
        selection["periodRange"] = payload["periodRange"]
    result = client.call("vertices", {**selection, "position": [0, 0],
                         "scope": True, "sourceRange": True})
    coords = result["coordinates"]
    bounds = [min(p[i] for p in coords) for i in (0, 1)] + [max(p[i] for p in coords) for i in (0, 1)]
    query = {**base, "mode": "sources", "bbox": bounds,
             **{k: payload[k] for k in ("term", "filters", "format", "limit") if k in payload}}
    sources = {"sources":[payload["source"]]} if payload.get("source") else client.call("review", query)
    return {"request": selection, "coordinates": coords, "fixedAnchors": result["fixedAnchors"],
            "bbox": bounds, "targets":result.get("targets",[]), "sources": sources["sources"]}


def align_source_line(coords, anchors, crs, kind, tolerance):
    """Fit only the source reach between existing fixed junctions."""
    from pyproj import Transformer
    from shapely.geometry import LineString, Point
    from shapely.ops import substring
    if not 0 < tolerance < float("inf"):
        raise ValueError("An evidence-based anchor tolerance in metres is required")
    forward = Transformer.from_crs(4326, crs, always_xy=True)
    inverse = Transformer.from_crs(crs, 4326, always_xy=True)
    line = LineString([forward.transform(*p, errcheck=True) for p in coords])
    fixed = [Point(forward.transform(*p, errcheck=True)) for p in anchors]
    distance = [line.distance(p) for p in fixed]
    if max(distance) > tolerance:
        raise ValueError("Source line does not match fixed junctions")
    offsets = [line.project(p) for p in fixed]
    if offsets[0] > offsets[-1]:
        line = LineString(list(line.coords)[::-1])
        offsets = [line.project(p) for p in fixed]
    if any(a >= b for a, b in zip(offsets, offsets[1:])):
        raise ValueError("Source line crosses or reorders fixed junctions")
    display, diagnostics = [], []
    for i, (a, b) in enumerate(zip(offsets, offsets[1:])):
        segment = substring(line, a, b)
        geo = [list(inverse.transform(*p, errcheck=True)) for p in segment.coords]
        geo[0], geo[-1] = anchors[i], anchors[i+1]
        prepared = prepare_line(geo, crs, kind)
        display.extend(prepared["displayCoordinates"] if not display else prepared["displayCoordinates"][1:])
        diagnostics.extend(prepared["diagnostics"])
    if not LineString(display).is_simple:
        raise ValueError("Prepared shared line crosses itself")
    return {"displayCoordinates": display, "anchorDistancesMetres": distance, "diagnostics": diagnostics}


def stage_source(client, payload):
    """Verify the current reviewed export and prepare one compact workbench draft."""
    from pyproj import Transformer
    if payload.get("workItem"):
        item=work_item(payload["workItem"])
        payload={**item,**payload}
    plan = work_item(payload["plan"])
    request = plan["request"]
    current = client.call("vertices", {**request, "scope": True, "sourceRange": True, "position": [0, 0]})
    if current["coordinates"] != plan["coordinates"] or current["fixedAnchors"] != plan["fixedAnchors"]:
        raise ValueError("Selected source reach changed; reopen the current plan")
    if payload.get("job"):
        if payload.get("changes"):
            changes=work_item(payload["changes"])
            changes=changes if isinstance(changes,list) else [changes]
            job=work_item(payload["job"])
            history=job.get("history",[])
            applied=[row.get("requested",row.get("command")) for row in history[-len(changes):]]
            if not changes or applied!=changes or (job.get("review") or {}).get("revision")!=job["revision"]:
                if (Path(payload["directory"])/"complete.json").exists():
                    raise ValueError("A different review requires a new export directory")
                toolkit_cli({"workspace":payload["workspace"],"operation":"revise",
                             "options":{"job":payload["job"],"changes":payload["changes"]}})
        toolkit_cli({"workspace": payload["workspace"], "operation":"export",
                     "options":{"job":payload["job"], "output":payload["directory"]}})
    exported = toolkit_export(payload["directory"])
    candidates=exported["review"]["selectedIds"]
    candidate_id=payload.get("candidateId") or (candidates[0] if len(candidates)==1 else None)
    selected = toolkit_line(exported, candidate_id)
    prepared = align_source_line(selected, current["fixedAnchors"], payload["crs"],
                                 payload["kind"], payload["anchorToleranceMetres"])
    from compare import U
    projector = Transformer.from_crs(4326, 8857, always_xy=True)
    inside = [[v/U for v in projector.transform(*p, errcheck=True)] for p in prepared["displayCoordinates"][1:-1]]
    draft = client.preview({**request, "inside": inside})
    return {**draft, "sourceReceipt": exported["receipt"], "candidateId": candidate_id,
            "preparation": {k:v for k,v in prepared.items() if k != "displayCoordinates"}}


def reserve_grid_checks(observations, anchors, width, height, corridor):
    """Reserve local observed intersections before fitting the source."""
    from math import dist
    if len(observations)<9 or len({p["id"] for p in observations})!=len(observations):
        raise ValueError("Nine distinct observed intersections are required for fit and independent checks")
    bounds=[min(p[i] for p in anchors) for i in (0,1)]+[max(p[i] for p in anchors) for i in (0,1)]
    margin=[max(32,corridor+2)/size+.08 for size in (width-1,height-1)]
    nearby=[p for p in observations if all(bounds[i]-margin[i]<=p["image"][i]<=bounds[i+2]+margin[i] for i in (0,1))]
    if len(nearby)<3:raise ValueError("Find three independently observed grid intersections near the selected reach")
    center=[(bounds[i]+bounds[i+2])/2 for i in (0,1)]
    reserved=[min(nearby,key=lambda p:dist(p["image"],center))]
    while len(reserved)<3:
        reserved.append(max((p for p in nearby if p not in reserved),
                            key=lambda p:min(dist(p["image"],q["image"]) for q in reserved)))
    return [p for p in observations if p not in reserved],reserved



def prepare_source_focus(payload,client=None):
    """Materialize only the selected original and produce a native-resolution focus."""
    from PIL import Image
    from pyproj import Transformer
    import math
    directory = Path(payload["directory"]).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    plan=work_item(payload["plan"]) if payload.get("plan") else None
    if payload.get("selection"):
        if plan or client is None:raise ValueError("Choose one existing plan or a new selection")
        plan=source_plan(client,{**payload["selection"],**({"source":payload["source"]} if payload.get("source") else {})})
    source=payload.get("source")
    if plan and not source:
        matches=[s for s in plan["sources"] if s["sha256"]==payload.get("sourceSha256")]
        if not payload.get("sourceSha256"):
            day=plan["request"]["date"]
            def supported(s):
                m=s.get("metadata",{})
                box=m.get("bbox")
                return (s.get("extentVerified") and not s.get("restricted") and s.get("format") in ("png","jpg","jpeg","webp")
                        and (m.get("license") or m.get("rights")) and isinstance(m.get("validFrom"),str) and isinstance(m.get("validTo"),str)
                        and m["validFrom"] and m["validTo"] and m["validFrom"]<=day<=m["validTo"] and all(box[i]<=plan["bbox"][i] and box[i+2]>=plan["bbox"][i+2] for i in (0,1)))
            matches=[s for s in plan["sources"] if supported(s)]
        if len(matches)!=1:raise ValueError("Select one verified source from the work item")
        source=matches[0]
    if not source:raise ValueError("Source selection required")
    expected = source["sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}",expected):
        raise ValueError("Verified source hash required")
    if payload.get("input"):
        original = Path(payload["input"]).resolve()
    else:
        # Use Pando's canonical archive decoder for the explicitly selected
        # source revision, independent of the library checkout's current HEAD.
        from history_sources import ROOT
        app = Path(payload["appRoot"]).resolve()
        if source["format"] not in ("png", "jpg", "jpeg", "webp"):
            raise ValueError("Choose one raster map; PDF needs an explicitly selected page")
        original = directory / (expected + "." + source["format"])
        if not original.exists():
            script = """
import {decodeArchiveEntry} from './tools/data/library-context.mjs';
import {execFileSync} from 'node:child_process';
const [root,revision,path,hash]=process.argv.slice(1);
if(!/^[0-9a-f]{40}$/.test(revision)||!path.startsWith('reports/')||path.split('/').some(p=>p==='..'))throw Error('Invalid source revision or path');
import {edition} from './tools/data/library-editions.mjs';
const index=edition(revision).index;
const entry=index.files[path];
if(!entry||entry.sha256!==hash||entry.bytes>64*1024*1024)throw Error('Source identity or size differs');
process.stdout.write(decodeArchiveEntry(root,entry,revision,{fetch:true}));
"""
            data = subprocess.check_output(["node", "--input-type=module", "-e", script, str(ROOT),
                                            source["revision"], source["path"], expected], cwd=app)
            if hashlib.sha256(data).hexdigest() != expected:
                raise ValueError("Archived source hash changed")
            with original.open("xb") as output:
                output.write(data)
    if original.stat().st_size>64*1024*1024 or hashlib.sha256(original.read_bytes()).hexdigest() != expected:
        raise ValueError("Selected original source hash changed")
    focus = dict(payload["focus"])
    from PIL import ImageOps
    with Image.open(original) as raw:
        if raw.width * raw.height > 60_000_000:
            raise ValueError("Select an existing verified native-resolution crop for this large source")
        orientation = raw.getexif().get(274,1)
        width,height = (raw.height,raw.width) if orientation in (5,6,7,8) else (raw.width,raw.height)
        def transform(points):
            if not focus.get("controlCrs"):
                return points
            project = Transformer.from_crs(focus["controlCrs"],4326,always_xy=True)
            return [{**p,"coordinate":list(project.transform(*p["coordinate"],errcheck=True))} for p in points]
        if focus.get("observations"):
            if focus.get("gridConfirmed") is not True:
                raise ValueError("Confirm the printed grid and source datum before selecting controls")
            if focus.get("controls") or focus.get("checks"):
                raise ValueError("Choose observed grid or explicit fitting/check controls")
            focus["controls"],focus["checks"]=reserve_grid_checks(
                focus.pop("observations"),focus["anchors"],width,height,focus.get("corridorPixels",12))
        focus["controls"],focus["checks"]=transform(focus["controls"]),transform(focus["checks"])
        focus.pop("controlCrs",None)
        controls = focus["controls"]+focus["checks"]
        points = [*focus["anchors"],*[p["image"] for p in controls]]
        if any(len(p)!=2 or any(not math.isfinite(v) or not 0<=v<=1 for v in p) for p in points):
            raise ValueError("Original image UV coordinates required")
        path = original
        provenance={**payload.get("provenance",{}),"originalSha256":expected,
                    "archiveReference":source.get("path"),"archiveRevision":source.get("revision")}
        if width*height>16_777_216:
            pad=max(32,focus.get("corridorPixels",12)+2)
            x,y=[max(0,math.floor(min(p[i] for p in points)*size)-pad) for i,size in enumerate((width-1,height-1))]
            right,bottom=[min(size+1,math.ceil(max(p[i] for p in points)*size)+pad+1) for i,size in enumerate((width-1,height-1))]
            w,h=right-x,bottom-y
            if w*h>16_777_216:
                raise ValueError("Controls and reach exceed the 16MP crop budget; select a smaller source reach")
            def local(p):return [(p[0]*(width-1)-x)/(w-1),(p[1]*(height-1)-y)/(h-1)]
            focus["anchors"]=[local(p) for p in focus["anchors"]]
            for point in controls:point["image"]=local(point["image"])
            provenance["sourceCrop"]={"x":x,"y":y,"width":w,"height":h,"originalWidth":width,"originalHeight":height}
            key=hashlib.sha256(json.dumps([expected,x,y,w,h]).encode()).hexdigest()
            path=directory/(key+".png")
            receipt=path.with_suffix(".receipt.json")
            if receipt.exists():
                saved=json.loads(receipt.read_text(encoding="utf8"))
                if saved!={"originalSha256":expected,"crop":provenance["sourceCrop"],
                           "sha256":hashlib.sha256(path.read_bytes()).hexdigest()}:
                    raise ValueError("Existing source crop receipt differs")
            else:
                with ImageOps.exif_transpose(raw) as oriented:
                    crop=oriented.crop((x,y,right,bottom))
                    if not path.exists():
                        with path.open("xb") as output:crop.save(output,format="PNG")
                    else:
                        with Image.open(path) as prior:
                            if prior.size!=(w,h) or prior.tobytes()!=crop.tobytes():
                                raise ValueError("Existing source crop differs from original")
                with receipt.open("x",encoding="utf8") as output:
                    json.dump({"originalSha256":expected,"crop":provenance["sourceCrop"],
                               "sha256":hashlib.sha256(path.read_bytes()).hexdigest()},output)
        focus["sourceSha256"]=hashlib.sha256(path.read_bytes()).hexdigest()
    key=hashlib.sha256(json.dumps(focus,sort_keys=True).encode()).hexdigest()
    focus_path=directory/(key+".focus.json")
    provenance_path=directory/(key+".source.json")
    for file,value in [(focus_path,focus),(provenance_path,provenance)]:
        text=json.dumps(value,ensure_ascii=False,sort_keys=True)
        if file.exists() and file.read_text(encoding="utf8")!=text:
            raise ValueError("Existing source focus differs")
        if not file.exists():
            with file.open("x",encoding="utf8") as output:output.write(text)
    result={"input":str(path),"focus":str(focus_path),"provenance":str(provenance_path)}
    if payload.get("job"):
        result["analysis"]=toolkit_cli({"workspace":payload["workspace"],"operation":"analyze",
                                        "options":{**result,"job":payload["job"],"date":payload.get("date") or plan["request"]["date"]}})
    return result



def toolkit_cli(payload):
    """Use the permanent Toolkit checkout, not a version-specific installed cache."""
    root = Path(payload["workspace"]).resolve()
    command = root / "plugins/pando-map-tools/scripts/map.mjs"
    if not command.is_file():
        raise ValueError("Map Toolkit source checkout is missing")
    operation = payload["operation"]
    allowed = {"analyze": {"input", "source", "source-dir", "job", "page", "date", "rect", "focus", "provenance", "model", "languages", "projection", "max-pixels"},
               "revise": {"job", "changes"}, "export": {"job", "output"}}
    options = payload["options"]
    if operation not in allowed or set(options) - allowed[operation]:
        raise ValueError("Invalid Map Toolkit operation options")
    args = ["node", str(command), operation, "--workspace", str(root)]
    for name, value in options.items():
        args.extend(["--"+name, json.dumps(value, separators=(",", ":")) if isinstance(value, (dict, list)) else str(value)])
    output = subprocess.run(args, cwd=root, check=True, stdout=subprocess.PIPE, text=True, encoding="utf-8")
    return json.loads(output.stdout)



def work_item(value):
    return json.loads(Path(value).read_text(encoding="utf8")) if isinstance(value,str) else value


def main():
    # Choose the work once before importing the request handler or starting
    # any children. Never change a running server's process-wide environment.
    if os.environ.get("CODEX_THREAD_ID") and not os.environ.get("PANDO_REVIEW_TEST_BRANCH"):
        os.environ.setdefault("PANDO_MAP_WORK", os.environ["CODEX_THREAD_ID"])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("rooms", "catalog", "faces", "face-preview", "face-save", "face-publications", "face-prepare", "face-publish", "review", "recommend", "sources", "vertices",
                                            "check", "difference", "preview", "save", "toolkit-export",
                                            "toolkit-prepare", "toolkit-preview", "source-plan", "toolkit-stage", "toolkit-run", "source-focus"))
    parser.add_argument("--output",type=Path,help="Store workflow state in a task-owned file instead of printing coordinate arrays")
    args = parser.parse_args()
    payload = json.load(sys.stdin)
    client = Workbench()
    if os.environ.get("PANDO_MAP_WORK") and args.command in (
            "faces","vertices","check","review","recommend","face-preview","face-save",
            "face-publications","face-prepare","face-publish","preview","save"):
        import world_faces
        if world_faces.restore_needed():
            client.call("publications",dict(action="restoreWork",work=world_faces.map_sync.WORK))
    if args.command == "rooms":
        result = client.call("rooms", payload)
    elif args.command in ("face-publications","face-prepare","face-publish"):
        import world_faces
        revision=payload["revision"]
        if args.command=="face-publications":
            result=world_faces.publication_list(revision,stamps=payload.get("stamps"))
        else:
            result=world_faces.store(revision,publish=args.command=="face-publish",
                                     token=payload.get("token"),stamps=payload.get("stamps"))
    elif args.command in ("face-preview","face-save"):
        result=client.call(args.command[5:],{**payload,"rev":client.catalog(payload["revision"])["rev"]})
    elif args.command == "faces":
        result=client.call("faces",{**payload,"rev":client.catalog(payload["revision"])["rev"]})
    elif args.command == "catalog":
        catalog = client.catalog(payload.get("revision"))
        result = {"rev": catalog["rev"], "rows": catalog["rows"]}
    elif args.command in ("review", "recommend", "sources"):
        targets = payload["targets"]
        if args.command == "sources":
            targets = [{**target, "mode": "sources"} for target in targets]
        result = client.batch(targets, payload.get("revision"), recommend=args.command == "recommend",
                              compact=payload.get("compact", True))
    elif args.command in ("vertices", "check", "difference"):
        catalog = client.catalog(payload.get("revision"))
        rev = catalog["rev"]
        result = client.call(args.command, {**payload, "rev": rev, "revision": rev.split(":")[0],
                             "hash": client.binding(catalog, payload["id"], payload["date"])[2]})
    elif args.command == "preview":
        request = payload.get("request")
        if request is None:
            revision = payload["revision"]
            request = {"rev": revision, "revision": revision.split(":")[0], "repairs": payload["repairs"]}
        result = client.preview(request)
    elif args.command == "save":
        result = client.save(work_item(payload["draft"]), work_item(payload["approval"]), payload["reason"])
    elif args.command == "source-plan":
        result = source_plan(client, payload)
    elif args.command == "toolkit-stage":
        result = stage_source(client, payload)
    elif args.command == "source-focus":
        result = prepare_source_focus(payload,client)
    elif args.command == "toolkit-run":
        result = toolkit_cli(payload)
    elif args.command == "toolkit-preview":
        result = toolkit_line_preview(client, payload)
    elif args.command == "toolkit-prepare":
        exported = toolkit_export(payload["directory"])
        coords = toolkit_line(exported, payload["candidateId"])
        result = {**prepare_line(coords, payload["crs"], payload["kind"], payload.get("fixedIndices", [])),
                  "sourceReceipt": exported["receipt"], "candidateId": payload["candidateId"]}
    else:
        result = toolkit_export(payload["directory"])
        if payload.get("compact", True):
            result["features"] = [{
                "candidateId": feature["properties"]["source"]["details"]["candidateId"],
                "type": feature["geometry"]["type"],
            } for feature in result["features"]]
    if args.output:
        with args.output.open("x",encoding="utf8") as output:
            json.dump(result,output,ensure_ascii=False,separators=(",",":"),allow_nan=False)
        result={"output":str(args.output),"command":args.command,
                "targets":len(result.get("preview",{}).get("targets",[])),
                "sources":len(result.get("sources",[]))}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False))


if __name__ == "__main__":
    main()
