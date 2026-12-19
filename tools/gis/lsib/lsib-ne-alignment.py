"""Align selected NE display boundaries while retaining their existing vertices."""

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
from hashlib import file_digest, sha256
import importlib.util
from itertools import groupby
import json
from pathlib import Path
import sqlite3

import numpy as np
from pyproj import Transformer
from shapely import STRtree, coverage_is_valid, get_parts, line_locate_point, line_merge, linestrings, points, union_all
from shapely.geometry import LineString, Point, box, shape
from shapely.ops import substring, transform


PROBE_SPACING = 2000
CONTINUOUS_PROBE_SPACING = 250
SOURCE_SEPARATION = 140
METRIC_SAMPLE_STEP = 12.5
PROJECTION = 3035
COAST_EXTENT = (28.4, 43.55, 30.2, 45.6)
COAST_LAYER = "DoS_WP_Shoreline"
EDGE_SCALE = (.90, 1.10)
TURN_DELTA = np.deg2rad(12)
ACUTE_TURN = np.deg2rad(135)


def stations(coords):
    return np.r_[0, np.cumsum(np.linalg.norm(np.diff(coords, axis=0), axis=1))]


class IndexedBoundary:
    def __init__(self, line):
        self.line = line
        self.coords = np.asarray(line.coords)
        self.measures = stations(self.coords)
        vectors = np.diff(self.coords, axis=0)
        lengths = np.linalg.norm(vectors, axis=1)
        keep = lengths > 0
        self.starts = self.coords[:-1][keep]
        self.vectors = vectors[keep]
        self.lengths = lengths[keep]
        self.starts_at = self.measures[:-1][keep]
        self.tree = STRtree(linestrings(np.stack([self.starts, self.coords[1:][keep]], axis=1)))

    def project(self, coords):
        # Make ties deterministic at shared vertices and independent of tree visitation order.
        (probe, segment), distances = self.tree.query_nearest(points(coords), return_distance=True)
        order = np.lexsort((segment, probe))
        first = np.r_[True, np.diff(probe[order]) != 0]
        selected = order[first]
        if not np.array_equal(probe[selected], np.arange(len(coords))):
            raise ValueError("Could not project every boundary probe")
        segment = segment[selected]
        v = self.vectors[segment]
        length = self.lengths[segment]
        fraction = np.clip(np.sum((coords - self.starts[segment]) * v, axis=1) / length**2, 0, 1)
        return self.starts_at[segment] + fraction * length, distances[selected]

    def interpolate(self, measures):
        return np.column_stack([np.interp(measures, self.measures, col) for col in self.coords.T])


def ordered_component_sections(rows, vertex_measures):
    matches = defaultdict(list)
    for index, row in enumerate(rows):
        if "referenceComponent" in row:
            matches[row["referenceComponent"]].append(index)
    selected = set()
    for candidates in matches.values():
        best = (0, [])
        for sign in (1, -1):
            chains = []
            for index in candidates:
                start, finish = (sign * x for x in rows[index]["sourceMeasureMetres"])
                if start >= finish:
                    continue
                weight, chain = max(((w, c) for end, w, c in chains if end <= start),
                                    key=lambda item: item[0], default=(0, []))
                left, right = rows[index]["indices"]
                choices = (weight + vertex_measures[right] - vertex_measures[left], [*chain, index])
                chains.append((finish, *choices))
                if choices[0] > best[0]:
                    best = choices
        selected.update(best[1])
    return [row if index in selected else {"indices": row["indices"]} for index, row in enumerate(rows)]


