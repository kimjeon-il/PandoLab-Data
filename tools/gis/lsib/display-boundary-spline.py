"""Fit and verify 1:10M coastal and national boundary reaches."""

import argparse
from collections import defaultdict
from contextlib import closing
from copy import deepcopy
import importlib.util
from functools import lru_cache
from itertools import groupby
import json
from pathlib import Path
import sqlite3
import sys

import numpy as np
from pyproj import Transformer
from scipy.interpolate import make_splprep
from shapely import clip_by_rect, coverage_is_valid, line_merge, segmentize, union_all
from shapely.geometry import LinearRing, LineString, Point, Polygon, box, shape
from shapely.ops import substring, transform


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SCREEN = load_tool('display_coast_screen')

STRENGTHS = (190, 140, 105, 75, 45)
MAX_P95 = 1000
MAX_DEVIATION = 2000
SAMPLE_STEP = 50
CHORD_ERROR = 55
SOURCE_GENERALIZATION_TOLERANCES = (500, 250, 125, 62.5, 31.25, 15.625)


def peak_turn_degrees(coords):
    vectors = np.diff(np.asarray(coords), axis=0)
    vectors = vectors[np.linalg.norm(vectors, axis=1) > 1e-6]
    if len(vectors) < 2:
        return 0.0
    if np.array_equal(coords[0], coords[-1]):
        vectors = np.vstack((vectors, vectors[0]))
    a, b = vectors[:-1], vectors[1:]
    cross = a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]
    return float(np.degrees(np.abs(np.arctan2(cross, (a*b).sum(axis=1)))).max())


def generalize_source_arc(line):
    """Prepare a 1:10M reference before fitting with a separate display encoding."""
    closed = line.is_ring
    original_face = Polygon(line) if closed else None
    for tolerance in SOURCE_GENERALIZATION_TOLERANCES:
        candidate = line.simplify(tolerance, preserve_topology=True)
        if candidate.is_empty or not candidate.is_simple:
            continue
        if (candidate.coords[0], candidate.coords[-1]) != (line.coords[0], line.coords[-1]):
            continue
        if closed:
            face = Polygon(candidate)
            if not candidate.is_ring or not face.is_valid or face.is_empty:
                continue
            if face.intersection(original_face).area < .9 * face.union(original_face).area:
                continue
        return candidate
    return line


