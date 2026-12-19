"""Prepare topology-checked country faces from the State Department's LSIB release."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import date, timedelta
import gzip
from hashlib import file_digest
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

import numpy as np
from shapely import area, bounds, clip_by_rect
from shapely import coverage_invalid_edges, coverage_is_valid, coverage_simplify, coverage_union_all
from shapely import from_wkb, get_num_coordinates, get_parts, is_valid_reason, line_merge, polygonize, transform, union_all
from shapely.errors import GEOSException
from shapely.geometry import GeometryCollection, MultiPolygon, Point, Polygon, box, mapping, shape
from shapely.strtree import STRtree


ROMANIA_CHANNELS = (
    ("Borcea", (27.87393642559, 44.4), (27.52, 44.10, 28.06, 44.62)),
    ("Old Danube", (28.06576420642, 44.4), (27.76, 44.18, 28.37, 44.65)),
    ("Macin", (28.09989654696, 45.2), (27.94, 44.93, 28.31, 45.36)),
)

# The base and Cuba share an edge in both polygon layers. The LSIB
# cross-reference identifies the United States and omits the base's WP_ID.
GUANTANAMO_SHARED_EDGE = (
    "e1081793-4fc5-44ac-8ff8-3f9cf10c87f2",
    "110ae8ac-bd0f-40e3-a7a5-0586f7e6d939",
)


def gpkg_geometry(blob):
    if blob[:2] != b"GP" or ((blob[3] >> 1) & 7) not in range(5):
        raise ValueError("Unexpected GeoPackage geometry header")
    envelope_bytes = (0, 32, 48, 48, 64)[(blob[3] >> 1) & 7]
    return from_wkb(blob[8 + envelope_bytes:])


def source_ids(row):
    return row["properties"]["approvedWpIds"]


def trim_coordinate_spill(face):
    limits = np.array([180.0, 90.0])
    west, south, east, north = face.bounds
    spill = max(0.0, -180.0 - west, -90.0 - south, east - 180.0, north - 90.0)
    if spill > 1e-12:
        raise ValueError("Geographic face exceeds longitude or latitude limits")
    return transform(face, lambda xy: np.clip(xy, -limits, limits)) if spill else face


def index_source_faces(db, layer):
    result = defaultdict(list)
    for identifier, rowid in db.execute(f"SELECT WP_ID, rowid FROM {layer}"):
        result[identifier].append(rowid)
    return result


def source_face(db, identifiers, layer="DoS_WP_11_4", rowids=None):
    if rowids is None:
        rowids = index_source_faces(db, layer)
    faces = []
    for identifier in identifiers:
        matches = rowids.get(identifier, ())
        if len(matches) != 1:
            raise ValueError(f"No unique high-resolution face for WP_ID {identifier}")
        blob, = db.execute(f"SELECT geom FROM {layer} WHERE rowid = ?", (matches[0],)).fetchone()
        faces.append(gpkg_geometry(blob))
    return trim_coordinate_spill(faces[0] if len(faces) == 1 else union_all(faces))


def load_reference_features(path):
    with gzip.open(path, "rt", encoding="utf-8") as source:
        return [(row["properties"], shape(row["geometry"])) for row in json.load(source)["features"]]


def reference_boundaries(rows):
    boundaries = defaultdict(list)
    for props, geometry in rows:
        left, right = props["CC1_WPID"].strip(), props["CC2_WPID"].strip()
        if left and right and left != right:
            boundaries[tuple(sorted((left, right)))].append(geometry)
    return boundaries


def controlled_faces(db, rows, reference, layer):
    owners = {wp: country for country, row in rows.items() for wp in source_ids(row)}
    raw_rowids = index_source_faces(db, "DoS_WP_11_4")
    selected_rowids = raw_rowids if layer == "DoS_WP_11_4" else index_source_faces(db, layer)
    disputed = defaultdict(list)
    for props, line in reference:
        left, right = props["CC1_WPID"].strip(), props["CC2_WPID"].strip()
        first, second = owners.get(left), owners.get(right)
        if (bool(first) == bool(second)) or props["LABEL"] not in (
            "Line of Actual Control", "Line of Control", "India Claim", "China Claim", "Nepal Claim"
        ):
            continue
        disputed[right if first else left].append((first or second, props, line))
    additions, decisions = defaultdict(list), []
    for wp, edges in disputed.items():
        peers = {country for country, _, _ in edges}
        if len(peers) != 2 or wp not in raw_rowids:
            continue
        raw_parts = get_parts(source_face(db, [wp], rowids=raw_rowids))
        prepared_parts = get_parts(source_face(db, [wp], layer, selected_rowids))
        for part in prepared_parts:
            raw = max(raw_parts, key=lambda component: component.intersection(part).area)
            control = {
                country for country, props, edge in edges
                if props["LABEL"] in ("Line of Actual Control", "Line of Control")
                and raw.boundary.intersection(edge).length > 1e-6
            }
            if len(control) == 1:
                owner = next(iter(peers - control))
                additions[owner].append(part)
                decisions.append({"owner": owner, "wpId": wp, "components": 1})
    ilemi = "4c2d2828-ed36-448d-8391-bb67f381593a"
    if "KEN" in rows:
        additions["KEN"].append(source_face(db, [ilemi], layer, selected_rowids))
        decisions.append({
            "owner": "KEN", "wpId": ilemi,
            "evidence": [
                "https://assets.publishing.service.gov.uk/media/6981e0e9015e2ba11991bb6a/Kenya_Toponymic_Factfile.pdf",
                "https://www.un.org/climatesecuritymechanism/sites/default/files/2025-06/cc7672en.pdf",
            ],
        })
    return additions, decisions


def korean_demarcation_faces(db, reference, generalized=False):
    line_ids = {
        "MDL": "121eb8f6-5a86-46be-beb2-451c9a558382",
        "PRK": "125fb97c-727f-45d5-8344-2a9a4d8aad08",
        "KOR": "70a7884c-954b-41fa-9133-9883f490ecdb",
    }
    if generalized:
        lines = {
            identifier: line_merge(gpkg_geometry(blob)) for identifier, blob in db.execute(
                "SELECT ID,geom FROM DoS_LSIB_11_4_G65 WHERE ID IN (?,?,?)", tuple(line_ids.values())
            )
        }
    else:
        lines = {props["ID"]: geometry for props, geometry in reference if props["ID"] in line_ids.values()}
    if len(lines) != len(line_ids):
        raise ValueError("Incomplete LSIB military demarcation and DMZ limits")
    centerline = lines[line_ids["MDL"]]
    shoreline = "DoS_WP_Shoreline_G65" if generalized else "DoS_WP_Shoreline"
    shore = []
    for point in (centerline.coords[0], centerline.coords[-1]):
        west, south, east, north = Point(*point).buffer(.08).bounds
        extent = box(west, south, east, north)
        entries = db.execute(
            f"SELECT w.geom FROM {shoreline} w JOIN rtree_{shoreline}_geom r ON w.fid=r.id "
            "WHERE r.minx<? AND r.maxx>? AND r.miny<? AND r.maxy>?",
            (east, west, north, south),
        )
        shore.extend(gpkg_geometry(blob).intersection(extent) for (blob,) in entries)
    rings = get_parts(polygonize(get_parts(union_all([*lines.values(), *shore]))))
    halves = {}
    for country in ("PRK", "KOR"):
        limit = lines[line_ids[country]]
        matches = [part for part in rings if part.boundary.intersection(centerline).length > centerline.length * .9
                   and part.boundary.intersection(limit).length > limit.length * .9]
        if len(matches) != 1:
            raise ValueError(f"LSIB and shoreline do not close one DMZ half for {country}")
        halves[country] = matches[0]
    if halves["PRK"].intersection(halves["KOR"]).area > 1e-12:
        raise ValueError("The military demarcation line produced overlapping DMZ display halves")
    return halves


def simplify_display_faces(faces, tolerance):
    """Generalize each shared edge once, using QGIS's GEOS coverage operation."""
    for index, face in enumerate(faces):
        if face.is_empty or not face.is_valid or face.geom_type not in ("Polygon", "MultiPolygon"):
            raise ValueError(f"Invalid country face {index}: {is_valid_reason(face)}")
    if not coverage_is_valid(faces):
        invalid = [
            index for index, edge in enumerate(coverage_invalid_edges(faces)) if not edge.is_empty
        ]
        raise ValueError(f"Input faces do not share matching edges: {invalid}")
    result = coverage_simplify(faces, tolerance)
    for index, (source, derived) in enumerate(zip(faces, result, strict=True)):
        source_parts = sorted(len(part.interiors) for part in get_parts(source))
        derived_parts = sorted(len(part.interiors) for part in get_parts(derived))
        if not derived.is_valid or derived_parts != source_parts:
            raise ValueError(f"Generalization changed polygon topology for face {index}")
    if not coverage_is_valid(result):
        raise ValueError("Generalized country faces do not form a valid coverage")
    return result


