"""Create a review queue for the current Viewer shoreline.

The world snapshot contains the committed library revision, physical GeoJSON
and the active country geometries keyed by Viewer identity. Inventory offsets
refer to the original physical rings. The dissolved land is used only to
exclude internal boundaries. Screening records proposals for review and does
not publish or apply adjustments.
"""
import argparse
import gzip
import json
import math
import re
import sqlite3
import time
from array import array
from collections import Counter
from pathlib import Path

import numpy as np
import shapely as sh
from pyproj import Geod
from shapely.geometry import LineString, Point, Polygon, box

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--world", type=Path, required=True, help="Pinned Viewer snapshot JSON")
parser.add_argument("--source", type=Path, help="World Polygons 11.4 GeoPackage")
parser.add_argument("--reviews", type=Path, required=True, help="Directory of prior coastline receipts")
parser.add_argument("--output", type=Path, required=True)
parser.add_argument("--inventory-only", action="store_true")
parser.add_argument("--scope", type=Path, help="JSON array of existing coordinate chains to rescreen")
args = parser.parse_args()
if not args.source and not args.inventory_only:
    parser.error("--source is required for a source comparison")
root = args.output
reports = args.reviews
root.mkdir(parents=True, exist_ok=True)
for path in ("inventory.json", "screen.jsonl", "candidate.jsonl", "ambiguous.jsonl", "reviewable.jsonl.gz", "screen-summary.json"):
    if (root / path).exists():
        parser.error(f"Output already exists: {root / path}")
d = json.loads(args.world.read_text(encoding="utf8"))

def polygons(geometry):
    if geometry.geom_type == "Polygon":
        return [geometry]
    return [part for item in getattr(geometry, "geoms", ()) for part in polygons(item)]

def exterior_arrays(geometry):
    if geometry["type"] == "Polygon":
        return [geometry["coordinates"]]
    return geometry["coordinates"]

def edges(line):
    return zip(line, line[1:])

def edge_key(a, b):
    a, b = tuple(a), tuple(b)
    return (a, b) if a <= b else (b, a)

def source_owner(owner, entities):
    if not owner:
        return None
    ids = entities[owner].get('ids')
    code = owner.removeprefix('state:')
    if ids is None:
        return code if re.fullmatch('[A-Z]{3}', code) else None
    states = {value[6:] for value in ids if re.fullmatch('state:[A-Z]{3}', value)}
    if code in states:
        return code
    return next(iter(states)) if len(states) == 1 else None