def review_routes(coords, references, *, max_offset):
    """Resolve continuous, directionally consistent correspondence before making edit sections."""
    vertex_measures = stations(coords)
    total = vertex_measures[-1]
    count = max(5, int(np.ceil(total / PROBE_SPACING)) + 1)
    measures = np.linspace(0, total, count)
    probes = np.column_stack([np.interp(measures, vertex_measures, col) for col in coords.T])
    steps = np.diff(measures)
    cells = np.arange(count - 1)
    left, right = np.maximum(0, cells - 2), np.minimum(count - 1, cells + 3)
    display_span = measures[right] - measures[left]
    display_vectors = probes[right] - probes[left]
    interval_by_edge = np.searchsorted(measures[1:], (vertex_measures[1:] + vertex_measures[:-1]) / 2)
    probe_index = STRtree(points(probes))
    best = np.full(count - 1, np.inf)
    second = best.copy()
    chosen = np.full(count - 1, -1, dtype=int)
    tracks = []
    for index, source in enumerate(references):
        west, south, east, north = source.line.bounds
        nearby = np.sort(probe_index.query(box(west-max_offset, south-max_offset, east+max_offset, north+max_offset)))
        eligible = nearby[:-1][np.diff(nearby) == 1]
        if len(eligible) < 3:
            continue
        # A cell needs both endpoints within max_offset. Its direction and median
        # still use the same neighboring probes, including ones outside the box.
        needed = np.unique(np.clip(eligible[:, None] + np.arange(-2, 4), 0, count - 1))
        locations, offsets = source.project(probes[needed])
        projected = source.interpolate(locations)
        starts = np.searchsorted(needed, eligible)
        finishes = np.searchsorted(needed, eligible + 1)
        lo = np.searchsorted(needed, left[eligible])
        hi = np.searchsorted(needed, right[eligible])
        source_vectors = projected[hi] - projected[lo]
        display = display_vectors[eligible]
        directions = np.sum(source_vectors * display, axis=1)
        scale = np.linalg.norm(source_vectors, axis=1) * np.linalg.norm(display, axis=1)
        advance = locations[finishes] - locations[starts]
        span = locations[hi] - locations[lo]
        near = (offsets[starts] <= max_offset) & (offsets[finishes] <= max_offset)
        for sign in (1, -1):
            valid = np.flatnonzero(near & (sign * advance >= -.9 * steps[eligible])
                & (abs(advance) <= 4 * steps[eligible]) & (sign * span >= .4 * display_span[eligible])
                & (sign * span <= 3.5 * display_span[eligible]) & (directions > .35 * scale))
            runs = [run for run in np.split(valid, np.flatnonzero(np.diff(eligible[valid]) != 1) + 1) if len(run) >= 3]
            if not runs:
                continue
            valid = np.concatenate(runs)
            positions = eligible[valid]
            costs = np.array([np.median(offsets[a:b+1]) for a,b in zip(lo[valid],hi[valid])])
            wins = costs < best[positions]
            second[positions] = np.where(wins, best[positions], np.minimum(second[positions], costs))
            best[positions[wins]] = costs[wins]
            chosen[positions[wins]] = len(tracks)
            tracks.append((index, sign))

    chosen[second <= best + SOURCE_SEPARATION] = -1

    ranges = []
    start = 0
    for track, edges in groupby(chosen[interval_by_edge]):
        finish = start + sum(1 for _ in edges)
        row = {"indices": [start, finish]}
        if track >= 0:
            index, sign = tracks[track]
            # Keep noisy local projections from crossing over each other at internal cuts.
            lo = max(0, np.searchsorted(measures, vertex_measures[start], side="right") - 1)
            hi = min(len(measures), np.searchsorted(measures, vertex_measures[finish]) + 1)
            locations, _ = references[index].project(probes[lo:hi])
            ordered = sign * np.maximum.accumulate(sign * locations)
            endpoints = np.interp(vertex_measures[[start, finish]], measures[lo:hi], ordered)
            if sign * (endpoints[1] - endpoints[0]) >= .35 * (vertex_measures[finish] - vertex_measures[start]):
                row.update(referenceComponent=index, sourceMeasureMetres=endpoints.tolist())
        ranges.append(row)
        start = finish
    return ordered_component_sections(ranges, vertex_measures)


def fit_continuous_arc(coords, reference, *, smoothing_metres, taper_metres):
    """Estimate a continuous displacement along one confirmed reference reach."""
    arc = IndexedBoundary(LineString(coords))
    if not isinstance(reference, IndexedBoundary):
        reference = IndexedBoundary(reference)
    if min(arc.line.length, reference.line.length, smoothing_metres, taper_metres) <= 0:
        raise ValueError("Continuous alignment requires nonzero lengths")

    count = int(np.ceil(arc.line.length / CONTINUOUS_PROBE_SPACING)) + 1
    measures = np.linspace(0, arc.line.length, count)
    probes = arc.interpolate(measures)
    positions, _ = reference.project(probes)
    offsets = reference.interpolate(positions) - probes

    sigma = smoothing_metres / (measures[1] - measures[0])
    radius = max(1, int(3 * sigma))
    kernel = np.exp(-.5 * (np.arange(-radius, radius + 1) / sigma) ** 2)
    kernel /= kernel.sum()
    field = np.column_stack([
        np.convolve(np.pad(component, radius, mode="edge"), kernel, mode="valid")
        for component in offsets.T
    ])
    phase = np.minimum(1, np.minimum(measures, arc.line.length - measures) / taper_metres)
    tapered_field = field * (phase * phase * (3 - 2 * phase))[:, None]

    result = coords + np.column_stack([
        np.interp(arc.measures, measures, component) for component in tapered_field.T
    ])
    result[[0, -1]] = coords[[0, -1]]
    return result


def rings(geometry):
    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    return (ring for polygon in polygons for ring in polygon)


def components(geometry):
    merged = line_merge(geometry)
    return [line for line in get_parts(merged) if line.geom_type == "LineString" and not line.is_empty]


