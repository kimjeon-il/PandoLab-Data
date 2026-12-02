"""Rescreen reviewed NE arcs against reusable regional reference lines."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import importlib.util
from itertools import groupby
import json
from pathlib import Path
import re
import sqlite3
from struct import pack
from time import perf_counter

import numpy as np
from pyproj import Transformer
import shapely as sh
from shapely.geometry import LineString, Polygon, shape

GRID_METRES = 360_000
TARGET_P95 = 1000
MAXIMUM_REVIEW = 2000
CONTINUOUS_REVIEW = 850


def sibling(name):
    path = Path(__file__).with_name(name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


alignment = sibling("lsib-ne-alignment")
regional = sibling("ne-regional-reference")
scope_reader = sibling("ne-alignment-scope")


def coordinates(line):
    return np.asarray(line.coords)


def two_way(points, reference):
    return alignment.boundary_metrics(points, reference, sample_step=30)


def improves(before, after):
    return np.all(after[:, :2] <= before[:, :2] + .05) and np.max(before[:, :2] - after[:, :2]) >= 5


def reviewed_at_scale(stats):
    return (max(stats[:, 0]) <= TARGET_P95 and max(stats[:, 1]) <= MAXIMUM_REVIEW
            and max(stats[:, 3]) < CONTINUOUS_REVIEW)


def line_reference(raw, display):
    ratio = (len(display.coords) - 1) / display.length
    candidates = []
    for tolerance in regional.TOLERANCES:
        ref = raw.simplify(tolerance, preserve_topology=True)
        if not ref.is_simple or ref.length == 0:
            continue
        density = (len(ref.coords) - 1) / ref.length
        candidates.append((abs(np.log(density / ratio)), tolerance, ref))
    # Compare the candidates closest to the displayed density before the raw distance check.
    for _, tolerance, simplified in sorted(candidates, key=lambda row: row[:2]):
        if sh.hausdorff_distance(raw, simplified, densify=.25) <= 2200:
            return tolerance, simplified
    return None


def shape_score(points):
    angle = np.abs(alignment.turns(points))
    if not len(angle):
        return (0, 0, 0.)
    return (int(np.count_nonzero(angle > np.deg2rad(135))),
            int(np.count_nonzero(angle > np.deg2rad(75))), float(np.mean(angle ** 1.45)))


def candidate_fit(current, reference, raw_source, before, before_raw):
    display = LineString(current)
    ranked = []
    if len(current) < 3 or display.length < 850:
        return None
    index = alignment.IndexedBoundary(reference)
    raw_index = alignment.IndexedBoundary(raw_source)
    shape_before = shape_score(current)
    taper = min(1800, display.length * .20)
    for sigma in (1450, 2400, 3500, 4700):
        fitted = alignment.fit_continuous_arc(current, index, smoothing_metres=sigma, taper_metres=taper)
        for amount in (.75, 1.):
            sample = current + (fitted - current) * amount
            score = shape_score(sample)
            if score[:2] > shape_before[:2] or not LineString(sample).is_simple:
                continue
            if np.min(np.linalg.norm(np.diff(sample, axis=0), axis=1)) < 1:
                continue
            ranked.append((score, sample))
    # The score orders candidates before querying either detailed source index.
    for _, group in groupby(sorted(ranked, key=lambda row: row[0]), key=lambda row: row[0]):
        accepted = []
        for score, sample in group:
            metrics = two_way(sample, index)
            if not improves(before, metrics) or not reviewed_at_scale(metrics):
                continue
            raw_metrics = two_way(sample, raw_index)
            if max(raw_metrics[:, 0]) > max(max(before_raw[:, 0]) + 150, 1300):
                continue
            if max(raw_metrics[:, 1]) > max(max(before_raw[:, 1]) + 150, 2800):
                continue
            accepted.append((score, float(max(metrics[:, 0])), sample, metrics, raw_metrics))
        if accepted:
            return min(accepted, key=lambda row: row[:2])
    return None


def group_region(line):
    middle = line.interpolate(.5, normalized=True)
    return f"{int(middle.x // GRID_METRES)}-{int(middle.y // GRID_METRES)}"


def region_origin(key):
    match = re.fullmatch(r"(-?\d+)-(-?\d+)", key)
    if match is None:
        raise ValueError(f"Invalid reference region {key!r}")
    return tuple(int(part) * GRID_METRES for part in match.groups())


def reference_identity(raw, display):
    # Include the display vertex density used to select the tolerance.
    return sha256(sh.to_wkb(raw, byte_order=1) + pack("<d", (len(display.coords)-1)/display.length)).hexdigest()


def saved_reference(root, region, identity, owner, raw):
    if root is None:
        return None
    path = root / f"reviewed-source-{region}.gpkg"
    if not path.is_file():
        return None
    with regional.open_reference(path) as db:
        metadata = {key: json.loads(value) for key, value in db.execute("SELECT key,value FROM reference_metadata")}
        if metadata.get("region") != region or metadata.get("projection") != "EPSG:3035" or metadata.get("scale") != 10_000_000:
            return None
        for source, tolerance, geometry in regional.features(db, raw.bounds, "reference-arc", owner):
            if (source == identity and tolerance in regional.TOLERANCES
                    and geometry.equals_exact(raw.simplify(tolerance, preserve_topology=True), 0)
                    and sh.hausdorff_distance(raw, geometry, densify=.25) <= 2200):
                return tolerance, geometry
    return None


def put_regions(root, reference_rows, image_regions):
    result = {}
    for key, rows in sorted(reference_rows.items()):
        path = root / f"reviewed-source-{key}.gpkg"
        x, y = region_origin(key)
        bounds = (x, y, x + GRID_METRES, y + GRID_METRES)
        meta = {"scale": 10_000_000, "projection": "EPSG:3035", "region": key,
                "imagery": image_regions.get(key), "basis": "reviewed independent source routes"}
        t0 = perf_counter()
        with closing(sqlite3.connect(path)) as db, db:
            regional.init_package(db, bounds, meta)
            for row in rows.values():
                regional.insert(db, row)
            if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError(f"Invalid reference package {key}")
        result[key] = {"seconds": perf_counter()-t0, "bytes": path.stat().st_size,
                       "features": len(rows), "sha256": sha256(path.read_bytes()).hexdigest()}
    return result


def route_is_uncertain(route):
    if not route.get("sourceId"):
        return True
    reason = (route.get("reason") or "").lower()
    return any(marker in reason for marker in (
        "disput", "unconfirm", "different-route", "distinct-route",
        "not-equivalent", "source-excursion", "topology-at-inlet",
    ))


def analyze(scope, imagery, output, references=None):
    forward = Transformer.from_crs(4326, 3035, always_xy=True).transform
    backward = Transformer.from_crs(3035, 4326, always_xy=True).transform
    targets = scope["current"]
    reference_rows = defaultdict(dict)
    outcome_counts = Counter()
    regions = imagery["regions"]

    def project(points):
        return np.column_stack(forward(*np.asarray(points).T))

    def record(result, status, **values):
        outcome_counts[status] += 1
        result.update(status=status, **values)
        return result

    entire = {}
    for owner, routes in scope["sourceRoutes"].items():
        clock = perf_counter()
        base = targets[owner]["geometry"]
        draft = deepcopy(base)
        before_parts = scope_reader.rings(base)
        parts = scope_reader.rings(draft)
        locks = {(p, index) for p, index, _, _, lock in scope["targets"][owner] if lock}
        coast = {(p, index) for p, index, kind, _, lock in scope["targets"][owner] if kind == "COAST" and not lock}
        occupied = set()
        decisions = []
        approved = []
        neighbours = [
            shape(targets[other]["geometry"]) for other in scope["scopes"][owner]
            if other != owner and other in targets
        ]
        foreign = sh.STRtree(neighbours)
        component_shapes = [Polygon(poly[0], poly[1:]) for poly in parts]
        for route in sorted(routes, key=lambda r: (r["prior"] != "corrected", r["part"], r["edges"])):
            part = route["part"]
            start, end = route["edges"]
            ring = before_parts[part][0]
            points = project(ring[start:end + 1])
            result = {key: route[key] for key in ("part", "edges", "owner", "sourceId", "record")}
            decisions.append(result)
            line = LineString(points)
            raw = LineString(project(route["raw"]))
            if raw.is_empty or raw.length <= 1 or line.length <= 1 or route_is_uncertain(route):
                record(result, "source-review")
                continue
            if line.hausdorff_distance(raw) > 15_000 or not .25 <= raw.length / line.length <= 4.5:
                record(result, "route-mismatch")
                continue
            if np.linalg.norm(coordinates(raw)[0] - points[0]) > np.linalg.norm(coordinates(raw)[-1] - points[0]):
                raw = raw.reverse()
            region = group_region(line)
            result["region"] = region
            identity = reference_identity(raw, line)
            choice = saved_reference(references, region, identity, route["owner"], raw)
            if choice is None:
                choice = line_reference(raw, line)
            if choice is None:
                record(result, "generalization-review")
                continue
            tolerance, reference = choice
            features = reference_rows[region]
            features.setdefault((identity, None, route["owner"]),
                                ("source-arc", route["owner"], identity, None, raw))
            features.setdefault((identity, tolerance, route["owner"]),
                                ("reference-arc", route["owner"], identity, tolerance, reference))
            bd = two_way(points, alignment.IndexedBoundary(reference))
            if route["owner"] != "COAST":
                status = "shared-locked" if all((part, j) in locks for j in range(start, end)) else "land-source-review"
                record(result, status, before=bd.tolist())
                continue
            if not all((part, j) in coast for j in range(start, end)):
                record(result, "ownership-review", before=bd.tolist())
                continue
            if reviewed_at_scale(bd) and shape_score(points)[1] == 0:
                record(result, "maintained", before=bd.tolist())
                continue
            if any((part, j) in occupied for j in range(start, end)):
                record(result, "overlapping-review", before=bd.tolist())
                continue
            if not regions.get(region, {}).get("coverage", 0.) >= .98:
                record(result, "imagery-review", before=bd.tolist())
                continue
            br = two_way(points, alignment.IndexedBoundary(raw))
            fitted = candidate_fit(points, reference, raw, bd, br)
            if not fitted:
                record(result, "maintained" if reviewed_at_scale(bd) else "fit-review",
                       before=bd.tolist(), rawBefore=br.tolist())
                continue
            _, _, projected, after, raw_after = fitted
            new = [list(point) for point in zip(*backward(*projected.T))]
            new[0], new[-1] = ring[start], ring[end]
            # Source metrics exclude floating reprojection error by measuring the live coordinates.
            check = two_way(project(new), alignment.IndexedBoundary(reference))
            if not improves(bd, check):
                record(result, "fit-review")
                continue
            candidate = parts[part][0][:start] + new + parts[part][0][end + 1:]
            polygon = Polygon(candidate, parts[part][1:])
            if not polygon.is_valid:
                record(result, "topology-review")
                continue
            before_polygon = component_shapes[part]
            delta = before_polygon.symmetric_difference(polygon)
            if any(delta.intersection(neighbours[i]).area > 1e-12 for i in foreign.query(delta)):
                record(result, "topology-review")
                continue
            if any(
                i != part and polygon.intersects(other)
                and polygon.intersection(other).area > before_polygon.intersection(other).area + 1e-12
                for i, other in enumerate(component_shapes)
            ):
                record(result, "topology-review")
                continue
            parts[part][0] = candidate
            component_shapes[part] = polygon
            occupied.update((part, j) for j in range(start, end))
            approved.append(result)
            record(result, "candidate", before=bd.tolist(), after=check.tolist(), rawBefore=br.tolist(),
                   rawAfter=raw_after.tolist(), tolerance=tolerance, reference=identity)
        if approved:
            before_geo, after_geo = shape(base), shape(draft)
            overlap = not after_geo.is_valid
            if not overlap:
                delta = before_geo.symmetric_difference(after_geo)
                for neighbour in scope["scopes"][owner]:
                    if neighbour == owner or neighbour not in targets:
                        continue
                    other = shape(targets[neighbour]["geometry"])
                    if delta.intersects(other) and delta.intersection(other).area > 1e-12:
                        overlap = True
                        break
            if overlap:
                for outcome in approved:
                    outcome_counts["candidate"] -= 1
                    record(outcome, "topology-review")
                draft = base
        entire[owner] = {"decisions": decisions, "geometry": draft if draft != base else None,
                         "seconds": perf_counter() - clock}
        with (output / "regional-review-in-progress.jsonl").open("a", encoding="utf8") as checkpoint:
            checkpoint.write(json.dumps({"country": owner, **entire[owner]}, separators=(",", ":")) + "\n")
        print(owner,len(decisions),dict(Counter(r["status"] for r in decisions)),flush=True)
    work = put_regions(output, reference_rows, regions)
    return {"baseline": scope["baseline"], "countries": entire, "regions": work, "counts": dict(outcome_counts)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", type=Path, required=True)
    parser.add_argument("--imagery", type=Path, required=True)
    parser.add_argument("--references", type=Path, help="Previously generated regional package directory")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if (args.output / "regional-review.json").exists():
        parser.error("Regional review results already exist")
    result = analyze(json.loads(args.scope.read_bytes()), json.loads(args.imagery.read_bytes()), args.output, args.references)
    with (args.output / "regional-review.json").open("x", encoding="utf8") as stream:
        json.dump(result, stream, separators=(",", ":"))
    (args.output / "regional-review-in-progress.jsonl").unlink(missing_ok=True)
    print(json.dumps(result["counts"]))


if __name__ == "__main__":
    main()