def build_inventory(world):
    physical_rings = exterior_arrays(world["physical"])
    parts = [Polygon(polygon[0], polygon[1:]) for polygon in physical_rings if polygon]
    repaired = [part if part.is_valid else sh.make_valid(part) for part in parts]
    dissolved = sh.union_all([poly for part in repaired for poly in polygons(part)])
    # Filling holes determines contact with an exterior connected to the sea.
    # Dissolve once more so an island in an enclosed lake cannot create invalid
    # overlapping polygon interiors in the coverage test.
    land = sh.union_all([Polygon(part.exterior) for part in polygons(dissolved)])
    sh.prepare(land)

    owners = {}
    for owner, entry in world["entities"].items():
        for polygon in exterior_arrays(entry["geometry"]):
            for a, b in edges(polygon[0]):
                key = edge_key(a, b)
                old = owners.get(key)
                owners[key] = owner if old is None or old == owner else ""
    reviewed = set()
    for path in sorted(reports.glob("*-receipt.json")):
        receipt = json.loads(path.read_text(encoding="utf8"))
        reviewed.update(edge_key(a, b) for item in receipt["sections"] for a, b in edges(item["after"]))
    duplicates = Counter(edge_key(a, b) for polygon in physical_rings for a, b in edges(polygon[0]))
    geodesic = Geod(ellps="WGS84")
    result = []
    for polygon_index, polygon in enumerate(physical_rings):
        ring = polygon[0]
        points = np.asarray(ring, dtype=float)
        vectors = np.diff(points, axis=0)
        lengths = np.linalg.norm(vectors, axis=1)
        normal = np.column_stack((-vectors[:, 1], vectors[:, 0])) / np.maximum(lengths[:, None], 1e-12)
        probes = normal * np.minimum(lengths * .01, 1e-6)[:, None]
        left, right = [], []
        for fraction in (.25, .5, .75):
            centers = points[:-1] + fraction * vectors
            left.append(sh.contains_xy(land, *(centers + probes).T))
            right.append(sh.contains_xy(land, *(centers - probes).T))
        land_left, land_right = np.all(left, axis=0), np.all(right, axis=0)
        coast = (land_left & ~np.any(right, axis=0)) | (land_right & ~np.any(left, axis=0))
        inland = land_left & land_right
        ranges = []
        for edge_index, (a, b) in enumerate(edges(ring)):
            key = edge_key(a, b)
            owner = owners.get(key)
            if a == b or duplicates[key] > 1:
                status = "component-seam-or-duplicate"
            elif key in reviewed:
                status = "applied"
            elif any(abs(x[0]) == 180 or abs(x[1]) == 90 for x in (a, b)) or abs(a[0] - b[0]) >= 180:
                status = "generation-constraint"
            elif inland[edge_index]:
                status = "inland"
            elif not coast[edge_index]:
                status = "shoreline-unconfirmed"
            else:
                status = "awaiting-comparison"
            if ranges and ranges[-1][2:] == [status, owner] and edge_index - ranges[-1][0] < 16:
                ranges[-1][1] = edge_index + 1
            else:
                ranges.append([edge_index, edge_index + 1, status, owner])
        if len(ranges) == 1 and ranges[0][2] == "awaiting-comparison" and ring[0] == ring[-1]:
            first, last, status, owner = ranges[0]
            midpoint = first + (last - first) // 2
            ranges = [(first, midpoint, status, owner), (midpoint, last, status, owner)]
        for first, last, status, owner in ranges:
            arc = ring[first:last + 1]
            x, y = zip(*arc)
            result.append({"polygon": polygon_index, "firstEdge": first, "pastEdge": last,
                           "owner": owner, "status": status, "start": arc[0], "end": arc[-1],
                           "extent": [min(x), min(y), max(x), max(y)],
                           "lengthM": round(geodesic.line_length(x, y))})
    return {"baseline": world["baseline"], "ranges": result,
            "coverage": Counter(row["status"] for row in result)}

inventory = build_inventory(d)
(root / "inventory.json").write_text(json.dumps(inventory, separators=(",", ":")), encoding="utf8")
print(json.dumps(inventory["coverage"]), flush=True)
if args.inventory_only:
    raise SystemExit(0)

world = d
physical = exterior_arrays(world['physical'])
rows = inventory['ranges']
scope = None if args.scope is None else {
    edge_key(a, b) for line in json.loads(args.scope.read_text(encoding='utf8')) for a, b in edges(line)
}

def key(a, b):
    a, b = tuple(a), tuple(b)
    return (a, b) if a <= b else (b, a)

def bounds_overlap(a, b):
    return a[0] <= b[2] and a[1] <= b[3] and a[2] >= b[0] and a[3] >= b[1]

# Reuse prior decisions when both fixed endpoints still identify an exact
# ordered arc of the currently pinned physical geometry.
previous = {}
known_points = set()
for path in sorted(reports.glob('*-receipt.json')):
    receipt = json.loads(path.read_text(encoding='utf8'))
    for hold in receipt.get('retained', []):
        if hold.get('disposition', 'retained-route-difference') == 'retained-route-difference' and hold.get('start') and hold.get('end'):
            endpoints = (tuple(hold['start']), tuple(hold['end']))
            known_points.update(endpoints)
            previous[endpoints] = (hold.get('disposition', 'retained-route-difference'), hold.get('area',''), hold.get('reason',''), path.name)

protected = {}
for polygon in physical:
    ring = [tuple(p) for p in polygon[0][:-1]]
    points = {p: i for i, p in enumerate(ring) if p in known_points}
    for (a,b), hold in previous.items():
        if a not in points or b not in points:
            continue
        i,j = sorted((points[a],points[b]))
        forward, wrapped = ring[i:j+1], ring[j:]+ring[:i+1]
        if len(forward) < 2 or len(wrapped) < 2:
            continue
        path = min((forward, wrapped), key=lambda x: LineString(x).length)
        for c,d in zip(path,path[1:]):
            protected[key(c,d)] = hold