def load_coastline(path):
    loader = importlib.util.spec_from_file_location("coverage", Path(__file__).with_name("lsib-display-coverage.py"))
    source = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(source)
    west, south, east, north = COAST_EXTENT
    extent = box(west, south, east, north)
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        records = db.execute(
            "SELECT rowid, geom FROM DoS_WP_Shoreline WHERE rowid IN "
            "(SELECT id FROM rtree_DoS_WP_Shoreline_geom WHERE minx<=? AND maxx>=? AND miny<=? AND maxy>=?)",
            (east, west, north, south),
        )
        coast = [(rowid, source.gpkg_geometry(blob).intersection(extent)) for rowid, blob in records]
    return components(union_all([line for _, line in coast])), [rowid for rowid, _ in coast]


def shared_sections(entries):
    owners = defaultdict(set)
    for entry in entries:
        if entry["id"] == "ROU":
            continue
        for ring in rings(entry["geometry"]):
            coords = list(map(tuple, ring))
            for a, b in zip(coords, coords[1:]):
                owners[(b, a)].add(entry["id"])
    romania, = (entry for entry in entries if entry["id"] == "ROU")
    ring, = rings(romania["geometry"])
    ring = list(map(tuple, ring))
    labels = []
    for a, b in zip(ring, ring[1:]):
        peers = owners.get((a, b), set())
        if len(peers) > 1:
            raise ValueError("The pinned boundary has more than two owners")
        labels.append(next(iter(peers), "COAST"))
    end = 0
    for owner, edges in groupby(labels):
        start = end
        end += sum(1 for _ in edges)
        yield owner, start, ring[start:end + 1]


def directed_metrics(source, target, sample_step):
    count = max(2, int(np.ceil(source.measures[-1] / sample_step)))
    step = source.measures[-1] / count
    samples = source.interpolate(np.r_[0, (np.arange(count) + .5) * step, source.measures[-1]])
    _, deviations = target.project(samples)
    outside = deviations[1:-1] > 1000
    cuts = np.flatnonzero(np.diff(np.r_[False, outside, False]))
    longest = max((stop - start for start, stop in zip(cuts[::2], cuts[1::2])), default=0)
    return [np.quantile(deviations[1:-1], .95), np.max(deviations), outside.sum() * step, longest * step]


def boundary_metrics(arc, reference, *, sample_step=METRIC_SAMPLE_STEP):
    arc = IndexedBoundary(LineString(arc))
    return np.array([directed_metrics(arc, reference, sample_step), directed_metrics(reference, arc, sample_step)])


def compare_distances(arc, reference):
    return boundary_metrics(arc.coords, IndexedBoundary(reference))[:, :2]


def turns(coords):
    edges = np.diff(coords, axis=0)
    heading = np.arctan2(edges[:, 1], edges[:, 0])
    return np.angle(np.exp(1j * np.diff(heading)))


def outline_violations(before, after):
    edge_scale = np.linalg.norm(np.diff(after, axis=0), axis=1) / np.linalg.norm(np.diff(before, axis=0), axis=1)
    old_turn, new_turn = turns(before), turns(after)
    angle_delta = np.angle(np.exp(1j * (new_turn - old_turn)))
    return ((edge_scale < EDGE_SCALE[0]) | (edge_scale > EDGE_SCALE[1]),
            (abs(angle_delta) > TURN_DELTA) | ((abs(old_turn) <= ACUTE_TURN) & (abs(new_turn) > ACUTE_TURN)))


def keeps_outline(before, after):
    return not any(mask.any() for mask in outline_violations(before, after))


def rewrite(geometries, edits):
    next_shapes = deepcopy(geometries)
    for geometry in next_shapes.values():
        for ring in rings(geometry):
            for i, p in enumerate(ring):
                if tuple(p) in edits:
                    ring[i] = edits[tuple(p)]
    return next_shapes


def topology(geometries, samples):
    faces = {name: shape(value) for name, value in geometries.items()}
    return (all(face.is_valid for face in faces.values())
            and coverage_is_valid(list(faces.values()))
            and all([name for name, face in faces.items() if face.covers(Point(*xy))] == owners
                    for xy, owners in samples))