def inland_channel_fill(land, reviewed_extent, seed, width, borders=(), neighbors=()):
    """Find the channel containing an approved inland sample, within its review extent."""
    if width <= 0 or not reviewed_extent.contains(seed) or land.covers(seed):
        raise ValueError("Expected a reviewed water point between the banks")

    # Extend the working extent before closing the channel so its edge cannot
    # be mistaken for a river bank. Only the reviewed section may be added.
    local_land = land.intersection(reviewed_extent.buffer(width * 2))
    closed = local_land.buffer(width, quad_segs=2).buffer(-width, quad_segs=2)
    water = closed.difference(local_land).intersection(reviewed_extent)
    matches = [face for face in get_parts(water) if face.area > 0 and face.covers(seed)]
    if len(matches) != 1:
        raise ValueError("No unique inland channel at the reviewed point")
    fill = matches[0]
    if any(fill.intersects(border) for border in borders):
        raise ValueError("Inland channel intersects an international boundary")
    if any(fill.intersection(neighbor).area > 0 for neighbor in neighbors):
        raise ValueError("Inland channel intersects a neighboring country's face")

    result = union_all([local_land, fill])
    if not result.is_valid or not result.covers(seed):
        raise ValueError("Inland channel would produce an invalid country face")
    return fill


def romania_water(land, borders, neighbors):
    return union_all([
        inland_channel_fill(land, box(*extent), Point(*seed), .005, borders, neighbors)
        for _, seed, extent in ROMANIA_CHANNELS
    ])


