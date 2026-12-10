import unittest
from shapely.geometry import Point, Polygon, MultiPolygon
from whole_island_screen import choose_part, check_identity, replace_part

A=Polygon([(0,0),(1,0),(1,1),(0,1)])
B=Polygon([(2,0),(3,0),(3,1),(2,1)])

class WholeIslandTest(unittest.TestCase):
    def test_only_interior_probe_selects_an_island(self):
        self.assertEqual(choose_part(MultiPolygon([A,B]),Point(2.5,.5))[0],1)
        for p in (Point(.5,0),Point(8,8)):
            with self.assertRaises(ValueError):
                choose_part(MultiPolygon([A,B]),p)

    def test_source_identity_requires_overlap(self):
        with self.assertRaises(ValueError):
            check_identity(A,B,.8)
        self.assertEqual(check_identity(A,A,.8),1)

    def test_other_polygon_stays_byte_for_byte_equivalent_in_coordinates(self):
        a=[[[0,0],[1,0],[1,1],[0,1],[0,0]]]
        b=[[[2,0],[3,0],[3,1],[2,1],[2,0]]]
        doc=dict(type='MultiPolygon',coordinates=[a,b])
        fit=Polygon([(2.01,0),(3,0),(3,1),(2,1)])
        result=replace_part(doc,1,fit)
        self.assertEqual(result['coordinates'][0],a)
        self.assertEqual(doc['coordinates'][1],b)
        with self.assertRaises(ValueError):
            replace_part(doc,1,A)

if __name__=='__main__':
    unittest.main()