def refine_reviewed_reach(document, bounds, *, smoothing_metres, taper_metres):
    entries = document["active"]
    geometries = {entry["id"]: entry["geometry"] for entry in entries}
    start, finish = bounds
    feature = document["reference"]
    meta = feature["properties"]
    owner, = {meta[key].strip() for key in ("CC1_GENC3", "CC2_GENC3")} - {"ROU"}
    shared = list(shared_sections(entries))
    if not any(peer == owner and offset <= start < finish < offset + len(chain)
               for peer, offset, chain in shared):
        raise ValueError("The reviewed reach must lie on one shared border")

    forward = Transformer.from_crs(4326, PROJECTION, always_xy=True).transform
    inverse = Transformer.from_crs(PROJECTION, 4326, always_xy=True).transform
    line, = components(shape(feature["geometry"]))
    reference = transform(forward, line)
    ring, = rings(geometries["ROU"])
    projected = np.column_stack(forward(*zip(*ring)))
    arc = projected[start:finish + 1]
    positions = line_locate_point(reference, points(arc[[0, -1]]))
    target = substring(reference, float(min(positions)), float(max(positions)))
    if not .65 * LineString(arc).length <= target.length <= 2.8 * LineString(arc).length:
        raise ValueError("The reviewed reference and display reach have incompatible lengths")
    moved = fit_continuous_arc(arc, target, smoothing_metres=smoothing_metres, taper_metres=taper_metres)
    before = compare_distances(LineString(arc), target)
    after = compare_distances(LineString(moved), target)
    if np.min(before - after) < -.05 or np.max((before - after)[:, 0]) < 5:
        raise ValueError("Continuous alignment did not improve the reviewed reach")

    lon, lat = inverse(moved[1:-1, 0], moved[1:-1, 1])
    edits = {tuple(old): list(new) for old, new in zip(ring[start + 1:finish], zip(lon, lat))}
    next_shapes = rewrite(geometries, edits)
    if ({key for key in next_shapes if next_shapes[key] != geometries[key]} != {"ROU", owner}
            or not topology(next_shapes, document["samples"])):
        raise ValueError("The refined border failed shared coverage or water sample checks")
    new_ring, = rings(next_shapes["ROU"])
    new_projected = np.column_stack(forward(*zip(*new_ring)))
    if not keeps_outline(np.vstack([projected[-2], projected, projected[1]]),
                         np.vstack([new_projected[-2], new_projected, new_projected[1]])):
        raise ValueError("The refined border changed the NE outline beyond the allowed limits")

    sections = []
    for peer, offset, chain in shared:
        end = offset + len(chain) - 1
        cuts = [offset, *[cut for cut in bounds if offset < cut < end], end]
        for left, right in zip(cuts, cuts[1:]):
            row = {"owner": peer, "indices": [left, right], "ends": [ring[left], ring[right]],
                   "lengthMetres": LineString(projected[left:right + 1]).length}
            if (left, right) == (start, finish):
                row.update(status="corrected", method="continuous-displacement", sourceId=meta["ID"],
                           beforeMetres=before.tolist(), afterMetres=after.tolist(),
                           sourceMeasureMetres=positions.tolist(), probeSpacingMetres=CONTINUOUS_PROBE_SPACING,
                           smoothingMetres=smoothing_metres, taperMetres=taper_metres)
            else:
                row.update(status="held", reason="outside-reviewed-reach")
            sections.append(row)
    return {"schemaVersion": 1, "method": "ne-connected-arc-displacement", "baseline": document["revision"],
            "target": "ROU", "scope": sorted(geometries), "projection": f"EPSG:{PROJECTION}",
            "source": document["source"], "sections": sections, "samples": document["samples"],
            "changes": [{"id": row["id"], "before": row["binding"]["geometryRef"], "geometry": next_shapes[row["id"]]}
                        for row in entries if row["id"] in {"ROU", owner}]}


def load_route_sources(document, geopackage):
    forward = Transformer.from_crs(4326, PROJECTION, always_xy=True).transform
    coastline, shoreline_rows = load_coastline(geopackage)
    references = {"COAST": [IndexedBoundary(transform(forward, line)) for line in coastline]}
    ids = {"COAST": COAST_LAYER}
    for feature in document["borderLines"]:
        meta = feature["properties"]
        owner, = {meta[key].strip() for key in ("CC1_GENC3", "CC2_GENC3")} - {"ROU"}
        references[owner] = [IndexedBoundary(transform(forward, line)) for line in components(shape(feature["geometry"]))]
        ids[owner] = meta["ID"]
    with geopackage.open("rb") as stream:
        package_hash = file_digest(stream, "sha256").hexdigest()
    identity = {"boundarySha256": document["boundarySha256"], "shorelineLayer": COAST_LAYER,
                "shorelineRows": shoreline_rows, "worldPolygonsSha256": package_hash}
    return references, ids, identity