def use_locked_boundary(source, proposal, lock):
    if lock.is_empty:
        return proposal
    return polygonal_face(proposal.difference(lock).union(source.intersection(lock)))


def polygonal_face(geometry):
    if geometry.geom_type in ("Polygon", "MultiPolygon"):
        return geometry
    if geometry.geom_type != "GeometryCollection":
        return MultiPolygon()
    return union_all([polygonal_face(part) for part in get_parts(geometry)])


def coverage_conflicts(original, generated, details=None):
    """Check changed faces against other generated groups and retained neighbors."""
    current = {**original, **generated}
    identifiers = list(current)
    tree = STRtree([surrounding_extent(original[country], current[country]) for country in identifiers])
    failures = set()
    for country, proposal in generated.items():
        previous = original[country]
        extent = surrounding_extent(previous, proposal)
        for index in tree.query(extent):
            peer = identifiers[index]
            if country == peer or (peer in generated and peer < country):
                continue
            reason = None
            try:
                old_contact = previous.intersection(original[peer])
                new_contact = proposal.intersection(current[peer])
                overlap = new_contact.difference(old_contact)
                lost_border = False
                gap = old_contact
                if old_contact.area == 0 and old_contact.length > .001:
                    shared = proposal.boundary.intersection(current[peer].boundary)
                    lost_border = shared.length == 0
                    if not lost_border and old_contact.hausdorff_distance(shared) > .02:
                        combined = proposal.union(current[peer])
                        gap = old_contact.difference(combined).union(old_contact.intersection(combined.boundary))
                        lost_border = gap.length > 1e-6
                if overlap.area > 1e-12:
                    reason = "new overlap"
                    affected = overlap
                elif lost_border:
                    reason = "uncovered former shared boundary"
                    affected = gap
            except GEOSException:
                reason = "invalid contact"
                affected = extent
            if reason:
                failures.add(country)
                if peer in generated:
                    failures.add(peer)
                if details is not None:
                    position = affected.representative_point()
                    details.append({
                        "objects": [country, peer], "reason": reason,
                        "sample": [position.x, position.y],
                    })
    return failures


def surrounding_extent(left, right):
    west, south, east, north = left.bounds
    other_west, other_south, other_east, other_north = right.bounds
    return box(min(west, other_west), min(south, other_south), max(east, other_east), max(north, other_north))


def node_display_edges(faces, names=None):
    if not all(face.is_valid for face in faces):
        raise ValueError("Invalid face at a retained border")
    if coverage_is_valid(faces):
        return faces
    noded = union_all([face.boundary for face in faces])
    divisions = get_parts(polygonize(get_parts(noded)))
    index = STRtree(faces)
    per_face = [[] for _ in faces]
    for division in divisions:
        owners = index.query(division.representative_point(), predicate="within")
        if len(owners) > 1:
            if division.area > 1e-12:
                identifies = [names[index] if names else int(index) for index in owners]
                raise ValueError(
                    f"Source or shared sections overlap for {identifies} at "
                    f"{division.representative_point().xy}, area {division.area:.12g}"
                )
            owners = [min(owners)]
        if len(owners) == 1:
            per_face[owners[0]].append(division)
    result = [coverage_union_all(parts) for parts in per_face]
    if not coverage_is_valid(result) or any(
        a.symmetric_difference(b).area > 1e-12 for a, b in zip(faces, result, strict=True)
    ):
        raise ValueError("Retained border sections cannot be joined without changing ownership")
    return result


