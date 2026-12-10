"""Build an indexed, immutable 1:10M reference GeoPackage from regional GIS inputs."""
import argparse
from collections import defaultdict
from contextlib import closing
from hashlib import file_digest, sha256
import json
from pathlib import Path
import sqlite3
from struct import pack
from time import perf_counter

from pyproj import CRS, Transformer
import shapely as sh
from shapely.geometry import box, shape
from shapely.ops import transform

EPSG = 3035
WP = "DoS_WP_11_4"
SHORE = "DoS_WP_Shoreline"
LSIB = "DoS_LSIB_11_4"
TOLERANCES = (250, 500, 750, 1000, 1500, 2000)
GEOMETRY_COLUMNS = {
    WP: ("GENC_3", "WP_ID"),
    SHORE: (),
    LSIB: ("CC1_GENC3", "CC2_GENC3", "ID"),
}


def parts(geometry, kind):
    if geometry.geom_type == kind:
        if not geometry.is_empty:
            yield geometry
        return
    for part in getattr(geometry, "geoms", ()):
        yield from parts(part, kind)


def read_geometry(blob):
    if len(blob) < 9 or blob[:2] != b"GP":
        raise ValueError("Invalid GeoPackage geometry header")
    envelope = (blob[3] >> 1) & 7
    return sh.from_wkb(memoryview(blob)[8 + (0, 32, 48, 48, 64)[envelope]:].tobytes())


def projected_clip(geometry, extent, project, kind):
    # Discard distant islands before repair or reprojection of multipart countries.
    for source in parts(geometry, kind):
        if not extent.intersects(box(*source.bounds)):
            continue
        if not source.is_valid:
            source = sh.make_valid(sh.clip_by_rect(source, *extent.bounds))
        scoped = source.intersection(extent)
        for part in parts(scoped, kind):
            yield transform(project, part)


def source_rows(db, layer, bounds):
    left, bottom, right, top = bounds
    columns = "".join(f",source.{name}" for name in GEOMETRY_COLUMNS[layer])
    return db.execute(
        f"SELECT source.fid,source.geom{columns} FROM rtree_{layer}_geom AS idx "
        f"JOIN {layer} AS source ON source.fid=idx.id "
        "WHERE idx.minx<=? AND idx.maxx>=? AND idx.miny<=? AND idx.maxy>=? "
        "ORDER BY source.fid", (right, left, top, bottom),
    )


def generalize_coverage(groups, tolerance):
    polygons = [polygon for group in groups.values() for polygon in group]
    owners = [owner for owner, group in groups.items() for _ in group]
    valid = bool(polygons) and bool(sh.coverage_is_valid(polygons))
    if not valid:
        return None
    simplified = sh.coverage_simplify(polygons, tolerance)
    if not sh.coverage_is_valid(simplified):
        raise ValueError("Generalization introduced invalid shared edges")
    result = defaultdict(list)
    for owner, original, candidate in zip(owners, polygons, simplified):
        if not candidate.is_valid or len(original.interiors) != len(candidate.interiors):
            raise ValueError("Generalization changed polygon ring topology")
        result[owner].append(candidate)
    return result


def open_reference(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True))


def verify_source(path, expected):
    with path.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    if digest != expected:
        raise ValueError("GeoPackage source hash mismatch")
    return digest


def encode_geometry(geometry, srs=EPSG):
    return pack("<2sBBi", b"GP", 0, 1, srs) + sh.to_wkb(geometry, byte_order=1)