def inspect_edition_routes(document, references, ids, identity):
    forward = Transformer.from_crs(4326, PROJECTION, always_xy=True).transform
    records = []
    for owner, start, wgs in shared_sections(document["entries"]):
        projected = np.column_stack(forward(*zip(*wgs)))
        max_offset = {"BGR": 8500, "SRB": 8500, "COAST": 3400}.get(owner, 4200)
        for reach in review_routes(projected, references[owner], max_offset=max_offset):
            left, right = reach["indices"]
            row = {**reach, "owner": owner, "indices": [start + left, start + right],
                   "ends": [wgs[left], wgs[right]], "lengthMetres": LineString(projected[left:right + 1]).length}
            if "referenceComponent" in reach:
                line = references[owner][reach["referenceComponent"]].line
                row.update(sourceId=ids[owner], referenceComponentSha256=sha256(line.wkb).hexdigest())
            else:
                row["reason"] = "source-route-unconfirmed"
            records.append(row)
    return {"baseline": document["revision"], "projection": f"EPSG:{PROJECTION}",
            "source": identity, "sections": records}


def route_reference(row, references):
    ref = references[row["owner"]][row["referenceComponent"]]
    if sha256(ref.line.wkb).hexdigest() != row["referenceComponentSha256"]:
        raise ValueError("Reviewed route component changed")
    ends = sorted(row["sourceMeasureMetres"])
    if not 0 <= ends[0] < ends[1] <= ref.measures[-1] + .00001:
        raise ValueError("Reviewed route measures are out of range")
    return IndexedBoundary(substring(ref.line, *ends))


def metric_evidence(metrics):
    return {"distancesMetres": metrics[:, :2].tolist(), "aboveOneKmMetres": metrics[:, 2].tolist(),
            "longestAboveOneKmMetres": metrics[:, 3].tolist()}


def improvement(before, after):
    delta = before[:, :2] - after[:, :2]
    return np.all(delta >= -.05) and np.max(delta) >= 5




def carry_vertex_budget(coords, vertices):
    """Assign the verified bends to existing vertices, preserving their order."""
    count, required = len(coords), len(vertices)
    cost = np.sum((vertices[:, None, :] - coords[None, :, :])**2, axis=2)
    previous = np.full(count, np.inf)
    previous[0] = 0
    parents = np.full((required, count), -1)
    for bend in range(1, required):
        current = np.full(count, np.inf)
        best, best_index = np.inf, -1
        for i in range(bend, count - required + bend + 1):
            if previous[i-1] < best:
                best, best_index = previous[i-1], i-1
            current[i] = cost[bend, i] + best
            parents[bend, i] = best_index
        previous = current
    indices = [count-1]
    for bend in range(required-1, 0, -1):
        indices.append(parents[bend, indices[-1]])
    indices.reverse()
    adjusted = np.empty_like(coords, dtype=float)
    for k, (start, end) in enumerate(zip(indices, indices[1:])):
        a, b = vertices[k:k+2]
        delta = b-a
        span = coords[start:end+1]
        fraction = np.clip(((span-a) @ delta) / (delta @ delta), 0, 1)
        fraction = np.maximum.accumulate(fraction)
        fraction[[0,-1]] = [0,1]
        fraction = .94*fraction + .06*np.linspace(0, 1, len(span))
        adjusted[start:end+1] = a + fraction[:,None]*delta
    adjusted[indices] = vertices
    return adjusted


def fit_to_verified_path(coords, reference, endpoints):
    """Find a display path within 1 km in both directions and keep the vertex count."""
    before = boundary_metrics(coords, reference)
    original_turns = turns(coords)
    choices = []
    oriented = reference.line
    forward_cost = np.linalg.norm(reference.coords[[0,-1]]-endpoints, axis=1).sum()
    reverse_cost = np.linalg.norm(reference.coords[[-1,0]]-endpoints, axis=1).sum()
    if reverse_cost < forward_cost:
        oriented = LineString(reference.coords[::-1])
    for tolerance in (950, 825, 700, 575, 440, 330, 230):
        simple = np.array(oriented.simplify(tolerance, preserve_topology=True).coords)
        for preserve_source_ends in (False, True):
            path = simple.copy()
            if preserve_source_ends:
                path = np.vstack([endpoints[0], path, endpoints[1]])
                path = path[np.r_[True, np.linalg.norm(np.diff(path,axis=0),axis=1)>1]]
            path[[0,-1]] = endpoints
            if len(path) > len(coords) or np.any(np.linalg.norm(np.diff(path,axis=0),axis=1)<1):
                continue
            fitted = carry_vertex_budget(coords,path)
            for amount in (.5, .75, .9, .975, 1):
                candidate = coords+amount*(fitted-coords)
                candidate[[0,-1]] = endpoints
                trial = boundary_metrics(candidate, reference, sample_step=125)
                if np.max(trial[:,1]) > 1000.5:
                    continue
                metrics = boundary_metrics(candidate,reference)
                if np.max(metrics[:,1]) > 1000 or not improvement(before,metrics):
                    continue
                sharp = np.sum((np.abs(turns(candidate))>ACUTE_TURN)&(np.abs(original_turns)<=ACUTE_TURN))
                shift = np.linalg.norm(candidate-coords,axis=1)
                key=(sharp,np.quantile(shift,.95),np.max(shift))
                choices.append((key,candidate,metrics))
                break
    if not choices:
        return None
    _, candidate, metrics = min(choices,key=lambda r:r[0])
    return candidate,metrics


