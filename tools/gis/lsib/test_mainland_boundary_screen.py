import unittest
from shapely.geometry import Polygon, mapping, shape, LineString
from mainland_boundary_screen import apply_once, split_protected

a=[(0,0),(1,0),(1,.5),(1,1),(0,1),(0,0)]
b=[(1,0),(2,0),(2,1),(1,1),(1,.5),(1,0)]
old=[(1,0),(1,.5),(1,1)]
new=[(1,0),(1.1,.5),(1,1)]
countries={i: {'geometry': mapping(Polygon(r))} for i,r in (('A',a),('B',b))}

class MainlandBoundaryTest(unittest.TestCase):
    def test_shared_edge_one_curve_in_two_opposite_directions(self):
        result=apply_once(countries,['A','B'],old,new)
        ga,gb=[shape(result[k]) for k in ('A','B')]
        self.assertEqual(ga.intersection(gb).area,0)
        self.assertTrue(ga.boundary.intersection(gb.boundary).equals(LineString(new)))

    def test_coast_only_cannot_take_a_shared_edge(self):
        with self.assertRaises(ValueError):
            apply_once(countries,['A'],old,new)

    def test_locked_junction_cannot_be_deleted(self):
        self.assertEqual(split_protected(old,[(1,.5)]), [old[:2],old[1:]])
        with self.assertRaises(ValueError):
            split_protected(old,[(1,.4)])

if __name__=='__main__':
    unittest.main()
