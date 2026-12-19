import importlib.util
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from shapely import to_wkb
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box, mapping


SOURCE = (
    Path(__file__).resolve().parents[3]
    / "tools/gis/lsib/lsib-display-coverage.py"
)
spec = importlib.util.spec_from_file_location("lsib_display_coverage", SOURCE)
coverage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(coverage)


class DisplayCoverageTest(unittest.TestCase):
    def test_source_recovery_stays_inside_the_gap_and_leaves_unassigned_water(self):
        gap = box(1, 1, 2, 2)
        neighbors = {"west": box(0, 0, 1, 3), "east": box(2, 0, 3, 3)}
        source = {"west": box(0, 0, 1.4, 3), "east": box(1.8, 0, 3, 3)}

        result = coverage.source_land_in_gap(gap, neighbors, source.__getitem__)

        self.assertTrue(result["west"].equals(box(1, 1, 1.4, 2)))
        self.assertTrue(result["east"].equals(box(1.8, 1, 2, 2)))
        self.assertFalse(any(part.covers(Point(1.6, 1.5)) for part in result.values()))

    def test_source_recovery_rejects_competing_ownership(self):
        gap = box(1, 1, 2, 2)
        neighbors = {"west": box(0, 0, 1, 3), "east": box(2, 0, 3, 3)}
        source = {"west": box(0, 0, 1.6, 3), "east": box(1.5, 0, 3, 3)}

        self.assertEqual(coverage.source_land_in_gap(gap, neighbors, source.__getitem__), {})

    def test_one_sided_repair_includes_the_exact_retained_division_shape(self):
        faces = {"owner": box(0, 0, 1, 1), "member": box(1, 0, 2, 1)}
        features = [{
            "id": name,
            "geometry": mapping(geom),
            "properties": {
                "sourceId": name, "binding": {"geometryRef": {"id": name, "version": 1}},
                "approvedWpIds": ["original-face"],
                "division": {"featureId": "original-face", "source": {"reference": "approved"}},
            },
        } for name, geom in faces.items()]
        baseline = {"baseline": "base", "cutoff": "2026-11-26", "features": features}
        repaired = {**faces, "owner": box(-1, 0, 1, 1)}
        with patch.object(coverage, "repair_reviewed_gaps", return_value=(repaired, [])):
            candidate = coverage.make_gap_candidate(baseline, None, [], .0075, None)

        self.assertEqual([row["id"] for row in candidate["features"]], ["owner", "member"])
        self.assertEqual(candidate["features"][1]["geometry"], features[1]["geometry"])

    def test_independent_groups_recover_the_shared_source_edge(self):
        rows = {name: {"properties": {"approvedWpIds": [name]}} for name in ("west", "east")}
        source = {"west": box(0, 0, 1, 1), "east": box(1, 0, 2, 1)}
        inputs = {"west": box(0, 0, 1.01, 1), "east": box(0.99, 0, 2, 1)}
        with sqlite3.connect(":memory:") as package:
            package.execute("CREATE TABLE DoS_WP_11_4 (WP_ID TEXT, geom BLOB)")
            package.executemany(
                "INSERT INTO DoS_WP_11_4 VALUES (?,?)",
                [(name, b"GP" + bytes(6) + to_wkb(geometry)) for name, geometry in source.items()],
            )
            aligned = coverage.align_source_seams(package, rows, inputs, "DoS_WP_11_4")
        self.assertTrue(coverage.coverage_is_valid(list(aligned.values())))
        for name, geometry in aligned.items():
            self.assertTrue(geometry.equals(source[name]))

    def test_guantanamo_and_cuba_share_one_simplification_group(self):
        cuba, base = coverage.GUANTANAMO_SHARED_EDGE
        rows = [
            {"id": "CUB", "properties": {"approvedWpIds": [cuba]}},
            {"id": "USG", "properties": {"approvedWpIds": [base]}},
        ]
        with sqlite3.connect(":memory:") as package:
            package.execute("CREATE TABLE DoS_WP_11_4_G65 (WP_ID TEXT, geom BLOB)")
            package.executemany(
                "INSERT INTO DoS_WP_11_4_G65 VALUES (?,?)", [(cuba, b"polygon"), (base, b"polygon")]
            )
            groups = coverage.display_groups(package, rows, {}, "DoS_WP_11_4_G65")
        self.assertEqual(groups, [["CUB", "USG"]])

    def test_closed_border_gap_is_partitioned_at_the_official_line(self):
        gap = box(1, 1, 2, 2)
        neighbors = {
            "west": box(0, 0, 1.4, 3).difference(gap),
            "east": box(1.4, 0, 3, 3).difference(gap),
        }
        official = LineString([(1.4, 0), (1.4, 3)])

        pieces = coverage.partition_gap_at_boundary(gap, neighbors, official)

        self.assertTrue(pieces["west"].equals(box(1, 1, 1.4, 2)))
        self.assertTrue(pieces["east"].equals(box(1.4, 1, 2, 2)))
        self.assertIsNone(coverage.partition_gap_at_boundary(gap, neighbors, LineString([(1.4, 0), (1.4, 1.5)])))

    def test_both_countries_reuse_the_simplified_shared_edge(self):
        shared = [(1, 0), (1.02, 0.5), (1, 1)]
        west = Polygon([(0, 0), *shared, (0, 1)])
        east = Polygon([*reversed(shared), (2, 0), (2, 1)])

        left, right = coverage.simplify_display_faces([west, east], 0.2)

        self.assertTrue(left.intersection(right).equals(LineString([shared[0], shared[-1]])))
        self.assertTrue(left.union(right).equals(box(0, 0, 2, 1)))

    def test_inland_channel_joins_only_the_reviewed_banks(self):
        land = box(0, 0, 1, 3).union(box(1.1, 0, 2, 3))
        inland = box(0.5, 0.5, 1.5, 2.5)
        seed = Point(1.05, 1.5)

        fill = coverage.inland_channel_fill(land, inland, seed, 0.1)

        self.assertTrue(fill.covers(seed))
        self.assertTrue(inland.covers(fill))
        self.assertTrue(fill.intersection(land).area == 0)
        self.assertFalse(land.union(fill).covers(Point(1.05, 2.75)))

    def test_international_boundary_blocks_a_channel_fill(self):
        land = box(0, 0, 1, 3).union(box(1.1, 0, 2, 3))
        border = LineString([(1.05, 0), (1.05, 3)])
        with self.assertRaisesRegex(ValueError, "international boundary"):
            coverage.inland_channel_fill(land, box(0.5, 0.5, 1.5, 2.5), Point(1.05, 1.5), 0.1, borders=[border])

    def test_preserves_locked_border_while_adopting_coast(self):
        original = box(0, 0, 1, 1)
        proposal = box(-0.1, 0, 1.04, 1)
        neighbor = box(1, 0, 2, 1)
        border = LineString([(1, 0), (1, 1)])

        updated = coverage.use_locked_boundary(original, proposal, border.buffer(0.1))

        self.assertTrue(updated.intersection(neighbor).equals(original.intersection(neighbor)))
        self.assertTrue(updated.covers(Point(-0.05, 0.5)))

    def test_locked_and_generalized_edges_are_split_at_the_same_nodes(self):
        west = Polygon([(0, 0), (1, 0), (1, 0.5), (1, 1), (0, 1)])
        east = box(1, 0, 2, 1)

        corrected_west, corrected_east = coverage.node_display_edges([west, east])

        self.assertTrue(corrected_west.equals(west))
        self.assertTrue(corrected_east.equals(east))
        self.assertTrue(coverage.coverage_is_valid([corrected_west, corrected_east]))

    def test_tiny_existing_and_international_islands_are_retained(self):
        main = box(0, 0, 1, 1)
        existing = box(2, 0, 2.0001, 0.0001)
        international = box(3, 0, 3.0001, 0.0001)
        speck = box(4, 0, 4.0001, 0.0001)
        border = LineString([(3.00005, 0), (3.00005, 0.0001)])

        reduced = coverage.select_display_parts(
            MultiPolygon([main, existing, international, speck]),
            MultiPolygon([main, existing]),
            [border],
        )

        self.assertTrue(reduced.equals(MultiPolygon([main, existing, international])))

    def test_new_overlap_between_generated_groups_is_detected(self):
        old = {"AAA": box(0, 0, 1, 1), "BBB": box(1.1, 0, 2.1, 1)}
        generated = {"AAA": box(0, 0, 1.06, 1), "BBB": box(1.04, 0, 2.1, 1)}
        self.assertEqual(
            coverage.coverage_conflicts(old, generated),
            {"AAA", "BBB"},
        )

    def test_a_shared_corner_cannot_replace_an_international_border(self):
        old = {"AAA": box(0, 0, 1, 1), "BBB": box(1, 0, 2, 1)}
        cut = Polygon([(1, 0), (2, 0), (2, 1), (1.1, 1)])

        self.assertEqual(coverage.coverage_conflicts(old, {"BBB": cut}), {"BBB"})

    def test_separated_candidates_are_compared_at_their_previous_shared_border(self):
        old = {"AAA": box(0, 0, 1, 1), "BBB": box(1, 0, 2, 1)}
        generated = {"AAA": box(-0.01, 0, 1, 1), "BBB": box(1.05, 0, 2, 1)}

        self.assertEqual(coverage.coverage_conflicts(old, generated), {"AAA", "BBB"})

    def test_a_relocated_shared_line_does_not_uncover_land(self):
        old = {"AAA": box(0, 0, 1, 1), "BBB": box(1, 0, 2, 1)}
        generated = {"AAA": box(0, 0, 1.05, 1), "BBB": box(1.05, 0, 2, 1)}

        self.assertEqual(coverage.coverage_conflicts(old, generated), set())

    def test_existing_division_is_kept_when_the_exterior_changes(self):
        revised_exterior = box(0, -0.2, 2, 1.2)
        fixed_division = box(1, -1, 3, 2)

        owner, member = coverage.split_at_approved_mask(revised_exterior, fixed_division)

        self.assertTrue(owner.intersection(member).equals(LineString([(1, -0.2), (1, 1.2)])))
        self.assertTrue(owner.union(member).equals(revised_exterior))

    def test_clipping_a_locked_border_does_not_emit_line_only_fragments(self):
        original = box(0, 0, 1, 1)
        proposal = box(1, 0, 2, 1)
        lock = box(1, 0, 1.5, 1)

        retained_area = coverage.use_locked_boundary(original, proposal, lock)

        self.assertEqual(retained_area.geom_type, "Polygon")
        self.assertTrue(retained_area.equals(box(1.5, 0, 2, 1)))

if __name__ == "__main__":
    unittest.main()