def project_outline(coords, proposed):
    """Constrain relative motion while letting neighbouring vertices translate together."""
    moved = proposed.copy()
    lengths = np.linalg.norm(np.diff(coords, axis=0), axis=1)
    lower, upper = (lengths * factor for factor in EDGE_SCALE)
    base_turns = turns(coords)
    movable = np.ones(len(coords), dtype=bool)
    movable[[0, -1]] = False
    for _ in range(9):
        edges, corners = outline_violations(coords, moved)
        if not (edges.any() or corners.any()):
            return moved
        for i in np.flatnonzero(edges):
            delta = moved[i+1] - moved[i]
            length = np.linalg.norm(delta)
            if length <= 0:
                return None
            target = np.clip(length, lower[i]*1.00005, upper[i]*.99995)
            correction = delta * ((length - target) / length)
            edit = movable[i:i+2]
            moved[i:i+2] += np.array([correction, -correction]) * (edit / edit.sum())[:, None]
        for i in np.flatnonzero(corners):
            first, second = np.diff(moved[i:i+3], axis=0)
            norms = np.array([first @ first, second @ second])
            if (norms == 0).any():
                return None
            angle = np.arctan2(first[0]*second[1]-first[1]*second[0], first @ second)
            offset = np.angle(np.exp(1j * (angle - base_turns[i])))
            correction = np.clip(offset, -TURN_DELTA + .0001, TURN_DELTA - .0001) - offset
            if abs(base_turns[i]) <= ACUTE_TURN:
                correction = np.clip(angle + correction, -ACUTE_TURN + .0001, ACUTE_TURN - .0001) - angle
            perp_first = np.array([-first[1], first[0]]) / norms[0]
            perp_second = np.array([-second[1], second[0]]) / norms[1]
            gradient = np.array([perp_first, -perp_first-perp_second, perp_second])
            gradient *= movable[i:i+3, None]
            norm = np.sum(gradient**2)
            if norm > 0:
                moved[i:i+3] += gradient * (correction / norm)
    return moved if keeps_outline(coords, moved) else None


def peak_fit_proposals(coords, reference, *, starting=None):
    """Reduce local excess measured in both directions without moving the two junctions."""
    def samples(path):
        measures = np.linspace(0, path.measures[-1], max(5, int(np.ceil(path.measures[-1] / 200)) + 1))
        return measures, path.interpolate(measures)

    def excess_delta(path, goal):
        stations_at, projected = samples(path)
        onto_reference, gaps = reference.project(projected)
        onto_display, reverse_gaps = path.project(raw)
        vectors = np.vstack([reference.interpolate(onto_reference) - projected, raw - path.interpolate(onto_display)])
        positions = np.r_[stations_at, onto_display]
        distances = np.r_[gaps, reverse_gaps]
        keep = distances > goal
        positions, vectors, distances = positions[keep], vectors[keep], distances[keep]
        index = np.clip(np.searchsorted(path.measures, positions, side="right") - 1, 0, len(coords) - 2)
        segment_lengths = np.diff(path.measures)[index]
        weights = (positions - path.measures[index]) / segment_lengths
        wanted = vectors * ((distances - goal) / distances)[:, None]
        delta, mass = np.zeros_like(coords), np.full(len(coords), .25)
        for node, coefficient in ((index, 1 - weights), (index + 1, weights)):
            np.add.at(delta, node, wanted * coefficient[:, None])
            np.add.at(mass, node, coefficient)
        delta /= mass[:, None]
        # Spread the push to the adjacent vertices to avoid sharp local offsets.
        delta[1:-1] = .72 * delta[1:-1] + .14 * (delta[:-2] + delta[2:])
        delta[[0, -1]] = 0
        return delta

    def safe_step(current, delta):
        for _ in range(13):
            moved = current + delta
            edges, turns = outline_violations(coords, moved)
            if not edges.any() and not turns.any():
                return moved
            restricted = (np.r_[edges, False] | np.r_[False, edges]
                          | np.r_[turns, False, False] | np.r_[False, turns, False] | np.r_[False, False, turns])
            delta[restricted] *= .5
        return current

    _, raw = samples(reference)
    baseline = boundary_metrics(coords, reference, sample_step=100)
    proposals = []
    if starting is not None:
        if not np.array_equal(starting[[0, -1]], coords[[0, -1]]) or not keeps_outline(coords, starting):
            raise ValueError("The starting fit changed the protected junctions or outline")
        metrics = boundary_metrics(starting, reference, sample_step=100)
        if improvement(baseline, metrics):
            proposals.append(((np.sum(metrics[:, 2]), np.max(metrics[:, 1])), starting,
                              {"iterations": 0, "startingFit": True}))
    for goal, require_projection in ((825, False), (950, False), (825, True), (950, True)):
        current = (coords if starting is None else starting).copy()
        best_tail = (np.sum(baseline[:, 2]), np.max(baseline[:, 1]))
        best = None
        for iteration in range(32):
            delta = excess_delta(IndexedBoundary(LineString(current)), goal)
            fresh = project_outline(coords, current + delta) if require_projection else None
            if fresh is None:
                fresh = safe_step(current, delta.copy())
            if np.max(np.linalg.norm(fresh - current, axis=1)) < 1:
                break
            current = fresh
            metrics = boundary_metrics(current, reference, sample_step=100)
            tail = (np.sum(metrics[:, 2]), np.max(metrics[:, 1]))
            if tail < best_tail and improvement(baseline, metrics):
                best_tail, best = tail, (current, {"targetMetres": goal, "iterations": iteration + 1,
                                                "projectOutline": require_projection})
            if tail[1] < 990 and best is not None:
                break
        if best is None:
            continue
        for scale in (1, .8, .6, .4):
            moved = coords + scale * (best[0] - coords)
            metrics = boundary_metrics(moved, reference, sample_step=100)
            if improvement(baseline, metrics):
                score = (np.sum(metrics[:, 2]), np.max(metrics[:, 1]))
                proposals.append((score, moved, {**best[1], "moveFraction": scale}))
    return [(moved, proof) for _, moved, proof in sorted(proposals, key=lambda entry: entry[0])]