def partition_gap_at_boundary(gap, neighbors, boundary):
    crossing = boundary.intersection(gap)
    if crossing.is_empty or crossing.difference(gap.boundary).length <= 1e-6:
        return None
    faces = [face for face in get_parts(polygonize(get_parts(gap.boundary.union(crossing))))
             if gap.covers(face.representative_point())]
    if len(faces) < 2 or gap.symmetric_difference(coverage_union_all(faces)).area > 1e-12:
        return None
    result = defaultdict(list)
    for face in faces:
        contacts = [name for name, neighbor in neighbors.items()
                    if face.boundary.intersection(neighbor.boundary).length > 1e-6]
        if len(contacts) != 1:
            return None
        result[contacts[0]].append(face)
    if set(result) != set(neighbors):
        return None
    return {name: coverage_union_all(parts) for name, parts in result.items()}


def connect_inland_boundaries(faces, reference, owners):
    names = list(faces)
    spatial = STRtree(list(faces.values()))
    lines = defaultdict(list)
    for properties, geometry in reference:
        first, second = (owners.get(properties[side].strip()) for side in ("CC1_WPID", "CC2_WPID"))
        if first and second and first != second and properties["STATUS"] == "International Boundary":
            lines[tuple(sorted((first, second)))].append(geometry)
    additions, applied = defaultdict(list), []
    for outer in get_parts(coverage_union_all(list(faces.values()))):
        for ring in outer.interiors:
            gap = Polygon(ring)
            if gap.area <= 1e-9:
                continue
            neighbors = {names[index]: faces[names[index]] for index in spatial.query(gap)
                         if faces[names[index]].boundary.intersection(gap.boundary).length > 1e-6}
            official = lines[tuple(sorted(neighbors))]
            if not official:
                continue
            replacement = partition_gap_at_boundary(gap, neighbors, union_all(official))
            if replacement:
                for name, shape_ in replacement.items():
                    additions[name].append(shape_)
                applied.append({"neighbors": sorted(neighbors), "sample": list(gap.representative_point().coords[0])})
    return {name: polygonal_face(union_all([face, *additions[name]])) for name, face in faces.items()}, applied


def source_land_in_gap(gap, neighbors, source):
    """Recover source area attached to its existing owner inside a closed blank."""
    parts = {}
    for name, display in neighbors.items():
        inside = polygonal_face(gap.intersection(source(name)))
        attached = [part for part in get_parts(inside)
                    if part.area > 1e-12 and part.boundary.intersection(display.boundary).length > 1e-6]
        if attached:
            parts[name] = union_all(attached)
    if sum(part.area for part in parts.values()) - union_all(list(parts.values())).area > 1e-12:
        return {}
    return parts


def repair_reviewed_gaps(db, rows, faces, reference, layer):
    names = list(faces)
    spatial = STRtree(list(faces.values()))
    closed = [Polygon(r) for polygon in get_parts(coverage_union_all(list(faces.values())))
              for r in polygon.interiors if Polygon(r).area > 1e-9]
    rowids = index_source_faces(db, layer)
    masters = {}
    additions, restored = defaultdict(list), []

    def read_source(name, extent):
        row = rows[name]
        if not source_ids(row):
            return MultiPolygon()
        if name not in masters:
            masters[name] = source_face(db, source_ids(row), layer, rowids)
        master = masters[name]
        clipped = polygonal_face(clip_by_rect(master, *extent.bounds))
        if not clipped.is_valid:
            clipped = polygonal_face(master.intersection(extent))
        division = row["properties"].get("division")
        if division:
            mask = shape(division["mask"])
            clipped = polygonal_face(clipped.difference(mask) if division["side"] == "owner"
                                     else clipped.intersection(mask))
        return clipped

    danube_points = [(27.877807, 44.753501), (27.891289, 44.50445)]
    danube_sources = ["https://www.afdj.ro/en/content/overview",
                      "https://bmb.ro/index.php/regulament-parc/"]
    for gap in closed:
        neighbors = {names[i]: faces[names[i]] for i in spatial.query(gap)
                     if faces[names[i]].boundary.intersection(gap.boundary).length > 1e-6}
        kind = "source-land"
        evidence = []
        if set(neighbors) == {"ROU"} and any(gap.covers(Point(*p)) for p in danube_points):
            parts, kind, evidence = {"ROU": gap}, "reviewed-lower-danube", danube_sources
        else:
            extent = box(*gap.bounds).buffer(.005).envelope
            parts = source_land_in_gap(gap, neighbors, lambda name: read_source(name, extent))
        for name, part in parts.items():
            additions[name].append(part)
            restored.append({"kind": kind, "owner": name, "squareDegrees": part.area,
                             "point": list(part.representative_point().coords[0]), "sources": evidence})

    if "KOR" in faces:
        reviewed = box(128.920, 35.1065, 129.008, 35.243)
        witness = Point(128.96075, 35.1557)
        if not faces["KOR"].covers(witness):
            neighbors = [faces[names[i]] for i in spatial.query(reviewed) if names[i] != "KOR"]
            borders = [line for _, line in reference if line.intersects(reviewed)]
            fill = inland_channel_fill(faces["KOR"], reviewed, witness, .008, borders, neighbors)
            additions["KOR"].append(fill)
            restored.append({"kind": "reviewed-lower-nakdong", "owner": "KOR",
                             "squareDegrees": fill.area, "point": list(witness.coords[0]),
                             "sources": ["https://www.busan.go.kr/humanframe/theme/ihe/assets/file/20250513busan_research_60.pdf",
                                         "https://www.eum.go.kr/web/gs/gv/gvGosiDet.jsp?seq=8959"]})
    revised = [polygonal_face(union_all([faces[name], *additions[name]])) if name in additions else faces[name]
               for name in names]
    return dict(zip(names, node_display_edges(revised, names), strict=True)), restored