def init_package(db, bounds, metadata, *, srs=EPSG, title="NE 1:10M reference features"):
    db.executescript("""
        PRAGMA application_id=1196444487;
        PRAGMA user_version=10300;
        CREATE TABLE gpkg_spatial_ref_sys (
            srs_name TEXT NOT NULL, srs_id INTEGER PRIMARY KEY, organization TEXT NOT NULL,
            organization_coordsys_id INTEGER NOT NULL, definition TEXT NOT NULL, description TEXT
        );
        CREATE TABLE gpkg_contents (
            table_name TEXT PRIMARY KEY, data_type TEXT NOT NULL, identifier TEXT UNIQUE,
            description TEXT DEFAULT '', last_change DATETIME NOT NULL DEFAULT
            (strftime('%Y-%m-%dT%H:%M:%fZ','now')), min_x DOUBLE, min_y DOUBLE,
            max_x DOUBLE, max_y DOUBLE, srs_id INTEGER REFERENCES gpkg_spatial_ref_sys(srs_id)
        );
        CREATE TABLE gpkg_geometry_columns (
            table_name TEXT NOT NULL REFERENCES gpkg_contents(table_name), column_name TEXT NOT NULL,
            geometry_type_name TEXT NOT NULL, srs_id INTEGER NOT NULL REFERENCES gpkg_spatial_ref_sys(srs_id),
            z TINYINT NOT NULL, m TINYINT NOT NULL, PRIMARY KEY (table_name,column_name)
        );
        CREATE TABLE gpkg_extensions (
            table_name TEXT, column_name TEXT, extension_name TEXT NOT NULL,
            definition TEXT NOT NULL, scope TEXT NOT NULL, UNIQUE(table_name,column_name,extension_name)
        );
        CREATE TABLE reference_features (
            fid INTEGER PRIMARY KEY, geom GEOMETRY NOT NULL, role TEXT NOT NULL,
            owner TEXT NOT NULL, source_id TEXT NOT NULL, tolerance_m INTEGER
        );
        CREATE VIRTUAL TABLE rtree_reference_features_geom USING rtree(id,minx,maxx,miny,maxy);
        CREATE TABLE reference_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE INDEX reference_identity ON reference_features(role,owner,source_id,tolerance_m);
    """)
    db.executemany("INSERT INTO gpkg_spatial_ref_sys VALUES (?,?,?,?,?,NULL)", (
        ("Undefined Cartesian", -1, "NONE", -1, "undefined"),
        ("Undefined geographic", 0, "NONE", 0, "undefined"),
        ("WGS 84", 4326, "EPSG", 4326, CRS.from_epsg(4326).to_wkt("WKT1_GDAL")),
    ))
    if srs != 4326:
        crs = CRS.from_epsg(srs)
        db.execute("INSERT INTO gpkg_spatial_ref_sys VALUES (?,?,?,?,?,NULL)",
                   (crs.name, srs, "EPSG", srs, crs.to_wkt("WKT1_GDAL")))
    db.execute("INSERT INTO gpkg_contents(table_name,data_type,identifier,min_x,min_y,max_x,max_y,srs_id)"
               " VALUES ('reference_features','features',?,?,?,?,?,?)",
               (title, *bounds, srs))
    db.execute("INSERT INTO gpkg_geometry_columns VALUES ('reference_features','geom','GEOMETRY',?,0,0)", (srs,))
    db.execute("INSERT INTO gpkg_extensions VALUES ('reference_features','geom','gpkg_rtree_index',"
               "'http://www.geopackage.org/spec/#extension_rtree','write-only')")
    db.executemany("INSERT INTO reference_metadata VALUES (?,?)",
                   ((key, json.dumps(value, separators=(",", ":"))) for key, value in metadata.items()))


def insert(db, row, *, srs=EPSG):
    role, owner, source_id, tolerance, geometry = row
    cur = db.execute("INSERT INTO reference_features(geom,role,owner,source_id,tolerance_m) VALUES (?,?,?,?,?)",
                     (encode_geometry(geometry, srs), role, owner, str(source_id), tolerance))
    x0, y0, x1, y1 = geometry.bounds
    db.execute("INSERT INTO rtree_reference_features_geom VALUES (?,?,?,?,?)", (cur.lastrowid, x0, x1, y0, y1))


def features(db, bounds, role, owner=None):
    x0, y0, x1, y1 = bounds
    rows = db.execute(
        "SELECT source_id,tolerance_m,geom FROM rtree_reference_features_geom AS r "
        "JOIN reference_features AS f ON r.id=f.fid WHERE r.minx<=? AND r.maxx>=? "
        "AND r.miny<=? AND r.maxy>=? AND role=? AND (? IS NULL OR owner=?) ORDER BY f.fid",
        (x1, x0, y1, y0, role, owner, owner),
    )
    return [(source, tolerance, read_geometry(blob)) for source, tolerance, blob in rows]