def fit_proposals(coords, reference):
    length = stations(coords)[-1]
    quick_before = boundary_metrics(coords, reference, sample_step=125)
    proposals = []
    smoothings = sorted({min(smoothing, length / 4) for smoothing in (3500, 6500, 14000, 26000)})
    tapers = sorted({min(taper, length / 2) for taper in (6000, 12000, 24000, 48000)})
    for smoothing in smoothings:
        for taper in tapers:
            full = fit_continuous_arc(coords, reference, smoothing_metres=smoothing, taper_metres=taper)
            for fraction in (1, .8, .6, .4, .25, .125):
                moved = coords + fraction * (full - coords)
                if not keeps_outline(coords, moved):
                    continue
                after = boundary_metrics(moved, reference, sample_step=125)
                if improvement(quick_before, after):
                    score = (np.max(after[:, 0]), np.sum(after[:, 2]))
                    proposals.append((score, moved, {"smoothingMetres": smoothing, "taperMetres": taper,
                                                    "moveFraction": fraction}))
    return [(moved, proof) for _, moved, proof in sorted(proposals, key=lambda entry: entry[0])]


def align_edition(document, references, identity, reviewed):
    entries = document["entries"]
    geometries = {entry["id"]: entry["geometry"] for entry in entries}
    samples = document["samples"]
    forward = Transformer.from_crs(4326, PROJECTION, always_xy=True).transform
    reverse = Transformer.from_crs(PROJECTION, 4326, always_xy=True).transform
    ring, = rings(geometries["ROU"])
    projected = np.column_stack(forward(*zip(*ring)))
    original_outline = np.vstack([projected[-2], projected, projected[1]])
    if not topology(geometries, samples):
        raise ValueError("Baseline coverage or water samples changed")
    if (reviewed["baseline"], reviewed["source"], reviewed["projection"]) != (
            document["revision"], identity, f"EPSG:{PROJECTION}"):
        raise ValueError("Route review belongs to a different baseline or reference")

    protected = []
    for row in document.get("last", []):
        if row["status"] == "corrected":
            left, right = row["indices"]
            source, = references[row["owner"]]
            boundary = IndexedBoundary(substring(source.line, *sorted(row["sourceMeasureMetres"])))
            protected.append((left, right, boundary, boundary_metrics(projected[left:right+1], boundary)))

    owners = [owner for owner, _, chain in shared_sections(entries) for _ in chain[1:]]
    edits, records = {}, []
    cursor = 0
    for section in reviewed["sections"]:
        left, right = section["indices"]
        if (left != cursor or not left < right < len(ring) or
                any(owner != section["owner"] for owner in owners[left:right]) or
                section["ends"] != [ring[left], ring[right]]):
            raise ValueError("Route review differs from the pinned shared boundary")
        cursor = right
        record = {**section, "status": "held"}
        if "referenceComponent" not in section or section.get("reason"):
            records.append(record)
            continue

        arc = projected[left:right+1]
        reference = route_reference(section, references)
        before = boundary_metrics(arc, reference)
        record.update(beforeMetres=before[:, :2].tolist(), afterMetres=before[:, :2].tolist(),
                      beforeMetrics=metric_evidence(before), afterMetrics=metric_evidence(before))
        if np.max(before[:, 1]) <= 1000:
            record["reason"] = "within-tolerance"
        elif right - left < 3:
            record["reason"] = "too-few-interior-vertices"
        else:
            record["reason"] = "no-safe-improvement"
            current, metrics, passes = arc, before, []
            peak_fit = section.get("fitMode") == "excess-only"
            for _ in range(1 if peak_fit else 2):
                if np.max(metrics[:, 1]) <= 1000:
                    break
                fit = select_safe_fit(current, reference, metrics, geometries, edits, ring, left, right,
                                      forward, reverse, original_outline, samples, protected,
                                      propose=peak_fit_proposals if peak_fit else fit_proposals)
                if fit is None:
                    break
                current, metrics, edits, proof = fit
                passes.append(proof)
            if passes:
                record.update(status="corrected", method="peak-displacement" if peak_fit else "continuous-displacement", fitPasses=passes,
                              afterMetres=metrics[:, :2].tolist(), afterMetrics=metric_evidence(metrics))
                del record["reason"]
        records.append(record)
    if cursor != len(ring) - 1:
        raise ValueError("Route review does not cover the complete Romanian outline")

    next_shapes = rewrite(geometries, edits)
    assert topology(next_shapes, samples)
    return {
        "schemaVersion": 1, "method": "ne-connected-arc-displacement", "baseline": document["revision"],
        "target": "ROU", "scope": sorted(geometries), "projection": f"EPSG:{PROJECTION}", "source": identity,
        "changes": [{"id": entry["id"], "before": entry["binding"]["geometryRef"], "geometry": next_shapes[entry["id"]]}
                    for entry in entries if next_shapes[entry["id"]] != geometries[entry["id"]]],
        "sections": records, "samples": samples,
    }