def select_display_parts(source, original, borders):
    """Retain existing islands and border islands at the 1:10M display scale."""
    parts = get_parts(source)
    if len(parts) < 2:
        return source
    extents = bounds(parts)
    latitudes = (extents[:, 1] + extents[:, 3]) * .5
    areas = area(parts) * 111.195 ** 2 * np.cos(np.deg2rad(latitudes))
    retain = areas >= .25  # Keep additional visible islands below this only with existing or border evidence.
    index = STRtree(parts)
    for existing in get_parts(original):
        nearest = index.nearest(existing.representative_point())
        if parts[nearest].distance(existing) <= .02:
            retain[nearest] = True
    for border in borders:
        retain[index.query(border, predicate="intersects")] = True
    retain[np.argmax(areas)] = True
    return MultiPolygon(parts[retain])


def split_at_approved_mask(face, mask):
    owner = polygonal_face(face.difference(mask))
    member = polygonal_face(face.intersection(mask))
    if (owner.is_empty or member.is_empty or owner.intersection(member).area > 1e-12
            or face.symmetric_difference(owner.union(member)).area > 1e-12):
        raise ValueError("The approved mask must partition the new exterior without overlap")
    return owner, member


def align_source_seams(db, rows, faces, layer):
    """Return overlapping transition edges to their common source geometry."""
    source = {}
    rowids = index_source_faces(db, layer)

    def from_source(country, extent):
        row = rows[country]
        if country not in source:
            source[country] = source_face(db, source_ids(row), layer, rowids)
        face = polygonal_face(clip_by_rect(source[country], *extent.bounds))
        if not face.is_valid:
            face = polygonal_face(source[country].intersection(extent))
        division = row["properties"].get("division")
        if division:
            mask = shape(division["mask"])
            face = polygonal_face(face.difference(mask) if division["side"] == "owner" else face.intersection(mask))
        return face

    names = list(faces)
    for _ in range(3):
        geometries = list(faces.values())
        if coverage_is_valid(geometries):
            return faces
        edges = coverage_invalid_edges(geometries)
        affected = [i for i, geometry in enumerate(edges) if not geometry.is_empty]
        index = STRtree([geometries[i] for i in affected])
        masks = defaultdict(list)
        for first, geometry_index in enumerate(affected):
            left = names[geometry_index]
            for second in index.query(geometries[geometry_index], predicate="intersects"):
                if first >= second:
                    continue
                right = names[affected[second]]
                overlap = polygonal_face(faces[left].intersection(faces[right]))
                if overlap.area <= 1e-12:
                    continue
                extent = box(*overlap.bounds).buffer(.12).envelope
                original_left = from_source(left, extent)
                original_right = from_source(right, extent)
                if original_left.intersection(original_right).area > 1e-12:
                    raise ValueError(f"Source polygons overlap for {left},{right}")
                shared = original_left.boundary.intersection(original_right.boundary).difference(extent.boundary)
                if shared.length <= 1e-6:
                    raise ValueError(f"No shared source border for {left},{right}")
                repair = line_merge(shared).simplify(.001).buffer(.035, quad_segs=3)
                if not repair.covers(overlap):
                    repair = union_all([repair, overlap.buffer(.012, quad_segs=2)])
                masks[left].append(repair)
                masks[right].append(repair)
        if not masks:
            break
        for country, parts in masks.items():
            mask = union_all(parts)
            extent = box(*mask.bounds).buffer(.04).envelope
            faces[country] = use_locked_boundary(from_source(country, extent), faces[country], mask)
        print(f"Aligned source seams for {len(masks)} objects", flush=True)
    return dict(zip(names, node_display_edges(list(faces.values()), names), strict=True))