def lines_from(geom):
    if geom.geom_type == 'LineString':
        return [geom] if not geom.is_empty else []
    return [line for part in geom.geoms for line in lines_from(part)]

def working_ranges(row):
    arc = physical[row['polygon']][0][row['firstEdge']:row['pastEdge'] + 1]
    start = 0
    status = None
    for i, (p,q) in enumerate(zip(arc,arc[1:])):
        edge = key(p,q)
        decision = protected.get(edge) if scope is None or edge in scope else ('outside-scope', '', '', '')
        if i and decision != status:
            yield row['firstEdge'] + start, arc[start:i+1], status
            start = i
        status = decision
    if len(arc) > 1:
        yield row['firstEdge'] + start, arc[start:], status

tasks = []
outcomes = []
for i,row in enumerate(rows):
    viewer_owner = row.get('owner')
    owner = source_owner(viewer_owner, world['entities'])
    if row['status'] != 'awaiting-comparison':
        outcomes.append({'range':i,'status':row['status']})
        continue
    for start,arc,decision in working_ranges(row):
        item={'range':i,'startEdge':start,'owner':owner,'viewerOwner':viewer_owner,'start':arc[0],'end':arc[-1],
              'ownershipStatus':'matched' if owner else 'unresolved'}
        if decision:
            outcomes.append({**item,'status':decision[0],'area':decision[1],'reason':decision[2],'receipt':decision[3]})
        else:
            tasks.append((item,arc))
print('queued',len(tasks),'protected source edges',len(protected),flush=True)

started=time.monotonic()
source_path=args.source.resolve()
uri=source_path.as_uri()+'?mode=ro&immutable=1'
raw_lines=[]
fid_by_index=array('i')
part_by_index=array('i')
with sqlite3.connect(uri,uri=True) as db:
    crs=db.execute("select srs_id from gpkg_geometry_columns where table_name='DoS_WP_Shoreline'").fetchone()
    if crs != (4326,):
        raise ValueError(f'Unexpected GeoPackage shoreline CRS: {crs}')
    for fid, blob in db.execute('select fid,geom from DoS_WP_Shoreline order by fid'):
        geom=sh.from_wkb(memoryview(blob)[8+[0,32,48,48,64][(blob[3]>>1)&7]:].tobytes())
        for part,line in enumerate(lines_from(geom)):
            if line.is_empty or line.length==0:
                continue
            raw_lines.append(line)
            fid_by_index.append(fid)
            part_by_index.append(part)
        if fid%100000==0:
            print('indexed features',fid,'parts',len(raw_lines),round(time.monotonic()-started),flush=True)
source_tree=sh.STRtree(raw_lines)
print('source index loaded',len(raw_lines),round(time.monotonic()-started,1),flush=True)

def project_geometry(line, midpoint, scale):
    return sh.transform(line, lambda coords: (coords-midpoint)*scale)

def samples(line, count):
    return sh.line_interpolate_point(line, np.linspace(0, 1, count), normalized=True)

def backwards(stations):
    return float(np.maximum(0, -np.diff(stations)).sum())

def anchored_routes(line, metric, endpoint_a, endpoint_b):
    start, end = metric.project(endpoint_a), metric.project(endpoint_b)
    if start == end:
        return
    coords = np.asarray(metric.coords)
    raw = np.asarray(line.coords)
    stations = np.r_[0, np.cumsum(np.linalg.norm(np.diff(coords, axis=0), axis=1))]
    length = stations[-1]
    reverse = start > end
    intervals = [(min(start, end), max(start, end), reverse)]
    if line.is_ring:
        intervals.append((max(start, end), min(start, end) + length, not reverse))
        coords = np.concatenate((coords, coords[1:]))
        raw = np.concatenate((raw, raw[1:]))
        stations = np.concatenate((stations, length + stations[1:]))
        metric = LineString(coords)
    for lo, hi, reverse in intervals:
        first = max(0, int(np.searchsorted(stations, lo, side='right')) - 1)
        last = min(len(raw)-1, int(np.searchsorted(stations, hi, side='left')))
        if first >= last:
            continue
        exact = [tuple(p) for p in raw[first:last+1]]
        clipped = [metric.interpolate(lo).coords[0], *(tuple(p) for p, station in
                   zip(coords[first+1:last], stations[first+1:last]) if lo < station < hi),
                   metric.interpolate(hi).coords[0]]
        if reverse:
            exact.reverse()
            clipped.reverse()
        yield exact, LineString(clipped), hi-lo