def select_safe_fit(coords, reference, before, geometries, edits, ring, left, right, forward, reverse,
                    original_outline, samples, protected, *, propose):
    submitted = set()
    for moved, proof in propose(coords, reference):
        key = moved.tobytes()
        if key in submitted:
            continue
        submitted.add(key)
        lon, lat = reverse(moved[1:-1, 0], moved[1:-1, 1])
        move = {**edits, **{tuple(ring[i]): list(point) for i, point in enumerate(zip(lon, lat), left + 1)}}
        attempt = rewrite(geometries, move)
        new_ring, = rings(attempt["ROU"])
        fitted = np.column_stack(forward(*zip(*new_ring)))
        if not keeps_outline(original_outline, np.vstack([fitted[-2], fitted, fitted[1]])):
            continue
        actual = fitted[left:right+1]
        after = boundary_metrics(actual, reference)
        if not improvement(before, after) or not topology(attempt, samples):
            continue
        if any(np.any(boundary_metrics(fitted[a:b+1], ref)[:, :2] > old[:, :2] + .05)
               for a, b, ref, old in protected if a < right and b > left):
            continue
        return actual, after, move, proof
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--geopackage", type=Path)
    mode.add_argument("--reviewed-reach", type=int, nargs=2, metavar=("START", "END"))
    review = parser.add_mutually_exclusive_group()
    review.add_argument("--review-only", action="store_true")
    review.add_argument("--route-review", type=Path)
    parser.add_argument("--smoothing-metres", type=float)
    parser.add_argument("--taper-metres", type=float)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    document = json.loads(args.baseline.read_bytes())
    if args.reviewed_reach:
        if args.review_only or args.route_review:
            parser.error("--review-only and --route-review require --geopackage")
        if not all(value is not None and value > 0 for value in (args.smoothing_metres, args.taper_metres)):
            parser.error("--reviewed-reach requires positive --smoothing-metres and --taper-metres")
        result = refine_reviewed_reach(document, args.reviewed_reach, smoothing_metres=args.smoothing_metres,
                                       taper_metres=args.taper_metres)
    else:
        if not args.review_only and not args.route_review:
            parser.error("--geopackage requires --review-only or --route-review")
        references, ids, identity = load_route_sources(document, args.geopackage)
        if args.review_only:
            result = inspect_edition_routes(document, references, ids, identity)
        else:
            reviewed = json.loads(args.route_review.read_bytes())
            result = align_edition(document, references, identity, reviewed)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, separators=(",", ":"), allow_nan=False)
    summary = Counter(row.get("status", "matched" if "referenceComponent" in row else "unconfirmed")
                      for row in result["sections"])
    print(json.dumps({"changes": [row["id"] for row in result.get("changes", [])], "sections": dict(summary)}))


if __name__ == "__main__":
    main()
