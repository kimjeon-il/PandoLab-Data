import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pyproj import Transformer
from shapely.geometry import Polygon, MultiPolygon

common = Path(__file__).resolve().parents[3] / 'tools/gis/borders/common'
sys.path[:0] = [str(common), str(common / 'workbench')]
import float32_geometry as precision
import editing
from shapely.geometry import mapping, shape


class Float32GeometryTests(unittest.TestCase):
    def setUp(self):
        self.reader = SimpleNamespace(proj=Transformer.from_crs(4326, 8857, always_xy=True), U=2645.8333333333335)

    def test_exact_path_replaced_in_both_directions(self):
        a, b, c = (0, 0), (1, 0), (2, 0)
        left = Polygon([a, b, c, (2, 2), (0, 2)])
        right = Polygon([c, b, a, (0, -2), (2, -2)])
        for original in [left, right]:
            replacement = precision.replace_paths(original, [((a, b, c), (a, c))])
            self.assertTrue(replacement.equals(original))
            self.assertNotIn(b, replacement.exterior.coords)

    def test_two_paths_meet_at_one_anchor(self):
        a,b,c,d,e=(0,0),(1,0),(2,0),(3,0),(4,0)
        p=Polygon([a,b,c,d,e,(4,2),(0,2)])
        repaired=precision.replace_paths(p,[((a,b,c),(a,c)),((c,d,e),(c,e))])
        self.assertTrue(repaired.equals(p))
        self.assertNotIn(b,repaired.exterior.coords)
        self.assertNotIn(d,repaired.exterior.coords)
        self.assertIn(c,repaired.exterior.coords)

    def test_healthy_geometry_unchanged(self):
        polygon = Polygon([(10, 30), (10.1, 30), (10.1, 30.1), (10, 30.1)])
        result, replacements, error = precision.repair_paths(self.reader, polygon)
        self.assertTrue(result.equals_exact(polygon, 0))
        self.assertEqual(replacements, [])
        self.assertIsNone(error)

    def test_collinear_backtrack_repairs_projected_crossing(self):
        a=(14.696020583620793,45.52709213675415)
        b=(14.695701249226326,45.52770114309541)
        c=(14.69312744485538,45.52810303198678)
        d=(14.695882717364816,45.52767280759726)
        polygon=Polygon([a,b,c,d,(14.698530896962192,45.528258096125874),(14.71,45.528),(14.71,45.52),(14.70,45.52)])
        self.assertTrue(polygon.is_valid)
        self.assertIsNotNone(precision.issue(self.reader,polygon))
        repaired,paths,error=precision.repair_paths(self.reader,polygon)
        self.assertIsNone(error)
        self.assertTrue(paths)
        self.assertLess(repaired.symmetric_difference(polygon).area,1e-12)
        self.assertNotIn(c,repaired.exterior.coords)

    def test_numeric_retrace_width_limit(self):
        old=((54.30799227630405,40.675507172034735),(54.40357497916166,40.67365100040467),(54.403574999857504,40.67365099078643),(54.30799228145893,40.67550716544031))
        self.assertTrue(precision.retraced(old))
        self.assertGreater(precision.allowed_delta(old),Polygon(old).area)
        actual_strip=((54.3,40.67),(54.4,40.67),(54.4,40.671),(54.3,40.671))
        self.assertFalse(precision.retraced(actual_strip))
        self.assertEqual(precision.allowed_delta(actual_strip),1e-12)

    def test_draft_repair_checks_shared_scope(self):
        a=(14.696020583620793,45.52709213675415)
        b=(14.695701249226326,45.52770114309541)
        c=(14.69312744485538,45.52810303198678)
        d=(14.695882717364816,45.52767280759726)
        polygon=Polygon([a,b,c,d,(14.698530896962192,45.528258096125874),(14.71,45.528),(14.71,45.52),(14.70,45.52)])
        draft=lambda: dict(shapes={'a':mapping(polygon)},selected=[{'hash':'a','id':'A'}])
        self.reader.original=lambda _:polygon
        with patch.object(editing,'nearby',return_value={'a'}):
            result=editing.prepare_precision(self.reader,[],draft())
            self.assertEqual(result['precision']['repaired'],1)
            self.assertEqual(result['precision']['issues'],[])
            self.assertNotIn(c,shape(result['shapes']['a']).exterior.coords)
        with patch.object(editing,'nearby',return_value={'a','peer'}):
            result=editing.prepare_precision(self.reader,[],draft())
            self.assertEqual(result['precision']['repaired'],0)
            self.assertEqual(len(result['precision']['issues']),1)
            self.assertIn(c,shape(result['shapes']['a']).exterior.coords)

    def test_real_narrow_territory_not_deleted(self):
        polygon = Polygon([(48, 41), (48.00000001, 41), (48.00000001, 42), (48, 42)])
        result, replacements, error = precision.repair_paths(self.reader, polygon)
        self.assertTrue(result.equals_exact(polygon, 0))
        self.assertEqual(replacements, [])
        self.assertIsNotNone(error)
        self.assertIsNotNone(error['position'])

    def test_collapsed_component_repair_preserves_other_polygons(self):
        # Two serialized versions of the same vertex form a near-zero-area
        # triangle that collapses to a line at the display precision.
        spur = Polygon([(26.357299472572883, 48.50979883685926),
                        (26.35729947257287, 48.50979883685926),
                        (26.352044087112215, 48.510149009299916)])
        mainland = Polygon([(20, 50), (21, 50), (21, 51), (20, 51)])
        narrow = Polygon([(48, 41), (48.00000001, 41), (48.00000001, 42), (48, 42)])
        original = MultiPolygon([mainland, spur, narrow])
        self.assertTrue(original.is_valid)
        self.assertEqual(precision.collapsed_components(self.reader, original), [spur])
        repaired = precision.remove_collapsed_component(self.reader, original, spur)
        self.assertTrue(repaired.equals_exact(MultiPolygon([mainland, narrow]), 0))
        with self.assertRaises(ValueError):
            precision.remove_collapsed_component(self.reader, original, narrow)

    def test_collapsed_internal_ring_preserves_real_hole_and_outer_boundary(self):
        outer=[(90,35),(95,35),(95,41),(90,41)]
        ring=[(91,36),(91.25,36),(91.25,36+1e-13),(91,36+1e-13)]
        lake=[(92,38),(93,38),(93,39),(92,39)]
        original=Polygon(outer,[ring,lake])
        self.assertTrue(original.is_valid)
        self.assertEqual(precision.collapsed_components(self.reader,original),[Polygon(ring)])
        repaired=precision.remove_collapsed_component(self.reader,original,Polygon(ring))
        self.assertTrue(repaired.equals_exact(Polygon(outer,[lake]),0))
        self.assertIsNone(precision.issue(self.reader,repaired))

    def test_rounding_at_a_junction_is_not_a_second_arm(self):
        path=[(20,48),(20.04,48),(20.04-1e-14,48+1e-14),(20.04,49),(20,49)]
        self.assertEqual(list(precision.exterior_returns(Polygon(path))),[])
        folded=[(20.04,48),(20,48),(20,49),(19,49),(20,48)]
        self.assertIn(0,precision.return_vertices(folded))

    def test_projection_only_turn_does_not_authorize_source_removal(self):
        reader=SimpleNamespace(proj=Transformer.from_crs(4326,4326,always_xy=True),U=1)
        path=[(4,1),(5,1),(4,1+1e-8),(4,4),(0,4),(0,0),(4,0)]
        polygon=Polygon(path)
        hits=list(precision.return_candidates(reader,polygon))
        self.assertEqual([kind for _,kind,_ in hits],['projection'])
        self.assertFalse(precision.collapsed_components(reader,polygon))

    def test_numeric_exterior_return_preserves_neighboring_vertices(self):
        a=(114.14162063508454,40.71794485130662)
        b=(114.21878489980341,40.71737322889156)
        c=(114.13426541241897,40.717999337799284)
        outer=[a,b,c,(114.13,40.5),(114.3,40.5)]
        original=Polygon(outer)
        self.assertTrue(original.is_valid)
        piece=Polygon([a,b,c])
        self.assertIn(piece,precision.collapsed_components(self.reader,original))
        after=precision.remove_collapsed_component(self.reader,original,piece)
        self.assertTrue(after.equals_exact(Polygon([a,c,*outer[3:]]),0))

    def test_scoped_edit_reports_but_preserves_distant_existing_error(self):
        from shapely.geometry import LineString
        spur=Polygon([(26.357299472572883,48.50979883685926),
                      (26.35729947257287,48.50979883685926),
                      (26.352044087112215,48.510149009299916)])
        old=MultiPolygon([Polygon([(0,0),(1,0),(1,1),(0,1)]),spur])
        new=MultiPolygon([Polygon([(0,0),(1,0),(1.1,.5),(1,1),(0,1)]),spur])
        self.reader.original=lambda _:old
        draft=dict(shapes={'a':mapping(new)},selected=[{'hash':'a','id':'A'}],
                   precisionScope=LineString([(1,0),(1.1,.5),(1,1)]))
        result=editing.prepare_precision(self.reader,[],draft)
        self.assertEqual(result['precision']['issues'],[])
        self.assertEqual(len(result['precision']['preexisting']),1)
        self.assertTrue(shape(result['shapes']['a']).equals_exact(new,0))


if __name__ == '__main__':
    unittest.main()