def complete_world_faces(db, rows, features, reference, layer, tolerance):
    prepared = {name: shape(row["geometry"]) for name, row in features.items()}
    aligned = align_source_seams(db, rows, prepared, layer)
    print("Shared edges match the source", flush=True)
    names = list(aligned)
    # Each batch retains upstream coordinates around its external borders.
    # With matching seams, those borders can also be simplified together.
    simplified = simplify_display_faces(list(aligned.values()), tolerance)
    print(f"Generalized {sum(get_num_coordinates(simplified))} display coordinates", flush=True)
    connected, repairs = connect_inland_boundaries(
        dict(zip(names, simplified, strict=True)), reference,
        {wp: country for country, row in rows.items() for wp in source_ids(row)},
    )
    repaired = node_display_edges(list(connected.values()), names)
    for country, face in zip(names, repaired, strict=True):
        features[country]["geometry"] = mapping(face)
        features[country]["properties"]["coordinates"] = int(get_num_coordinates(face))
    return repairs


def prepare_divided_faces(db, group, rows, original, by_wp, tolerance, layer, rowids):
    divisions = [rows[country]["properties"].get("division") for country in group]
    if len(divisions) != 2 or not all(divisions):
        raise ValueError("Both sides of an existing split must be prepared together")
    left, right = divisions
    if (left["featureId"] != right["featureId"] or left["source"] != right["source"]
            or left["mask"] != right["mask"] or {left["side"], right["side"]} != {"owner", "member"}):
        raise ValueError("The two objects do not use the same approved division")
    feature_id = left["featureId"]
    outer = select_display_parts(
        source_face(db, [feature_id], layer, rowids), union_all([original[id] for id in group]), by_wp[feature_id]
    )
    generalized = simplify_display_faces([outer], tolerance)[0]
    owner, member = split_at_approved_mask(generalized, shape(left["mask"]))
    return [owner if division["side"] == "owner" else member for division in divisions]


def display_groups(db, rows, boundaries, layer):
    """Group neighboring upstream faces, limiting the working vertex count."""
    selected = {row["id"]: source_ids(row) for row in rows}
    selected = {country: keys for country, keys in selected.items() if keys}
    divided = defaultdict(list)
    for row in rows:
        division = row["properties"].get("division")
        if division:
            divided[division["featureId"]].append(row["id"])
            selected.pop(row["id"])
    wp_owner = {wp: country for country, keys in selected.items() for wp in keys}
    stored_sizes = dict(db.execute(f"SELECT WP_ID, length(geom) FROM {layer}"))
    sizes = {country: sum(stored_sizes.get(key, 0) for key in keys) for country, keys in selected.items()}
    adjacency = defaultdict(set)
    for left, right in (*boundaries, GUANTANAMO_SHARED_EDGE):
        a, b = wp_owner.get(left), wp_owner.get(right)
        if a and b and a != b:
            adjacency[a].add(b)
            adjacency[b].add(a)
    groups = list(divided.values())
    remaining = set(selected)
    while remaining:
        first = min(remaining)
        remaining.remove(first)
        group, pending = [first], sorted(adjacency[first])
        size = sizes[first]
        while pending:
            peer = pending.pop(0)
            if peer not in remaining or size + sizes[peer] > 24 * 1024 * 1024:
                continue
            group.append(peer)
            remaining.remove(peer)
            size += sizes[peer]
            pending.extend(sorted(adjacency[peer] & remaining))
        groups.append(group)
    return groups


def candidate_feature(row, proposal):
    properties = row["properties"]
    return {
        "type": "Feature", "id": row["id"],
        "properties": {
            "sourceEntityId": properties["sourceId"],
            "before": properties["binding"]["geometryRef"],
            "wpIds": source_ids(row),
            "coordinates": int(get_num_coordinates(proposal)),
            **({"divisionSource": properties["division"]["source"]} if properties.get("division") else {}),
        },
        "geometry": mapping(proposal),
    }