def build_region(source, output, region, verified_source_hash, local_water=None):
    if output.exists():
        raise FileExistsError(output)
    start = perf_counter()
    extent = box(*region["bounds"])
    project = Transformer.from_crs(4326, EPSG, always_xy=True).transform
    output_rows = []
    groups = defaultdict(list)
    water = None
    if local_water is not None:
        content = local_water.read_bytes()
        if sha256(content).hexdigest() != region["waterSource"]["sha256"]:
            raise ValueError("Independent water reference does not match its recorded hash")
        supplemental = json.loads(content)
        water = sh.union_all([transform(project, shape(feature["geometry"]))
                              for feature in supplemental["features"]])
        if water.is_empty or not water.is_valid:
            raise ValueError("Invalid independent water reference")
        for part in parts(water.boundary, "LineString"):
            output_rows.append(("coast-source", "", region["waterSource"]["sha256"], None, part))
    with open_reference(source) as db:
        for fid, blob, owner, wp_id in source_rows(db, WP, extent.bounds):
            owner = (owner or "").strip()
            if owner not in region["owners"]:
                continue
            for i, area in enumerate(projected_clip(read_geometry(blob), extent, project, "Polygon")):
                land = area if water is None else area.difference(water)
                for j, polygon in enumerate(parts(land, "Polygon")):
                    source_id = f"{fid}/{wp_id}/{i}/{j}"
                    groups[source_id, owner].append(polygon)
                    output_rows.append(("land-coverage-source", owner, source_id, None, polygon))
        for source_layer, raw_role in ((SHORE, "coast-source"), (LSIB, "border-source")):
            for fid, blob, *properties in source_rows(db, source_layer, extent.bounds):
                owner = ""
                source_id = fid
                if properties:
                    first, second, source_id = properties
                    owners = {(first or "").strip(), (second or "").strip()} - {""}
                    if not owners.intersection(region["owners"]):
                        continue
                    owner = "|".join(sorted(owners))
                for arc in projected_clip(read_geometry(blob), extent, project, "LineString"):
                    output_rows.append((raw_role, owner, source_id, None, arc))
                    if source_layer == LSIB:
                        for tolerance in TOLERANCES:
                            candidate = arc.simplify(tolerance, preserve_topology=True)
                            if candidate.is_simple and not candidate.is_empty:
                                output_rows.append(("border-reference", owner, source_id, tolerance, candidate))

    coverage_valid = bool(groups) and bool(sh.coverage_is_valid([poly for group in groups.values() for poly in group]))
    if coverage_valid:
        for tolerance in TOLERANCES:
            for (source_id, owner), polygons in generalize_coverage(groups, tolerance).items():
                for poly in polygons:
                    output_rows.append(("land-coverage-reference", owner, source_id, tolerance, poly))
    metadata = {"schemaVersion": 1, "scale": 10_000_000, "projection": f"EPSG:{EPSG}", "region": region,
                "worldPolygonsSha256": verified_source_hash, "coverageValid": coverage_valid,
                "tolerancesMetres": TOLERANCES}
    with closing(sqlite3.connect(output)) as db, db:
        init_package(db, transform(project, extent).bounds, metadata)
        for row in output_rows:
            insert(db, row)
        if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("Reference package integrity check failed")
    return {"id": region["id"], "seconds": perf_counter() - start, "bytes": output.stat().st_size,
            "features": len(output_rows), "coverageValid": coverage_valid}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--region", type=Path, required=True, action="append")
    parser.add_argument("--source-sha256", required=True)
    parser.add_argument("--local-water", type=Path)
    parser.add_argument("--output", type=Path, required=True, action="append")
    args = parser.parse_args()
    if len(args.source_sha256) != 64 or any(c not in "0123456789abcdef" for c in args.source_sha256):
        parser.error("--source-sha256 must be a verified SHA-256")
    if len(args.region) != len(args.output) or len(set(args.output)) != len(args.output):
        parser.error("Pair each region with a distinct output")
    regions = [json.loads(path.read_bytes()) for path in args.region]
    if sum("waterSource" in region for region in regions) != bool(args.local_water):
        parser.error("Supply the supplemental water file for its one declared region")
    verified_source_hash = verify_source(args.source, args.source_sha256)
    for region, output in zip(regions, args.output):
        water = args.local_water if "waterSource" in region else None
        print(json.dumps(build_region(args.source, output, region, verified_source_hash, water)))


if __name__ == "__main__":
    main()
