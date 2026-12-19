import unittest
from shapely import hausdorff_distance
from shapely.geometry import LineString, Polygon, box, mapping, shape
from display_coast_screen import _simplify_joint_spans, fit_screen_arc, screen_coordinates, normalize_screen_profile, prepare_coast_coverage

PLAN = dict(metresPerCssPixel=100, smoothingPx=[.22, .12], maxSourceOffsetM=120, chordErrorPx=.45)

class CoastScreenTest(unittest.TestCase):
    def test_dateline_closure_is_never_fitted_or_densified(self):
        from display_coast_screen import freeze_path, TO_SCREEN_M, require_unbroken_coast
        for x in (-180., 180.):
            path = [(x, 65.), (x, 69.)]
            with self.assertRaisesRegex(ValueError, "date-line"):
                require_unbroken_coast(path)
            require_unbroken_coast([(x * .999, 65.), path[0]])
            screen = [TO_SCREEN_M.transform(*p) for p in path]
            self.assertEqual(freeze_path(screen, anchors=path), path)
            self.assertEqual([p[0] for p in freeze_path(screen)], [x, x])


    def test_rejected_joint_span_does_not_cancel_other_spans_or_get_rounded(self):
        low = [(i/10, .065 if i%2 else 0.) for i in range(81)]
        high = [(i/10, 3. + (.065 if i%2 else 0.)) for i in reversed(range(81))]
        baseline=Polygon(low+high)
        zone=box(5.4,-.01,6.0,.20)
        shore=baseline.boundary.intersection(zone)
        def validate(g):
            if not g.is_valid or not g.boundary.intersection(zone).equals(shore):
                return "protected by final validation"
        result,_,_,_,counts,_ = _simplify_joint_spans(baseline,box(-2,-2,-1,-1),validate)
        self.assertGreater(counts["rejectedSpans"],0)
        self.assertGreater(counts["acceptedSpans"],0)
        self.assertLess(len(result.exterior.coords),len(baseline.exterior.coords))
        self.assertIsNone(validate(result))

    def test_joint_coast_reduces_only_unprotected_spans(self):
        bottom = [(i/10, .06 if i%2 else 0.) for i in range(81)]
        top = [(i/10, 4. + (.06 if i%2 else 0.)) for i in reversed(range(81))]
        land = Polygon(bottom + top)
        patch = box(3.2,-.1,4.8,.25)
        case = dict(coordinateSpace="EPSG:8857-css-px",scaleDenominator=10000000,
                    geometry=mapping(land),frame=[-1,-1,9,5],protectedAreas=[mapping(patch)],
                    sharedBorder=dict(coordinates=[[4,0],[4,4]],
                                      owners=[dict(id="left",probe=[1,2]),dict(id="right",probe=[7,2])],
                                      coastContactEvidence="synthetic"))
        geom, receipt = prepare_coast_coverage(case)
        result = shape(geom)
        self.assertEqual(receipt["simplifier"],"protected-spans")
        self.assertLess(receipt["storedVertices"],receipt["sourceVertices"])
        self.assertTrue(result.boundary.intersection(patch).equals(land.boundary.intersection(patch)))
        self.assertEqual(receipt["sharedBorder"]["coordinates"],[[4,0],[4,4]])

    def test_coast_and_border_share_two_fixed_vertices_and_close_both_owners(self):
        land = Polygon([(0,0),(2,0),(4,0),(4,3),(2,3),(0,3),(0,0)])
        case = dict(coordinateSpace="EPSG:8857-css-px",scaleDenominator=10000000,
                    geometry=mapping(land),frame=[-1,-1,5,4],
                    sharedBorder=dict(coordinates=[[2,0],[2.1,1.4],[2,3]],
                                      owners=[dict(id="west",probe=[1,1]),dict(id="east",probe=[3,1])],
                                      coastContactEvidence="synthetic source pair"))
        geom, receipt = prepare_coast_coverage(case)
        seam = receipt["sharedBorder"]
        self.assertEqual(seam["coordinates"], case["sharedBorder"]["coordinates"])
        west, east = [shape(x["geometry"]) for x in seam["owners"]]
        self.assertTrue(west.union(east).equals(shape(geom)))
        self.assertEqual(west.intersection(east).area, 0)
        case["sharedBorder"]["coordinates"][-1] = [2,2.9]
        with self.assertRaisesRegex(ValueError,"source coast"):
            prepare_coast_coverage(case)

        # Endpoints are correct, but the border touches an interior water ring.
        case["geometry"] = mapping(Polygon(land.exterior.coords,[
            [(2.1,1.4),(2.4,1.25),(2.4,1.55),(2.1,1.4)]
        ]))
        case["sharedBorder"]["coordinates"][-1] = [2,3]
        with self.assertRaisesRegex(ValueError,"exactly the two"):
            prepare_coast_coverage(case)

    def test_point_preserving_screen_transform(self):
        raw = [(3000,1900), (3002,1903), (3050,1900)]
        p = screen_coordinates(raw, 100, origin=raw[0])
        self.assertEqual(len(p), len(raw))
        self.assertAlmostEqual(p[1,0],.02)
        self.assertAlmostEqual(p[1,1],.03)

    def test_curve_uses_full_source_and_stays_inside_geographic_limit(self):
        raw = [(0,0),(300,30),(330,55),(360,27),(700,100),(1000,90),(1500,200)]
        result = fit_screen_arc(raw, raw[0], raw[-1], .22, PLAN)
        self.assertEqual(result[0],raw[0])
        self.assertEqual(result[-1],raw[-1])
        self.assertLessEqual(hausdorff_distance(LineString(raw),LineString(result),densify=.25),120)

    def test_periodic_outline_stays_valid(self):
        raw = [(0,0),(1000,0),(1100,500),(1000,1000),(0,1000),(-120,500),(0,0)]
        p = fit_screen_arc(raw, raw[0], raw[-1], .22, PLAN)
        self.assertEqual(p[0],p[-1])
        self.assertTrue(Polygon(p).is_valid)

    def test_rejects_unsupported_or_incomplete_profile(self):
        with self.assertRaises(ValueError):
            normalize_screen_profile({'metresPerCssPixel': 100})
        with self.assertRaises(ValueError):
            normalize_screen_profile(dict(PLAN,smoothingPx=[False]))

if __name__=='__main__':
    unittest.main()
