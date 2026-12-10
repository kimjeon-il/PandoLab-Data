import unittest
from unittest.mock import patch
from shapely.geometry import Polygon
from display_coast_screen import fit_screen_arc, metres_per_css_pixel
from whole_island_screen import fit_island, TRIAL
from mainland_boundary_screen import fit_reach
from test_mainland_boundary_screen import countries, old

class ScreenSaveTest(unittest.TestCase):
    def test_nominal_scale_uses_css_inches_not_trial_pixel_size(self):
        self.assertAlmostEqual(metres_per_css_pixel(),2645.8333333333335)

    def test_screen_output_is_not_rejected_by_source_offset(self):
        raw=[(0,0),(100,0),(140,45),(180,0),(400,0),(600,0)]
        p=dict(metresPerCssPixel=100,smoothingPx=[.55],maxSourceOffsetM=.01,chordErrorPx=.25)
        result=fit_screen_arc(raw,raw[0],raw[-1],.55,p,enforce_source_offset=False)
        self.assertEqual((result[0],result[-1]),(raw[0],raw[-1]))

    def test_island_saves_one_fit_despite_count_and_area_limits(self):
        source=Polygon([(0,0),(1000,0),(1000,1000),(0,1000)])
        candidate=[(0,0),(850,10),(900,500),(850,750),(0,750),(0,0)]
        p={**TRIAL,"maxVertices":3,"maxSourceOffsetM":.01,"maxAreaChangeFraction":.001}
        with patch("whole_island_screen.fit_screen_arc",return_value=candidate) as fit:
            result, receipt=fit_island(source,p)
        self.assertEqual(result,Polygon(candidate))
        self.assertEqual(fit.call_count,1)
        self.assertEqual(receipt["metresPerCssPixel"],p["metresPerCssPixel"])

    def test_shared_output_is_saved_despite_count_and_offset_limits(self):
        case=dict(before=old,reference=[(1,0),(1.01,.5),(1,1)],countries=countries,owners=["A","B"],
                  source=dict(edition="test",refs=["https://example.com"]),
                  profile=dict(metresPerCssPixel=200,smoothingPx=[.5],chordErrorPx=.25,
                  maxVertices=2,maxSourceOffsetM=.01,maxAnchorOffsetM=100,maxMatchOffsetM=3000))
        with patch("mainland_boundary_screen.fit_screen_arc",return_value=[(0,0),(500,55597.5),(0,111195)]) as fit:
            result, receipt, _=fit_reach(case)
        self.assertEqual(set(result["primary"]["geometries"]),{"A","B"})
        self.assertEqual(receipt["metresPerCssPixel"],200)
        self.assertEqual(fit.call_count,1)

    def test_batch_does_not_silently_use_the_legacy_edition_builder(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from world_boundary_batch import prepare
        with TemporaryDirectory() as folder:
            p=Path(folder)/"batch.json"
            p.write_text(json.dumps({"schemaVersion":1,"tasks":[{"id":"old-builder","kind":"modern"}]}))
            with self.assertRaisesRegex(ValueError,"diagnosticOnly"):
                prepare(p)

    def test_one_entry_point_rejects_ambiguous_screen_input(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from world_boundary_batch import prepare
        with TemporaryDirectory() as folder:
            p=Path(folder)/"batch.json"
            p.write_text(json.dumps({"schemaVersion":1,"tasks":[{"id":"ambiguous",
                    "case":"reach.json","viewer":"island.json","gpkg":"source.gpkg","point":[0,0]}]}))
            with self.assertRaisesRegex(ValueError,"exactly one input form"):
                prepare(p)

    def test_trace_fills_subpixel_notch_but_keeps_large_bay(self):
        from shapely.geometry import Point
        from display_coast_screen import trace_visible_outline
        polygon=Polygon([(0,0),(12,0),(12,8),(8,8),(8,5),(6,5),(6,8),(3.15,8),
                         (3.15,7.8),(2.85,7.8),(2.85,8),(0,8)])
        traced=trace_visible_outline(polygon,1)
        self.assertTrue(traced.covers(Point(3,7.86)))
        self.assertFalse(traced.covers(Point(7,7)))
        self.assertTrue(traced.is_valid)

    def test_keep_traced_outline_when_spline_crosses(self):
        source=Polygon([(0,0),(10000,0),(10000,10000),(0,10000)])
        with patch("whole_island_screen.fit_screen_arc",side_effect=ValueError("Self-crossing")):
            result, info=fit_island(source,TRIAL)
        self.assertTrue(result.is_valid)
        self.assertEqual(info["representation"],"visible-outline")