def candidate_collection(baseline, tolerance, features, adaptations, held):
    return {
        "type": "FeatureCollection",
        "baseline": baseline["baseline"],
        "displayValidFrom": baseline["cutoff"],
        "previousDisplayThrough": str(date.fromisoformat(baseline["cutoff"]) - timedelta(days=1)),
        "method": "geos-coverage-visvalingam-whyatt",
        "toleranceDegrees": tolerance,
        "additionalIslandAreaKm2": .25,
        "held": held,
        "adaptations": adaptations,
        "features": list(features),
    }


def make_gap_candidate(baseline, db, reference, tolerance, layer):
    rows = {row["id"]: row for row in baseline["features"]}
    before = {name: shape(row["geometry"]) for name, row in rows.items()}
    revised, restored = repair_reviewed_gaps(db, rows, before, reference, layer)
    changed = {name for name, face in revised.items()
               if not before[name].equals_exact(face, tolerance=0, normalize=True)}
    divisions = {rows[name]["properties"]["division"]["featureId"]
                 for name in changed if "division" in rows[name]["properties"]}
    features = []
    for name, row in rows.items():
        if name in changed:
            features.append(candidate_feature(row, revised[name]))
        elif row["properties"].get("division", {}).get("featureId") in divisions:
            retained = candidate_feature(row, before[name])
            retained["geometry"] = row["geometry"]
            features.append(retained)
    return candidate_collection(baseline, tolerance, features, {"gapRepairs": restored}, {})


