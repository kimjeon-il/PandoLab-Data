import importlib.util
import math
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np
from shapely.geometry import LineString

owner = Path(__file__).resolve().parents[3] / 'tools/gis/lsib/display-boundary-spline.py'
spec = importlib.util.spec_from_file_location('display_boundary_spline', owner)
spline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spline)


class DisplayBoundarySplineTests(unittest.TestCase):
    def test_shoreline_replacement_cannot_flip_an_island_across_its_fixed_edge(self):
        a,b,c = [0,0],[2,0],[1,1]
        geometry = {'type':'Polygon','coordinates':[[a,b,c,a]]}
        with self.assertRaisesRegex(ValueError,'orientation'):
            spline.replace_geometry({'SYC':geometry},['SYC'],[b,c,a],[b,[1,-0.6],a])

    def test_south_sudan_display_id_uses_its_lsib_country_pair(self):
        self.assertEqual(spline.source_code('SDS'), 'SSD')
        self.assertEqual(spline.source_code('SDN'), 'SDN')

    def test_central_asia_and_cross_equator_south_asia_review(self):
        self.assertEqual(spline.source_code('KAS'), 'XSQ')
        mainland = {'type':'Polygon','coordinates':[[[66,48],[68,48],[67,49],[66,48]]]}
        self.assertEqual(spline.country_projection(mainland,'central-asia'),'EPSG:32642')
        atoll = {'type':'Polygon','coordinates':[[[73,-0.7],[73.2,-0.7],[73.1,-0.6],[73,-0.7]]]}
        self.assertEqual(spline.country_projection(atoll,'south-asia'),'EPSG:32743')
        self.assertEqual(spline.country_projection(atoll,'southeast-asia'),'EPSG:32743')
        self.assertEqual(spline.country_projection(mainland,'northeast-asia'),'EPSG:32642')

    def test_projected_parallel_passes_through_its_geographic_midpoint(self):
        line = LineString([(25,22),(30,22)])
        transform = spline.Transformer.from_crs(4326,32635,always_xy=True)
        midpoint = spline.Point(transform.transform(27.5,22))
        self.assertLess(spline.project_boundary(line, transform).distance(midpoint), 1)

    def test_land_fit_preserves_surveyed_straight_arms_and_corner(self):
        raw = [(0,0),(600,0),(1200,0),(1200,600),(1200,1200)]
        self.assertEqual(spline.fit_land_arc(raw,raw[0],raw[-1],135),[raw[0],raw[2],raw[-1]])

    def test_country_projection_uses_mainland_for_northern_utm(self):
        mainland = [[(29,24),(35,24),(35,31),(29,31),(29,24)]]
        island = [[(41,24),(42,24),(42,25),(41,24)]]
        geometry = {'type':'MultiPolygon','coordinates':[island,mainland]}
        self.assertEqual(spline.country_projection(geometry,'middle-east'),'EPSG:32636')
        western = {'type':'Polygon','coordinates':[[(-9,28),(-7,28),(-7,31),(-9,28)]]}
        self.assertEqual(spline.country_projection(western,'north-africa'),'EPSG:32629')
        cabo_verde = {'type':'Polygon','coordinates':[[(-25,16),(-24,16),(-24,17),(-25,16)]]}
        self.assertEqual(spline.country_projection(cabo_verde,'west-africa'),'EPSG:32626')
        lesotho = {'type':'Polygon','coordinates':[[(27,-30),(29,-30),(28,-29),(27,-30)]]}
        self.assertEqual(spline.country_projection(lesotho,'southern-africa'),'EPSG:32735')
        island = [[(55,-21),(56,-21),(55,-20),(55,-21)]]
        overseas = {'type':'MultiPolygon','coordinates':[mainland,island]}
        self.assertEqual(spline.country_projection(overseas,'east-africa',{'parts':[1]}),'EPSG:32740')
        self.assertEqual(spline.country_projection(geometry,'europe'),'EPSG:3035')

    def test_smooth_source_bend_survives_display_encoding(self):
        arc = [(400*math.cos(i*math.pi/60), 400*math.sin(i*math.pi/60)) for i in range(61)]
        fitted = spline.fit_arc(arc, arc[0], arc[-1], 45)
        self.assertEqual((fitted[0], fitted[-1]), (arc[0], arc[-1]))
        self.assertLess(spline.peak_turn_degrees(fitted), 30)
        straight = [(x, 0) for x in range(0, 2001, 100)]
        self.assertEqual(spline.fit_arc(straight, straight[0], straight[-1], 45), [straight[0], straight[-1]])

    def test_approximates_teeth_and_keeps_both_ends(self):
        raw = [(x, (220 if x % 200 == 0 else -220) + 500 * (1 - ((x - 1000) / 1000) ** 2))
               for x in range(0, 2001, 100)]
        fitted = spline.fit_arc(raw, raw[0], raw[-1], 190)
        self.assertEqual(fitted[0], raw[0])
        self.assertEqual(fitted[-1], raw[-1])
        self.assertLess(len(fitted), len(raw))
        self.assertLess(LineString(fitted).length, LineString(raw).length)

    def test_cubic_fitter_receives_generalized_source_stations(self):
        raw = [(0, 0), *[(x, 70 if x % 200 else -70) for x in range(100, 1000, 100)], (1000, 0)]
        with patch.object(spline, 'make_splprep', wraps=spline.make_splprep) as fit:
            result = spline.fit_arc(raw, raw[0], raw[-1], 45)
        np.testing.assert_allclose(fit.call_args.args[0][1], 0, atol=1e-9)
        self.assertEqual(result, [raw[0], raw[-1]])

    def test_reciprocal_edit_is_identical_and_keeps_other_edges(self):
        a, b, c, d = [(0, 0), (1, 0), (1, 1), (0, 1)]
        e, f = (2, 0), (2, 1)
        old = [b, c]
        new = [b, (1.1, .5), c]
        self.assertEqual(spline.replace_arc([a, b, c, d, a], old, new), [a, b, *new[1:], d, a])
        self.assertEqual(spline.replace_arc([b, e, f, c, b], old[::-1], new[::-1]), [b, e, f, c, new[1], b])
        with self.assertRaisesRegex(ValueError, 'exactly once'):
            spline.replace_arc([a, b, c, d, a], [a, c], new)


    def test_review_lock_covers_a_retained_shared_reach(self):
        a, b, c, d, e, f = [(0, 0), (1, 0), (1, 1), (0, 1), (2, 0), (2, 1)]
        document = {'ROU': {'geometry': {'type':'Polygon','coordinates':[[a,b,c,d,a]]}},
                    'BGR': {'geometry': {'type':'Polygon','coordinates':[[b,e,f,c,b]]}}}
        receipt = {'method':'boundary-approximation-spline','target':'ROU','edits':[],
                   'sections':[{'peer':'BGR','ring':[0,0],'status':'retained','from':b,'to':c}]}
        self.assertEqual(spline.review_locks(document,[receipt]), {spline.edge_key(b,c)})
        receipt['sections'][0]['ring'] = [1,0]
        self.assertEqual(spline.review_locks(document,[receipt]), {spline.edge_key(b,c)})
        receipt['sections'].append({'peer':'BGR','ring':[0,0],'status':'held','from':a,'to':b})
        self.assertEqual(spline.review_locks(document,[receipt]), {spline.edge_key(b,c)})


    def test_closed_island_reference_matches_across_the_ring_seam(self):
        old=LineString([(0,0),(4,0),(4,4),(0,4),(0,0)])
        reference=LineString([(4,4),(4,0),(0,0),(0,4),(4,4)])
        result=spline.match_closed_coast(old,[LineString([(10,0),(11,1),(10,0)]),reference])
        self.assertIsNotNone(result)
        self.assertEqual(tuple(result.coords[0]),(0,0))
        self.assertEqual(tuple(result.coords[-1]),(0,0))
        self.assertEqual(tuple(result.coords[1]),(4,0))

    def test_unshared_closed_island_can_move_its_initial_vertex(self):
        old = [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)]
        new = [(0.1, 0), (4, 0), (4, 4), (0, 4), (0.1, 0)]
        self.assertEqual(spline.replace_arc(old, old, new), new)
        with self.assertRaisesRegex(ValueError, 'fixed-endpoint'):
            spline.replace_arc(old, old[:2], new[:2])


if __name__ == '__main__':
    unittest.main()
