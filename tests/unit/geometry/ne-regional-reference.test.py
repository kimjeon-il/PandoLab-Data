import importlib.util
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import unittest

from shapely.geometry import LineString, box

ROOT = Path(__file__).resolve().parents[3] / "tools" / "gis" / "lsib"


def module(name):
    specification = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    value = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(value)
    return value


reference = module("ne-regional-reference")
scope = module("ne-alignment-scope")
rescreen = module("ne-regional-rescreen")


class RegionalReferenceTests(unittest.TestCase):
    def test_source_identity_is_verified_against_opened_package_bytes(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "source.gpkg"
            path.write_bytes(b"verified package")
            identity = sha256(path.read_bytes()).hexdigest()
            self.assertEqual(reference.verify_source(path, identity), identity)
            with self.assertRaisesRegex(ValueError, "source hash mismatch"):
                reference.verify_source(path, "0" * 64)

    def test_projected_region_origin_preserves_signed_coordinates(self):
        self.assertEqual(rescreen.region_origin("-10--2"), (-3_600_000, -720_000))
        self.assertEqual(rescreen.region_origin("10-2"), (3_600_000, 720_000))

    def test_shared_coverage_survives_generalization(self):
        a = box(0, 0, 1000, 1000)
        b = box(1000, 0, 2000, 1000)
        result = reference.generalize_coverage({"A": [a], "B": [b]}, 250)
        left, right = result["A"][0], result["B"][0]
        self.assertEqual(left.intersection(right).area, 0)
        self.assertTrue(left.boundary.intersection(right.boundary).equals(LineString([(1000, 0), (1000, 1000)])))
        self.assertIsNone(reference.generalize_coverage({"A": [a], "B": [box(900, 0, 1900, 1000)]}, 250))

    def test_spatially_filtered_readback_keeps_original_source_and_projection(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "reference.gpkg"
            near = LineString([(100, 100), (300, 400)])
            distant = LineString([(2000, 1000), (2900, 1200)])
            with closing(sqlite3.connect(path)) as db, db:
                reference.init_package(db, (0, 0, 3000, 2000), {"projection": "EPSG:3035", "scale": 10_000_000})
                reference.insert(db, ("coast-source", "AAA", "feature-a", None, near))
                reference.insert(db, ("coast-source", "AAA", "feature-b", None, distant))
                reference.insert(db, ("coast-source", "BBB", "feature-c", None, near))
            with reference.open_reference(path) as db:
                rows = reference.features(db, (0, 0, 600, 600), "coast-source", "AAA")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][:2], ("feature-a", None))
                self.assertTrue(rows[0][2].equals_exact(near, 0))
                self.assertEqual(db.execute("SELECT srs_id FROM gpkg_geometry_columns").fetchone(), (3035,))

    def test_scope_distinguishes_frozen_boundary_from_outside_placeholder(self):
        out = {"owner": "COAST", "status": "held", "reason": "outside-selected-coastal-windows"}
        locked = {"owner": "BBB", "status": "held", "reason": "previously-corrected-shared-border"}
        corrected = {"owner": "BBB", "status": "corrected"}
        self.assertTrue(scope.outside_review(out))
        self.assertFalse(scope.retained_lock(out))
        self.assertFalse(scope.outside_review(locked))
        self.assertTrue(scope.retained_lock(locked))
        self.assertTrue(scope.retained_lock(corrected))

    def test_reference_reuse_is_bound_to_source_and_target_density(self):
        raw = LineString([(100, 100), (200, 180), (300, 120)])
        reference_arc = LineString([(100, 100), (300, 120)])
        identity = rescreen.reference_identity(raw, reference_arc)
        revised = rescreen.reference_identity(raw, raw)
        self.assertNotEqual(identity, revised)
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            with closing(sqlite3.connect(folder / "reviewed-source-0-0.gpkg")) as db, db:
                reference.init_package(db, (0, 0, 400, 400),
                                       {"scale": 10_000_000, "region": "0-0", "projection": "EPSG:3035"})
                reference.insert(db, ("reference-arc", "COAST", identity, 250, reference_arc))
                reference.insert(db, ("reference-arc", "COAST", revised, 250, raw))
            tolerance, found = rescreen.saved_reference(folder, "0-0", identity, "COAST", raw)
            self.assertEqual(tolerance, 250)
            self.assertTrue(found.equals_exact(reference_arc, 0))
            self.assertIsNone(rescreen.saved_reference(folder, "0-0", revised, "COAST", raw))

    def test_route_admission_requires_named_or_archived_source_provenance(self):
        section = {"owner": "COAST"}
        self.assertIsNone(scope.section_source(section, {}, "receipt", 4))
        self.assertTrue(rescreen.route_is_uncertain({"reason": None, "sourceId": None}))
        document = {"source": {"worldPolygonsSha256": "0" * 64}}
        archived = scope.section_source(section, document, "digest", 4)
        self.assertEqual(archived, "receipt:digest#sections/4")
        self.assertFalse(rescreen.route_is_uncertain({"reason": None, "sourceId": archived}))


if __name__ == "__main__":
    unittest.main()
