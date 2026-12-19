import unittest
from unittest.mock import patch
from shapely.geometry import Polygon
from display_coast_screen import fit_screen_arc, metres_per_css_pixel
from _coast_component import fit_island, TRIAL
from _boundary_reach import fit_reach
from test_mainland_boundary_screen import countries, old

class ScreenSaveTest(unittest.TestCase):
    def test_nominal_scale_uses_css_inches_not_trial_pixel_size(self):
        self.assertAlmostEqual(metres_per_css_pixel(),2645.8333333333335)
        with self.assertRaises(ValueError):
            metres_per_css_pixel(5000000)

    def test_screen_output_is_not_rejected_by_source_offset(self):
        raw=[(0,0),(100,0),(140,45),(180,0),(400,0),(600,0)]
        p=dict(metresPerCssPixel=100,smoothingPx=[.55],maxSourceOffsetM=.01,chordErrorPx=.25)
        result=fit_screen_arc(raw,raw[0],raw[-1],.55,p,enforce_source_offset=False)
        self.assertEqual((result[0],result[-1]),(raw[0],raw[-1]))

    def test_island_saves_one_fit_despite_count_and_area_limits(self):
        source=Polygon([(0,0),(1000,0),(1000,1000),(0,1000)])
        candidate=[(0,0),(850,10),(900,500),(850,750),(0,750),(0,0)]
        p={**TRIAL,"maxVertices":3,"maxSourceOffsetM":.01,"maxAreaChangeFraction":.001}
        with patch("_coast_component.fit_screen_arc",return_value=candidate) as fit:
            result, receipt=fit_island(source,p)
        self.assertEqual(result,Polygon(candidate))
        self.assertEqual(fit.call_count,1)
        self.assertEqual(receipt["metresPerCssPixel"],p["metresPerCssPixel"])

    def test_shared_output_is_saved_despite_count_and_offset_limits(self):
        case=dict(before=old,reference=[(1,0),(1.01,.5),(1,1)],countries=countries,owners=["A","B"],
                  source=dict(edition="test",refs=["https://example.com"]),
                  profile=dict(metresPerCssPixel=200,smoothingPx=[.5],chordErrorPx=.25,
                  maxVertices=2,maxSourceOffsetM=.01,maxAnchorOffsetM=100,maxMatchOffsetM=3000))
        with patch("_boundary_reach.fit_screen_arc",return_value=[(0,0),(500,55597.5),(0,111195)]) as fit:
            result, receipt, _=fit_reach(case)
        self.assertEqual(set(result["primary"]["geometries"]),{"A","B"})
        self.assertEqual(receipt["metresPerCssPixel"],metres_per_css_pixel())
        self.assertEqual(receipt["simplifiedPx"],.18)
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
        with patch("_coast_component.fit_screen_arc",side_effect=ValueError("Self-crossing")):
            result, info=fit_island(source,TRIAL)
        self.assertTrue(result.is_valid)
        self.assertEqual(info["representation"],"visible-outline")

