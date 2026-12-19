import importlib.util
from pathlib import Path
import unittest

import numpy as np
from shapely.geometry import LineString


source = Path(__file__).resolve().parents[3] / "tools/gis/lsib/lsib-ne-alignment.py"
spec = importlib.util.spec_from_file_location("ne_alignment", source)
alignment = importlib.util.module_from_spec(spec)
spec.loader.exec_module(alignment)


class NeAlignmentTest(unittest.TestCase):
    def test_index_finds_nearest_interiors_and_continuous_measures(self):
        path = alignment.IndexedBoundary(LineString([(0, 0), (3000, 0), (3000, 4000)]))

        stations, gaps = path.project(np.array([[1500, 50], [3050, 1200], [3040, 4040]]))

        np.testing.assert_allclose(stations, [1500, 4200, 7000])
        np.testing.assert_allclose(gaps, [50, 50, np.hypot(40, 40)])

    def test_continuous_fit_tapers_only_at_the_two_reviewed_endpoints(self):
        points = np.array([[0, 0], [1000, 0], [5000, 0], [9000, 0], [10000, 0]])
        reference = LineString([(0, 200), (10000, 200)])

        result = alignment.fit_continuous_arc(points, reference, smoothing_metres=1000, taper_metres=2000)

        np.testing.assert_array_equal(result[[0, -1]], points[[0, -1]])
        self.assertAlmostEqual(result[2, 1], 200)
        self.assertGreater(result[1, 1], 0)
        self.assertLess(result[1, 1], 200)
        self.assertAlmostEqual(result[1, 1], result[3, 1])

    def test_peak_fit_reduces_excess_in_both_directions_with_fixed_endpoints(self):
        coords = np.array([[0, 0], [4000, 0], [8000, 0], [12000, 0], [16000, 0]], dtype=float)
        reference = alignment.IndexedBoundary(LineString([(0, 0), (4000, 0), (8000, 1600), (12000, 0), (16000, 0)]))
        before = alignment.boundary_metrics(coords, reference)

        fitted, = alignment.peak_fit_proposals(coords, reference)[:1]
        moved, _ = fitted
        after = alignment.boundary_metrics(moved, reference)

        np.testing.assert_array_equal(moved[[0, -1]], coords[[0, -1]])
        self.assertTrue(alignment.keeps_outline(coords, moved))
        self.assertTrue(np.any(before[:, 1] > 1000))
        self.assertTrue(np.all(after[:, 1] <= 1000))

    def test_verified_path_uses_existing_vertex_budget_and_surveyed_endpoints(self):
        coords = np.array([[0, 0], [2500, 50], [5000, 0], [7500, 100], [10000, 0]], dtype=float)
        reference = alignment.IndexedBoundary(LineString([(0, 200), (5000, 1600), (10000, 50)]))
        endpoints = np.array([[0, 200], [10000, 0]], dtype=float)
        fit = alignment.fit_to_verified_path(coords, reference, endpoints)
        self.assertIsNotNone(fit)
        moved, metrics = fit
        self.assertEqual(len(moved), len(coords))
        np.testing.assert_array_equal(moved[[0, -1]], endpoints)
        self.assertTrue(np.all(metrics[:, 1] <= 1000))

    def test_review_reuses_one_reversed_route_past_a_shorter_nearby_arm(self):
        coords = np.column_stack([np.arange(0, 21000, 1000), np.zeros(21)])
        coast = LineString([(20000, 350), (0, 350)])
        arm = LineString([(6500, 70), (9500, 70)])
        paths = [alignment.IndexedBoundary(line) for line in (coast, arm)]

        sections = alignment.review_routes(coords, paths, max_offset=1000)

        self.assertEqual(len(sections), 1)
        section, = sections
        self.assertEqual(section["indices"], [0, 20])
        self.assertEqual(section["referenceComponent"], 0)
        self.assertEqual(section["sourceMeasureMetres"], [20000, 0])

    def test_review_keeps_parallel_routes_unconfirmed(self):
        coords = np.column_stack([np.arange(0, 21000, 1000), np.zeros(21)])
        lines = (LineString([(0, 250), (20000, 250)]), LineString([(0, -250), (20000, -250)]))
        paths = [alignment.IndexedBoundary(line) for line in lines]

        self.assertEqual(alignment.review_routes(coords, paths, max_offset=1000), [{"indices": [0, 20]}])

    def test_review_projects_local_survey_only_near_its_bounds(self):
        coords = np.column_stack([np.arange(0, 101000, 1000), np.zeros(101)])
        source = alignment.IndexedBoundary(LineString([(40000, 250), (60000, 250)]))
        project = source.project
        counts = []

        def record(probes):
            counts.append(len(probes))
            return project(probes)

        source.project = record
        sections = alignment.review_routes(coords, [source], max_offset=1000)

        self.assertEqual(sections, [
            {"indices": [0, 40]},
            {"indices": [40, 60], "referenceComponent": 0, "sourceMeasureMetres": [0, 20000]},
            {"indices": [60, 100]},
        ])
        self.assertLess(max(counts), 100000 / alignment.PROBE_SPACING)

    def test_review_rejects_a_reference_jump_across_an_unrelated_meander(self):
        coords = np.column_stack([np.arange(0, 25000, 1000), np.zeros(25)])
        diverted = LineString([(0, 250), (8000, 250), (8000, 15000), (16000, 15000), (16000, 250), (24000, 250)])
        sections = alignment.review_routes(coords, [alignment.IndexedBoundary(diverted)], max_offset=1000)

        self.assertTrue(any(s["indices"][0] < 12000 / 1000 < s["indices"][1] and "referenceComponent" not in s
                            for s in sections))
        self.assertTrue(any("referenceComponent" in s for s in sections))

    def test_same_source_component_cannot_be_reused_in_reverse_after_a_gap(self):
        rows = [
            {"indices": [0, 8], "referenceComponent": 0, "sourceMeasureMetres": [0, 8000]},
            {"indices": [8, 10]},
            {"indices": [10, 14], "referenceComponent": 0, "sourceMeasureMetres": [7900, 3500]},
            {"indices": [14, 22], "referenceComponent": 0, "sourceMeasureMetres": [9000, 17000]},
        ]

        result = alignment.ordered_component_sections(rows, np.arange(23) * 1000)

        self.assertEqual(result[0], rows[0])
        self.assertEqual(result[2], {"indices": [10, 14]})
        self.assertEqual(result[3], rows[3])


if __name__ == "__main__":
    unittest.main()
