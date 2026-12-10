import unittest
from shapely import hausdorff_distance
from shapely.geometry import LineString, Polygon
from display_coast_screen import fit_screen_arc, screen_coordinates, normalize_screen_profile

PLAN = dict(metresPerCssPixel=100, smoothingPx=[.22, .12], maxSourceOffsetM=120, chordErrorPx=.45)

class CoastScreenTest(unittest.TestCase):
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