def examine(item, arc):
    old = LineString(arc)
    midpoint = np.array(old.centroid.coords[0])
    scale = np.array([111320*max(.04, math.cos(math.radians(midpoint[1]))), 111132])
    old_m = project_geometry(old, midpoint, scale)
    dist = old_m.length
    if not dist:
        return 'generation-constraint', 'Degenerate existing edge.', None
    tolerance = min(420, dist*.04)
    display = sh.simplify(old_m, tolerance)
    count = max(12, min(70, len(arc)*3))
    old_positions = samples(display, count)
    endpoint_a, endpoint_b = Point(old_m.coords[0]), Point(old_m.coords[-1])
    padding = min(16000, max(4000, dist*.24))
    options = []
    near = {}
    for extent in (padding, min(64000, padding*4)):
        lowx, lowy, highx, highy = old.bounds
        dx, dy = extent/scale
        for i in source_tree.query(box(lowx-dx, lowy-dy, highx+dx, highy+dy)):
            i = int(i)
            if i in near:
                continue
            projected = project_geometry(raw_lines[i], midpoint, scale)
            if old_m.distance(projected) <= extent:
                near[i] = projected
        if len(near) > 800:
            return 'review-required', 'Dense shoreline network requires branch review.', None
        if not near:
            continue
        merged = sh.line_merge(sh.MultiLineString([raw_lines[i] for i in sorted(near)]))
        options = []
        for line in lines_from(merged):
            metric = project_geometry(line, midpoint, scale)
            a, b = metric.distance(endpoint_a), metric.distance(endpoint_b)
            if max(a, b) > max(250, dist*.24):
                continue
            for raw, clipped, raw_length in anchored_routes(line, metric, endpoint_a, endpoint_b):
                shown = sh.simplify(clipped, tolerance)
                if shown.is_empty or not shown.is_simple or shown.length == 0:
                    continue
                positions = samples(shown, count)
                back = max(backwards(sh.line_locate_point(display, positions))/display.length,
                           backwards(sh.line_locate_point(shown, old_positions))/shown.length)
                spread = max(float(np.percentile(sh.distance(old_positions, shown), 90)),
                             float(np.percentile(sh.distance(positions, display), 90)))
                delta = float(sh.hausdorff_distance(display, shown, densify=.25))
                ratio = shown.length/display.length
                score = spread + delta*.3 + max(a, b) + back*dist + abs(1-ratio)*dist*.4
                after = [tuple(arc[0]), *(tuple(np.asarray(p)/scale+midpoint) for p in shown.coords
                          if tuple(round(float(v), 6) for v in np.asarray(p)/scale+midpoint) not in
                          (tuple(arc[0]), tuple(arc[-1]))), tuple(arc[-1])]
                options.append((score, after, raw, back, delta, ratio, spread, a, b, raw_length/dist))
        if options:
            break
    if not options:
        reason = 'No continuous source path anchored at both ends.' if near else 'No shoreline in the expanded source search.'
        return 'evidence-insufficient', reason, None
    options.sort(key=lambda x:x[0])
    score, after, route, back, delta, ratio, spread, a, b, raw_ratio = options[0]
    ambiguous = len(options)>1 and options[1][0] < max(score*1.5,score+dist*.018)
    metrics = {'backtrackingRatio':back,'hausdorffM':delta,'lengthRatio':ratio,'rawLengthRatio':raw_ratio,
               'spread90M':spread,'anchorOffsetsM':[a,b]}
    row = {'region':str(item['range'])+'-'+str(item['startEdge']),'code':item['owner'],'viewerOwner':item['viewerOwner'],
           'label':str(item['owner'])+' coast '+str(item['range'])+' / '+str(item['startEdge']),
           'before':arc,'after':after,'route':route,'indexes':[0,len(route)-1],
           'toleranceM':tolerance,'projection':{'lon':float(midpoint[0]),'lat':float(midpoint[1])},
           'lengthKm':dist/1000,'examinedKm':dist/1000,**metrics}
    if ambiguous:
        return 'review-required','Competing continuous source alignments.',row
    whole_route = not (back>.035 or not .82<=ratio<=1.27 or spread/dist>.08 or delta/dist>.18 or max(a,b)/dist>.13)
    if not whole_route and (back>.08 or delta/dist>.30 or max(a,b)/dist>.20):
        return 'review-required','Whole-route order, length or relative deviation differs.',row
    route_edges={key(a,b) for a,b in zip(route,route[1:])}
    route_line=LineString(route)
    refs=[]
    found=set()
    for index in sorted(near):
        line=raw_lines[index]
        if not bounds_overlap(line.bounds,old.bounds) and not line.intersects(route_line):
            continue
        pts=list(line.coords)
        new={key(a,b) for a,b in zip(pts,pts[1:])}&route_edges
        if new-found:
            refs.append({'fid':fid_by_index[index],'part':part_by_index[index]})
            found.update(new)
        if found==route_edges:
            break
    if found!=route_edges:
        return 'evidence-insufficient','Could not trace all candidate edges to the original GeoPackage.',None
    row['sourceParts']=refs
    if not whole_route:
        return 'review-required','Whole-route order, length or relative deviation differs.',row
    return 'candidate','Source edge lineage and whole-route screening passed.',row

