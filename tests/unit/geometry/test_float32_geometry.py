import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pyproj import Transformer
from shapely.geometry import Polygon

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


if __name__ == '__main__':
    unittest.main()