def make_candidate(baseline, db, reference, groups, tolerance, layer):
    rows = {row["id"]: row for row in baseline["features"]}
    boundaries = reference_boundaries(reference)
    old = {identifier: shape(row["geometry"]) for identifier, row in rows.items()}
    features = {}
    held = {
        identifier: "Established display partition or unresolved source"
        for identifier, row in rows.items() if not source_ids(row)
    }
    requested = {identifier for group in groups for identifier in group}
    if len(requested) != sum(map(len, groups)):
        raise ValueError("Country requested in more than one display group")
    complete = requested == set(rows)
    additions, control = controlled_faces(db, rows, reference, layer)
    if requested.intersection({"KOR", "PRK"}):
        if not {"KOR", "PRK"}.issubset(requested):
            raise ValueError("The demarcation line requires both Korean display polygons")
        for country, face in korean_demarcation_faces(db, reference, layer.endswith("_G65")).items():
            additions[country].append(face)
    pending_groups = list(groups)
    adaptations = {}

    romania_ids = source_ids(rows["ROU"]) if "ROU" in rows else []
    romania_borders = [
        line for pair, lines in boundaries.items()
        if any(identifier in pair for identifier in romania_ids) for line in lines
    ]
    by_wp = defaultdict(list)
    for (left, right), lines in boundaries.items():
        by_wp[left].extend(lines)
        by_wp[right].extend(lines)
    def retry_or_hold(group, explanation):
        if len(group) > 1 and not any(rows[id]["properties"].get("division") for id in group):
            middle = len(group) // 2
            pending_groups.extend([group[:middle], group[middle:]])
        else:
            held.update(dict.fromkeys(group, explanation))
        print(f"Deferred {','.join(group)}: {explanation}", flush=True)

    package = Path(db.execute("PRAGMA database_list").fetchone()[2]).as_uri() + "?mode=ro&immutable=1"
    rowids = index_source_faces(db, layer)

    def prepare_group(group):
        source_by_id = {identifier: source_ids(rows[identifier]) for identifier in group}
        if any(not identifiers for identifiers in source_by_id.values()):
            raise ValueError("Unresolved source face")
        source_owners = {
            wp_id: country
            for country, identifiers in source_by_id.items() for wp_id in identifiers
        }
        divided = any(rows[id]["properties"].get("division") for id in group)
        if not divided and len(source_owners) != sum(map(len, source_by_id.values())):
            raise ValueError("A high-resolution source face has multiple project owners")
        for decision in control:
            if decision["owner"] in group:
                source_owners[decision["wpId"]] = decision["owner"]
        external_borders = [
            line for (left, right), lines in boundaries.items()
            if (left in source_owners) != (right in source_owners)
            for line in lines
        ]
        with closing(sqlite3.connect(package, uri=True)) as source_db:
            if divided:
                simplified = prepare_divided_faces(source_db, group, rows, old, by_wp, tolerance, layer, rowids)
                faces = simplified
            else:
                faces = [
                    select_display_parts(
                        union_all([source_face(source_db, source_by_id[country], layer, rowids), *additions.get(country, ())]),
                        old[country], [line for wp in source_by_id[country] for line in by_wp[wp]],
                    )
                    for country in group
                ]
                if "ROU" in group:
                    romania = group.index("ROU")
                    fill = romania_water(
                        faces[romania], romania_borders, [face for index, face in enumerate(faces) if index != romania]
                    )
                    faces[romania] = faces[romania].union(fill)
                faces = node_display_edges(faces, group)
                simplified = simplify_display_faces(faces, tolerance)
            lock = union_all(
                [line.simplify(.002).buffer(.05, quad_segs=3) for line in external_borders]
            ) if external_borders else GeometryCollection()
            simplified = [
                use_locked_boundary(source, face, lock)
                for source, face in zip(faces, simplified, strict=True)
            ]
        simplified = node_display_edges(simplified, group)
        for country, proposal in zip(group, simplified, strict=True):
            if proposal.is_empty:
                raise ValueError(f"No display face for {country}")
            if country == "ROU" and not all(proposal.covers(Point(*seed)) for _, seed, _ in ROMANIA_CHANNELS):
                raise ValueError("Generalization excludes a verified inland channel")
        contact_details = []
        if not complete and coverage_conflicts(old, dict(zip(group, simplified, strict=True)), contact_details):
            raise ValueError(json.dumps(contact_details[:4], separators=(",", ":")))
        return {country: candidate_feature(rows[country], proposal)
                for country, proposal in zip(group, simplified, strict=True)}

    with ThreadPoolExecutor(max_workers=4) as executor:
        while pending_groups:
            tasks = {executor.submit(prepare_group, group): group for group in pending_groups}
            pending_groups.clear()
            for future in as_completed(tasks):
                group = tasks[future]
                try:
                    features.update(future.result())
                    print(f"Prepared {','.join(group)} ({len(features)}/{len(requested)})", flush=True)
                except (ValueError, GEOSException) as error:
                    retry_or_hold(group, str(error))
    features = {name: features[name] for name in rows if name in features}
    if complete:
        if held:
            raise ValueError("Whole-world source reconstruction is incomplete: " + json.dumps(held, sort_keys=True))
        adaptations["inlandBoundaries"] = complete_world_faces(
            db, rows, features, reference, layer, tolerance
        )
    adaptations["effectiveControl"] = control
    if {"KOR", "PRK"}.issubset(requested):
        adaptations["koreanDemarcationLine"] = "121eb8f6-5a86-46be-beb2-451c9a558382"
    return candidate_collection(baseline, tolerance, features.values(), adaptations, held)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--geopackage", type=Path, required=True)
    parser.add_argument("--boundaries", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source-layer", choices=("DoS_WP_11_4", "DoS_WP_11_4_G65"), default="DoS_WP_11_4")
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--group", action="append", help="Comma-separated current object IDs")
    selection.add_argument("--all", action="store_true", help="Generate for every eligible modern object")
    selection.add_argument("--repair-gaps", action="store_true", help="Recover original land and reviewed lower river channels")
    parser.add_argument("--tolerance-degrees", type=float, required=True)
    options = parser.parse_args()
    if not 0 < options.tolerance_degrees < 1:
        parser.error("expected a positive subdegree simplification tolerance")
    baseline = json.loads(options.baseline.read_bytes())
    reference = load_reference_features(options.boundaries)
    uri = options.geopackage.resolve().as_uri() + "?mode=ro&immutable=1"
    with sqlite3.connect(uri, uri=True) as database:
        if options.repair_gaps:
            candidate = make_gap_candidate(baseline, database, reference, options.tolerance_degrees, options.source_layer)
        else:
            groups = (
                display_groups(database, baseline["features"], reference_boundaries(reference), options.source_layer) if options.all
                else [group.split(",") for group in options.group]
            )
            candidate = make_candidate(baseline, database, reference, groups, options.tolerance_degrees, options.source_layer)
    if options.all and len(candidate["features"]) != len(baseline["features"]):
        raise ValueError("World reconstruction did not produce every current object")
    with options.boundaries.open("rb") as lines, options.geopackage.open("rb") as world:
        candidate["source"] = {
            "lsibVersion": "11.4",
            "boundarySha256": file_digest(lines, "sha256").hexdigest(),
            "worldPolygonsSha256": file_digest(world, "sha256").hexdigest(),
            "shorelineLayer": "DoS_WP_Shoreline_G65" if options.source_layer.endswith("_G65") else "DoS_WP_Shoreline",
            "polygonLayer": options.source_layer,
        }
    pending = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=options.output.parent, suffix=".tmp", delete=False
        ) as stream:
            pending = Path(stream.name)
            json.dump(candidate, stream, separators=(",", ":"))
        os.link(pending, options.output)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    print(json.dumps({
        "changed": len(candidate["features"]),
        "held": candidate["held"],
        "outputBytes": options.output.stat().st_size,
    }))


if __name__ == "__main__":
    main()