class FixedCoverageTest(unittest.TestCase):
    def test_historical_water_checks_connected_line_in_the_same_projection(self):
        from display_coast_screen import verify_water_candidate
        from copy import deepcopy
        ring=[[50,40],[50.01,40],[50.01,40.01],[50,40.01],[50,40]]
        source={"water":{"type":"MultiPolygon","coordinates":[[ring]]},
                "network":{"features":[{"geometry":{"type":"LineString","coordinates":ring[:3]}}]}}
        candidate=deepcopy(source)
        candidate["network"]["features"][0]["geometry"]["coordinates"][1]=[50.009,40]
        self.assertEqual(verify_water_candidate(source,candidate)["scaleDenominator"],10000000)
        candidate["network"]["features"][0]["geometry"]["coordinates"][1]=[50.04,40]
        with self.assertRaisesRegex(ValueError,"source corridor"):
            verify_water_candidate(source,candidate)

    def fixture(self, **kw):
        from shapely.geometry import MultiPolygon, box, mapping
        big=box(1,1,7,7)
        tiny=box(8,1,8.2,1.3)
        long=box(8,3,8.8,3.10)
        return dict(coordinateSpace="EPSG:8857-css-px",scaleDenominator=10000000,
            geometry=mapping(MultiPolygon([big,tiny,long])),frame=[0,0,10,10],**kw)

    def test_drop_only_small_in_both_dimensions_and_preserve_protected_island(self):
        from display_coast_screen import prepare_coast_coverage
        from shapely.geometry import box, mapping, shape, Point
        out,stats=prepare_coast_coverage(self.fixture())
        self.assertEqual(stats['omittedIslands'],1)
        self.assertFalse(shape(out).covers(Point(8.1,1.1)))
        self.assertTrue(shape(out).covers(Point(8.4,3.05)))
        out,stats=prepare_coast_coverage(self.fixture(protectedAreas=[mapping(box(7.9,.9,8.3,1.4))]))
        self.assertEqual(stats['omittedIslands'],0)
        self.assertTrue(shape(out).covers(Point(8.1,1.1)))

    def test_rounded_turn_with_adaptive_coordinate_export(self):
        from display_coast_screen import prepare_coast_coverage
        _,rec=prepare_coast_coverage(self.fixture())
        self.assertGreater(rec['roundedCorners'],0)
        self.assertGreater(rec['storedVertices'],rec['curveAnchorVertices'])
        self.assertLessEqual(rec['sourceOffsetCssPx'],.30)

    def test_rejects_corridor_that_never_existed_in_source(self):
        from display_coast_screen import prepare_coast_coverage
        from shapely.geometry import box,mapping
        case=self.fixture(connections=[dict(kind="water",corridor=mapping(box(.25,3,7.9,3.4)),
                                            points=[[.5,3.2],[7.5,3.2]])])
        with self.assertRaisesRegex(ValueError,"Source constraint"):
            prepare_coast_coverage(case)

    def test_unified_manifest_executes_coverage_and_rechecks_saved_outputs(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from world_boundary_batch import prepare,run
        with TemporaryDirectory() as folder:
            f=Path(folder); c=f/"coast.json"; c.write_text(json.dumps(self.fixture()))
            manifest=f/"batch.json"
            manifest.write_text(json.dumps({"schemaVersion":1,"tasks":[dict(id="test-coast",coastCase=c.name)]}))
            job=prepare(manifest)[0]
            self.assertEqual(job[2][:3],["world_boundary_batch.py","--_worker","coverage"])
            result=run(job,f)
            self.assertEqual(result["status"],"review-only")
            from display_coast_screen import TO_SCREEN_M
            saved=json.loads((f/"test-coast"/"candidate.geojson").read_text())
            from xml.etree import ElementTree
            svg=ElementTree.parse(f/"test-coast"/"display.svg").getroot()
            self.assertEqual(svg.get("data-scale"),"10000000")
            paths=[]
            for subpath in svg[0].get("d").split("M")[1:]:
                xy=[tuple(map(float,p.split(","))) for p in subpath.strip().removesuffix(" Z").split(" L")]
                paths.append([(x,-y) for x,y in xy])
            self.assertEqual(saved["properties"]["coordinateSpace"],"EPSG:4326")
            from shapely.geometry import shape
            from shapely.ops import transform
            from shapely.affinity import scale
            from display_coast_screen import prepare_coast_coverage
            screen=scale(transform(TO_SCREEN_M.transform,shape(saved["geometry"])),
                         1/metres_per_css_pixel(),1/metres_per_css_pixel(),origin=(0,0))
            self.assertLess(screen.hausdorff_distance(shape(prepare_coast_coverage(self.fixture())[0])),.03)
            from shapely.geometry import MultiLineString
            self.assertLess(screen.boundary.hausdorff_distance(MultiLineString(paths)),.03)
            self.assertTrue(run(job,f)["reused"])

    def test_crop_must_be_declared_when_source_touches_frame(self):
        from display_coast_screen import prepare_coast_coverage
        from shapely.geometry import mapping,box
        case=self.fixture()
        case["geometry"]=mapping(box(0,0,6,10))
        with self.assertRaisesRegex(ValueError,"whole rings"):
            prepare_coast_coverage(case)
        case["reviewCrop"]=True
        self.assertTrue(prepare_coast_coverage(case)[1]["reviewCrop"])

    def test_keeps_water_connection_through_the_given_corridor(self):
        from display_coast_screen import prepare_coast_coverage
        from shapely.geometry import MultiPolygon, box, mapping
        case=self.fixture(connections=[dict(kind="water",corridor=mapping(box(3.91,0,4.09,10)),
                                          points=[[4,1],[4,9]])])
        case["geometry"]=mapping(MultiPolygon([box(1,1,3.96,9),box(4.04,1,9,9)]))
        _,rec=prepare_coast_coverage(case)
        self.assertEqual(rec["testedCorridors"],1)
        self.assertFalse(rec["heldStages"])

    def test_changed_historical_and_modern_reaches_use_the_same_fixed_profile(self):
        from datetime import date
        from _boundary_reach import fit_reach
        base=dict(before=old,reference=[(1,0),(1.0009,.25),(.9991,.5),(1.0007,.75),(1,1)],
                  countries=countries,owners=["A","B"],source=dict(edition="A",refs=["https://example.com"]),
                  profile=dict(maxAnchorOffsetM=10,maxMatchOffsetM=3000,smoothingPx=[1]))
        _, modern,_=fit_reach(base)
        dated={**base,"historicalPeriod":{"validFrom":"1910-01-01","validTo":"1911-01-01"},
               "source":{"edition":"Dated", "refs":["https://example.org/a","https://example.net/b"],
                         "validFrom":"1909-01-01","validTo":"1912-01-01","originalMapScale":50000},
               "profile":{**base["profile"],"smoothingPx":[3],"chordErrorPx":1}}
        _, historical,_=fit_reach(dated)
        self.assertEqual(modern["profile"],historical["profile"])
        self.assertEqual(modern["newReach"],historical["newReach"])
        self.assertEqual(historical["simplifiedPx"],.18)

    def test_future_history_reuses_the_pinned_exact_modern_line(self):
        from _boundary_reach import fit_reach
        base=dict(before=old,reference=[(1,0),(1.001,.5),(1,1)],countries=countries,owners=["A","B"],
                  source=dict(edition="A",refs=["https://example.com"]),
                  profile=dict(maxAnchorOffsetM=10,maxMatchOffsetM=3000))
        _, modern,_=fit_reach(base)
        dated={**base,"historicalPeriod":{"validFrom":"1901-01-01","validTo":"1902-01-01"}}
        with patch("_boundary_reach.fit_screen_arc",side_effect=AssertionError("must not refit")):
            _, inherited,_=fit_reach(dated,modern)
        self.assertTrue(inherited["reusedModern"])
        self.assertEqual(inherited["newReach"],modern["newReach"])
        with self.assertRaisesRegex(ValueError,"exactly match"):
            fit_reach({**dated,"before":[(1,0),(1.00001,.5),(1,1)]},modern)

    def test_dated_coast_and_current_coast_use_the_same_profile(self):
        from display_coast_screen import prepare_coast_coverage
        primary=self.fixture()
        g1,q1=prepare_coast_coverage(primary)
        dating=dict(historicalPeriod={"validFrom":"1910-01-01","validTo":"1911-01-01"},
                    source=dict(edition="Dated",refs=["https://example.org/a","https://example.net/b"],
                                validFrom="1909-01-01",validTo="1912-01-01",originalMapScale=99999))
        g2,q2=prepare_coast_coverage({**primary,**dating})
        self.assertEqual(g1,g2)
        self.assertEqual(q1["profile"],q2["profile"])
        self.assertEqual(q2["historicalPeriod"],dating["historicalPeriod"])