def fit_arc(raw, start, finish, strength):
    """Fit a cubic to generalized source stations and encode its display polyline."""
    line = generalize_source_arc(LineString(raw))
    steps = min(1800, max(4, int(np.ceil(line.length / 100))))
    u = np.linspace(0, 1, steps + 1)
    points = np.asarray(line.coords)
    stations = np.r_[0, np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
    samples = np.column_stack([np.interp(u * line.length, stations, axis) for axis in points.T])
    samples[0], samples[-1] = start, finish
    periodic = start == finish
    weights = None if periodic else np.r_[1000, np.ones(steps - 1), 1000]
    spline, _ = make_splprep(samples.T, u=u, w=weights, s=len(samples)*strength**2,
                            bc_type='periodic' if periodic else None)
    curve = spline(np.linspace(0, 1, max(16, int(np.ceil(line.length / 65))) + 1)).T
    curve[0], curve[-1] = start, finish
    if periodic and (not Polygon(curve).is_valid or Polygon(curve).is_empty):
        raise ValueError('Invalid fitted coastal ring')
    dense = LineString(curve)
    turn_limit = max(25, peak_turn_degrees(curve) + 5)
    simplified = dense
    for tolerance in (CHORD_ERROR, CHORD_ERROR / 2, CHORD_ERROR / 4, CHORD_ERROR / 8):
        candidate = dense.simplify(tolerance, preserve_topology=True)
        if candidate.is_simple and peak_turn_degrees(candidate.coords) <= turn_limit:
            simplified = candidate
            break
    result = list(simplified.coords)
    if len(result) < (4 if periodic else 2) or not simplified.is_simple:
        raise ValueError('The fit collapses or crosses the boundary')
    return result


def fit_land_arc(raw, start, finish, strength):
    """Keep surveyed corners with two straight arms as interpolation anchors."""
    points = np.asarray(raw)
    vectors = np.diff(points, axis=0)
    measures = np.r_[0, np.cumsum(np.linalg.norm(vectors, axis=1))]
    a, b = vectors[:-1], vectors[1:]
    angles = np.abs(np.degrees(np.arctan2(a[:,0]*b[:,1]-a[:,1]*b[:,0], (a*b).sum(axis=1))))
    line = LineString(raw)
    cuts = [0]
    for i in np.flatnonzero(angles >= 25) + 1:
        m = measures[i]
        if min(m, line.length - m) < 380:
            continue
        arms = (substring(line, m-380, m), substring(line, m, m+380))
        if all(arm.hausdorff_distance(LineString([arm.coords[0],arm.coords[-1]])) <= 4 for arm in arms):
            cuts.append(int(i))
    cuts.append(len(raw)-1)
    encoded = []
    for left, right in zip(cuts, cuts[1:]):
        begin = start if left == 0 else tuple(raw[left])
        end = finish if right == len(raw)-1 else tuple(raw[right])
        part = LineString(raw[left:right+1])
        if part.hausdorff_distance(LineString([part.coords[0],part.coords[-1]])) <= 4:
            segment = [begin, end]
        else:
            segment = fit_arc(raw[left:right+1],begin,end,strength)
        encoded.extend(segment[1:] if encoded else segment)
    return encoded


def rings(geometry):
    parts = geometry['coordinates']
    for i, polygon in enumerate([parts] if geometry['type'] == 'Polygon' else parts):
        for j, ring in enumerate(polygon):
            yield (i, j), ring


def match_closed_coast(display, sources):
    face = Polygon(display)
    candidates = []
    if not face.is_valid or not face.area:
        return None
    for line in sources:
        if not line.is_ring or len(line.coords) < 4:
            continue
        source = Polygon(line)
        if not source.is_valid or not face.intersects(source):
            continue
        shared = face.intersection(source).area
        iou = shared / (face.area + source.area - shared)
        if iou >= .55:
            candidates.append((iou, line))
    candidates.sort(key=lambda row: row[0], reverse=True)
    if not candidates or (len(candidates) > 1 and candidates[0][0]-candidates[1][0] < .03):
        return None
    line = candidates[0][1]
    if Polygon(line).exterior.is_ccw != face.exterior.is_ccw:
        line = LineString(list(line.coords)[::-1])
    pivot = line.project(Point(display.coords[0]))
    if pivot < 1e-8 or line.length-pivot < 1e-8:
        return line
    return LineString(list(substring(line,pivot,line.length).coords)[:-1]
                      + list(substring(line,0,pivot).coords))


def edge_key(a, b):
    return tuple(sorted((a, b)))


def edges(document):
    index = defaultdict(set)
    for ident, record in document.items():
        for _, ring in rings(record['geometry']):
            for a, b in zip(ring, ring[1:]):
                index[edge_key(tuple(a), tuple(b))].add(ident)
    return index


def replace_arc(ring, before, after):
    """Replace one directed, possibly wrapped ring reach."""
    ring = list(map(tuple, ring))
    before, after = list(map(tuple, before)), list(map(tuple, after))
    end = len(ring) - 1
    body = ring[:-1] * 2
    hits = [i for i in range(end) if ring[i] == before[0] and body[i:i+len(before)] == before]
    closed = len(before) == len(ring) and len(after) >= 4 and after[0] == after[-1]
    if len(hits) != 1 or not closed and (before[0] != after[0] or before[-1] != after[-1]):
        raise ValueError('The fixed-endpoint reach must occur exactly once')
    if closed:
        return after
    i = hits[0]
    j = i + len(before) - 1
    if j <= end:
        return ring[:i] + after + ring[j+1:]
    remaining = after[:-1] + body[j:i+end]
    return remaining + remaining[:1]


def replace_geometry(geometries, targets, before, after):
    if len(targets) > 1 and (before[0] != after[0] or before[-1] != after[-1]):
        raise ValueError('A shared boundary must keep both endpoints')
    result = {}
    for i, owner in enumerate(targets):
        a, b = (before, after) if i == 0 else (before[::-1], after[::-1])
        geometry = deepcopy(geometries[owner])
        matches = []
        for _, ring in rings(geometry):
            if list(a[0]) not in ring and tuple(a[0]) not in ring:
                continue
            try:
                matches.append((ring, replace_arc(ring, a, b)))
            except ValueError:
                continue
        if len(matches) != 1:
            raise ValueError('The reciprocal boundary is ambiguous')
        ring, changed = matches[0]
        if LinearRing(ring).is_ccw != LinearRing(changed).is_ccw:
            raise ValueError('Shoreline or boundary edit reverses ring orientation')
        ring[:] = changed
        result[owner] = geometry
    return result


def line_parts(geom):
    if geom.geom_type == 'LineString':
        return [] if geom.is_empty else [geom]
    if hasattr(geom, 'geoms'):
        return [line for part in geom.geoms for line in line_parts(part)]
    return []


def source_code(identifier):
    if identifier.startswith('d34b00a1-'):
        return bytes.fromhex(identifier[-6:]).decode('ascii')
    return {'KOS': 'XKS', 'SDS': 'SSD', 'KAS': 'XSQ'}.get(identifier, identifier)


def source_lines(db, extent, country, peer, read_geometry):
    bounds = extent.bounds
    west, south, east, north = bounds
    if peer == 'COAST':
        table = 'DoS_WP_Shoreline'
        query = """
          SELECT fid FROM DoS_WP_Shoreline WHERE fid IN
          (SELECT id FROM rtree_DoS_WP_Shoreline_geom
           WHERE minx<=? AND maxx>=? AND miny<=? AND maxy>=?)
        """
        args = (east, west, north, south)
    else:
        table = 'DoS_LSIB_11_4'
        query = """
          SELECT fid FROM DoS_LSIB_11_4
          WHERE ((CC1_GENC3=? AND CC2_GENC3=?) OR (CC1_GENC3=? AND CC2_GENC3=?))
          AND STATUS='International Boundary'
        """
        args = (source_code(country), source_code(peer), source_code(peer), source_code(country))
    raw_rows = [(fid, line_parts(clip_by_rect(read_geometry(table,fid), *bounds)))
                for (fid,) in db.execute(query,args)]
    rows = [(fid, part) for fid, parts in raw_rows for part in parts]
    if not rows:
        return table, [], []
    return table, list(dict.fromkeys(fid for fid,_ in rows)), line_parts(line_merge(union_all([part for _,part in rows])))


def reach_metrics(helper, coords, reference):
    values = helper.boundary_metrics(coords, reference, sample_step=SAMPLE_STEP)
    return [dict(p95=round(float(a), 3), maximum=round(float(b), 3),
                 above1km=round(float(c), 3), longestAbove1km=round(float(d), 3)) for a,b,c,d in values]


def acceptable(metrics):
    return all(row['p95'] <= MAX_P95 and row['maximum'] <= MAX_DEVIATION
               and row['longestAbove1km'] <= 1000 for row in metrics)


def severity(metrics):
    return max(row['p95'] for row in metrics), max(row['maximum'] for row in metrics)


def angularity(helper, coords):
    line = helper.IndexedBoundary(LineString(coords))
    count = max(2, int(np.ceil(line.measures[-1] / 120)))
    return peak_turn_degrees(line.interpolate(np.linspace(0, line.measures[-1], count+1)))


def topology_ok(work, changed, peers):
    try:
        tested = {key: shape(geometry) for key,geometry in changed.items()}
        if any(not polygon.is_valid or polygon.is_empty for polygon in tested.values()):
            return False
        for key, polygon in tested.items():
            for other_key in peers:
                if key == other_key:
                    continue
                other = tested.get(other_key)
                if other is None:
                    other = shape(work[other_key])
                if polygon.intersection(other).area > 1e-12:
                    return False
        return len(tested) == 1 or coverage_is_valid(list(tested.values()))
    except Exception:
        return False


def project_boundary(line, transformer):
    """Preserve long geographic straight segments, including treaty parallels."""
    return transform(transformer.transform, segmentize(line, 0.02))


UTM_REGIONS = ('middle-east','north-africa','west-africa','east-africa','central-africa',
               'southern-africa','central-asia','south-asia','southeast-asia','northeast-asia')


def country_projection(geometry, region, extent_bounds=None):
    if region == 'europe':
        return 'EPSG:3035'
    if region not in UTM_REGIONS:
        raise ValueError('Unrecognized spline review region')
    parts = extent_bounds.get('parts') if isinstance(extent_bounds, dict) else None
    polygons = [Polygon(ring) for (part, hole), ring in rings(geometry)
                if hole == 0 and (parts is None or part in parts)]
    if extent_bounds and parts is None:
        scope = shape(extent_bounds) if isinstance(extent_bounds, dict) else box(*extent_bounds)
        polygons = [polygon.intersection(scope) for polygon in polygons if polygon.intersects(scope)]
    if not polygons:
        raise ValueError('No country polygon in the requested projection extent')
    center = max(polygons, key=lambda polygon: polygon.area).centroid
    if not -80 <= center.y < 84:
        raise ValueError('Country lies outside the UTM latitude range')
    zone = min(60, int((center.x + 180) // 6) + 1)
    return f'EPSG:{(32600 if center.y >= 0 else 32700) + zone}'


def country_edition(document, target, db, helper, read_geometry, locked, extent_bounds=None, projection='EPSG:3035',
                    *, eligible_edges=None, protected_edges=frozenset(), replace_matching=False,
                    coast_screen=None):
    part_selection = set(extent_bounds['parts']) if isinstance(extent_bounds,dict) and 'parts' in extent_bounds else None
    scope = None if part_selection is not None else (
        shape(extent_bounds) if isinstance(extent_bounds,dict) else (box(*extent_bounds) if extent_bounds else None))
    indexed = edges(document)
    baseline = document[target]['geometry']
    work = {key: row['geometry'] for key,row in document.items()}
    to_m = Transformer.from_crs(4326, projection, always_xy=True)
    from_m = Transformer.from_crs(projection, 4326, always_xy=True)
    edits, reviewed = [], []
    peers = {owner for key, owners in indexed.items() if target in owners for owner in owners}
    adjacent = {owner for owner,g in work.items()
                if shape(g).envelope.intersects(shape(baseline).envelope)}
    neighbors = peers | adjacent
    order_refs = {}
    for loc, ring in rings(baseline):
        coords = list(map(tuple, ring))
        attrs = []
        for a,b in zip(coords, coords[1:]):
            owners = indexed[edge_key(a,b)] - {target}
            key = edge_key(a,b)
            if (key in protected_edges or (eligible_edges is not None and key not in eligible_edges)
                    or (part_selection is not None and loc[0] not in part_selection)
                    or (scope is not None and not scope.covers(LineString([a,b])))):
                attrs.append('OUTSIDE')
            elif len(owners)>1:
                attrs.append('AMBIGUOUS')
            elif owners:
                owner = next(iter(owners))
                attrs.append(('LOCKED:' if edge_key(a,b) in locked else '') + owner)
            else:
                attrs.append('INLAND-WATER' if loc[1] else 'COAST')
        if not attrs:
            continue
        if attrs[0] == attrs[-1] and len(set(attrs))>1:
            offset = next(i for i,v in enumerate(attrs) if v != attrs[0])
            coords, attrs = coords[offset:-1]+coords[:offset+1], attrs[offset:]+attrs[:offset]
        cursor = 0
        for peer, group in groupby(attrs):
            start = cursor
            cursor += len(list(group))
            before = coords[start:cursor+1]
            row = {'ring':loc,'peer':peer,'from':before[0],'to':before[-1],
                   'verticesBefore':len(before)}
            if peer in ('OUTSIDE','INLAND-WATER'):
                reviewed.append(dict(row,status='outside-scope'))
                continue
            if peer == 'AMBIGUOUS':
                reviewed.append(dict(row,status='held',reason='ownership or range requires a verified cut'))
                continue
            if peer.startswith('LOCKED:'):
                reviewed.append(dict(row,peer=peer.split(':',1)[1],status='shared-reused'))
                continue
            raw_bounds = LineString(before).envelope.buffer(.16).bounds
            extent = np.asarray(raw_bounds) * 4
            region = box(*np.r_[np.floor(extent[:2]),np.ceil(extent[2:])]/4)
            cache_key = (peer, tuple(region.bounds))
            if cache_key not in order_refs:
                table, ids, lines = source_lines(db, region, target, peer, read_geometry)
                if len(order_refs)>=12:
                    del order_refs[next(iter(order_refs))]
                order_refs[cache_key] = (table,ids,[helper.IndexedBoundary(project_boundary(line,to_m)) for line in lines if line.length>0])
            table, ids, references = order_refs[cache_key]
            if not references:
                reviewed.append(dict(row,status='held',reason='no counterpart in the selected source'))
                continue
            points = np.column_stack(to_m.transform(*np.asarray(before).T))
            # A parallel foreign coastline is never a match for a known shared edge.
            # Long reaches are matched by progression and heading along a single source.
            closed = match_closed_coast(LineString(points),[ref.line for ref in references]) if peer=='COAST' and before[0]==before[-1] else None
            if closed is not None:
                references = [helper.IndexedBoundary(closed)]
                routes = [dict(indices=[0,len(before)-1],referenceComponent=0,sourceMeasureMetres=[0,closed.length])]
            else:
                routes = helper.review_routes(points,references,max_offset=3500 if peer=='COAST' else 2500)
            for route in routes:
                left, right = route['indices']
                original = before[left:right+1]
                section_row = dict(row,**{'from':original[0],'to':original[-1],
                                         'verticesBefore':len(original),'sourceLayer':table})
                if 'referenceComponent' not in route:
                    reviewed.append(dict(section_row,status='held',reason='source reach correspondence unresolved'))
                    continue
                m,n = route['sourceMeasureMetres']
                line = references[route['referenceComponent']].line
                raw_line = substring(line, min(m,n), max(m,n))
                if raw_line.geom_type != 'LineString' or raw_line.length < 20:
                    reviewed.append(dict(section_row,status='held',reason='source reach is too short to compare'))
                    continue
                raw = list(raw_line.coords)[::1 if m<n else -1]
                ref = helper.IndexedBoundary(LineString(raw))
                old_points = points[left:right+1]
                displayed = np.asarray(project_boundary(LineString(original), to_m).coords)
                old_metrics = reach_metrics(helper,displayed,ref)
                old_angles = angularity(helper,displayed)
                old_p95, old_worst = severity(old_metrics)
                # A source bend omitted by a straight display segment must still be recoverable.
                turn_limit = max(old_angles, angularity(helper, raw)) + 9
                fixed = (tuple(old_points[0]),tuple(old_points[-1]))
                options = []
                recipients = [target] if peer=='COAST' else [target,peer]
                screen_fit = coast_screen if peer == 'COAST' else None
                strengths = screen_fit['smoothingPx'] if screen_fit else STRENGTHS
                for strength in strengths:
                    try:
                        if screen_fit:
                            candidate = SCREEN.fit_screen_arc(raw, *fixed, strength, screen_fit)
                        elif peer == 'COAST':
                            candidate = fit_arc(raw, *fixed, strength)
                        else:
                            candidate = fit_land_arc(raw, *fixed, strength)
                    except ValueError:
                        continue
                    xx, yy = from_m.transform(*np.asarray(candidate).T)
                    after = [(round(x,10),round(y,10)) for x,y in zip(xx,yy)]
                    after[0],after[-1] = original[0],original[-1]
                    if after==original:
                        continue
                    encoded = np.asarray(project_boundary(LineString(after), to_m).coords)
                    candidate_metric = reach_metrics(helper,encoded,ref)
                    if not acceptable(candidate_metric):
                        continue
                    angle = angularity(helper, encoded)
                    p95, worst = severity(candidate_metric)
                    if angle > turn_limit:
                        continue
                    if not replace_matching:
                        if p95 > old_p95 + 5 or worst > old_worst + 10:
                            continue
                        if old_worst < 1 and worst > old_worst:
                            continue
                        if (p95, worst) >= (old_p95, old_worst) and angle >= old_angles:
                            continue
                    # At comparable source accuracy, preserve curvature before minimizing vertices.
                    if screen_fit:
                        rank = (int(angle // 5), len(after), p95, worst)
                    else:
                        rank = (int(p95 // CHORD_ERROR), int(angle // 5), worst, len(after))
                    options.append((rank,strength,after,candidate_metric))
                accepted = None
                for _,strength,after,metric in sorted(options,key=lambda option:option[0]):
                    try:
                        changed = replace_geometry(work,recipients,original,after)
                    except ValueError:
                        continue
                    if not topology_ok(work,changed,neighbors):
                        continue
                    accepted = strength, after, metric, changed
                    break
                if accepted is None:
                    if acceptable(old_metrics):
                        reviewed.append(dict(section_row,status='retained',before=old_metrics,
                                             reason='The continuously matched current reach passes the position limits and no valid fit improves it.',
                                             checkedAgainst=table))
                    else:
                        reviewed.append(dict(section_row,status='held',before=old_metrics,
                                             reason='no verified improvement inside the error and topology limits'))
                    continue
                strength, after, metric, changed = accepted
                work.update(changed)
                if peer!='COAST':
                    locked.update(edge_key(a,b) for a,b in zip(after,after[1:]))
                edits.append(dict(owners=recipients,before=original,after=after,reference=dict(
                    layer=table,featureIds=ids,interval=[m,n]),metricsBefore=old_metrics,metricsAfter=metric))
                reviewed.append(dict(section_row,status='corrected',verticesAfter=len(after),
                                     smoothing=strength,smoothingUnit='CSS-px' if screen_fit else 'm',before=old_metrics,after=metric))
    changes = [dict(id=ident,before=document[ident]['ref'],geometry=geo) for ident,geo in work.items()
               if geo is not document[ident]['geometry']]
    return changes, edits, reviewed, sorted(neighbors|{target})


def review_locks(document, receipts):
    available = edges(document)
    locked = set()

    def confirm(arcs, expected):
        for a,b in zip(arcs,arcs[1:]):
            edge = edge_key(tuple(a),tuple(b))
            if available.get(edge) != expected:
                raise ValueError('A predecessor shared edge does not match the current data pin')
            locked.add(edge)

    for receipt in receipts:
        if receipt['method'] != 'boundary-approximation-spline':
            raise ValueError('Expected a predecessor spline review')
        target = receipt['target']
        for edit in receipt['edits']:
            if len(edit['owners']) == 2:
                confirm(edit['after'], set(edit['owners']))
        current = [list(map(tuple, ring[:-1])) for _, ring in rings(document[target]['geometry'])]
        for row in receipt['sections']:
            peer = row['peer']
            if row['status'] not in ('retained','shared-reused') or peer not in document or peer == target:
                continue
            a, b = tuple(row['from']), tuple(row['to'])
            expected = {target, peer}
            matches = []
            for ring in current:
                if a not in ring or b not in ring:
                    continue
                start = ring.index(a)
                repeated = ring + ring
                end = repeated.index(b, start + 1)
                coordinates = repeated[start:end + 1]
                if all(available.get(edge_key(x, y)) == expected for x, y in zip(coordinates, coordinates[1:])):
                    matches.append(coordinates)
            if len(matches) != 1:
                raise ValueError('A predecessor shared edge does not match the current data pin')
            confirm(matches[0], expected)
    return locked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path)
    parser.add_argument('--target',required=True)
    parser.add_argument('--region', choices=('europe', *UTM_REGIONS), default='europe')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--locked-receipt',action='append',type=Path,default=[])
    args = parser.parse_args()
    document = json.load(sys.stdin)
    target = args.target
    extent = document.get('bounds',{}).get(target)
    projection = country_projection(document['countries'][target]['geometry'], args.region, extent)
    helper = load_tool('lsib-ne-alignment')
    decode = load_tool('lsib-display-coverage').gpkg_geometry
    locked = review_locks(document['countries'],
                          [json.loads(path.read_text(encoding='utf-8')) for path in args.locked_receipt])
    with closing(sqlite3.connect(args.source.resolve().as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
        @lru_cache(maxsize=24)
        def read_geometry(table, fid):
            blob, = db.execute(f'SELECT geom FROM {table} WHERE fid=?',(fid,)).fetchone()
            return decode(blob)

        changes, edits, sections, scope = country_edition(document['countries'], target, db, helper, read_geometry,
                                                           locked, extent, projection)
    receipt = dict(schemaVersion=1,baseline=document['revision'],method='boundary-approximation-spline',
                   projection=projection,target=target,scope=scope,source=document['source'],
                   changes=changes,edits=edits,sections=sections)
    path = args.output / (target + '.json')
    working = path.with_suffix('.pending')
    with working.open('w',encoding='utf-8') as output:
        json.dump(receipt,output,ensure_ascii=False,separators=(',',':'))
    working.replace(path)
    print(target,[row['id'] for row in changes],
          {name: sum(row['status']==name for row in sections)
           for name in ('corrected','retained','held','shared-reused','outside-scope')},flush=True)


if __name__ == '__main__':
    main()