counts=Counter(r['status'] for r in outcomes)
accepted=0
curves=0
with (root/'screen.jsonl').open('w',encoding='utf8') as ledger, (root/'candidate.jsonl').open('w',encoding='utf8') as candidates, (root/'ambiguous.jsonl').open('w',encoding='utf8') as review, gzip.open(root/'reviewable.jsonl.gz','wt',encoding='utf8') as narrower:
    for row in outcomes:
        ledger.write(json.dumps(row,separators=(',',':'))+'\n')
    for k,(item,arc) in enumerate(tasks,1):
        route_status,reason,row=examine(item,arc)
        status=route_status
        if route_status=='candidate' and item['ownershipStatus']=='unresolved':
            status='generation-constraint'
        counts[status]+=1
        record={**item,'status':status,'reason':reason,'routeStatus':route_status}
        if status!=route_status:
            record['generationReason']='No compatible current territorial entity.'
        if row:
            record.update({p:row[p] for p in ['lengthKm','hausdorffM','backtrackingRatio','lengthRatio','rawLengthRatio','spread90M','anchorOffsetsM']})
        ledger.write(json.dumps(record,separators=(',',':'))+'\n')
        if status=='candidate':
            candidates.write(json.dumps(row,separators=(',',':'))+'\n')
            accepted+=1
        elif row:
            review.write(json.dumps({**record,'before':row['before'],'after':row['after']},separators=(',',':'))+'\n')
            if route_status=='review-required' and row.get('sourceParts') and item['ownershipStatus']=='matched':
                narrower.write(json.dumps(row,separators=(',',':'))+'\n')
            curves+=1
        if k%100==0 or k==len(tasks):
            ledger.flush();candidates.flush();review.flush()
        if k%1000==0 or k==len(tasks):
            print('scanned',k,'of',len(tasks),'candidates',accepted,'seconds',round(time.monotonic()-started,1),flush=True)
(root/'screen-summary.json').write_text(json.dumps({'baseline':world['baseline'],'ranges':len(rows),'attempted':len(tasks),
 'count':counts,'comparisonCurves':curves,'seconds':round(time.monotonic()-started,2)},indent=2),encoding='utf8')
print(json.dumps(counts),flush=True)
