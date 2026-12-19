import sys
import subprocess
import unittest
from pathlib import Path

from shapely.geometry import LineString, MultiLineString, Polygon
from shapely.ops import unary_union

common = Path(__file__).resolve().parents[3] / 'tools/gis/borders/common'
sys.path[:0] = [str(common), str(common / 'workbench')]
import compare
from history_review import return_spur_edges, visible_stroke_changes


class ReviewStrokeDisplay(unittest.TestCase):
    def test_workbench_only_strokes_the_boundary_not_a_returning_spur(self):
        script = r'''
        const fs = require('node:fs');
        const vm = require('node:vm');
        class Path {
          constructor(){ this.points=[]; }
          moveTo(x,y){ this.points.push([x,y]); }
          lineTo(x,y){ this.points.push([x,y]); }
          closePath(){}
        }
        const file = fs.readFileSync(process.argv[1], 'utf8');
        const fn = file.slice(file.indexOf('function parse('), file.indexOf('const comparing='));
        const result=vm.runInNewContext(fn + 'parse([1,8, 0,0, 4,0, 4,1, 5,1, 4,1, 4,4, 0,4, 0,0])[0]', {Path2D:Path});
        if(!result.path.points.some(([x,y])=>x===5&&y===1))throw Error('fill geometry was modified');
        if((result.outline||result.path).points.some(([x,y])=>x===5&&y===1))throw Error('out-and-back spike remained in the outline');
        if(!(result.outline||result.path).points.some(([x,y])=>x===4&&y===1))throw Error('shared attachment point was removed');
        '''
        receipt = subprocess.run(['node', '-e', script, str(common / 'workbench/map.js')],
                                 capture_output=True, encoding='utf-8')
        self.assertEqual(receipt.returncode,0,receipt.stderr)

    def test_wgs84_numerical_return_is_found_but_a_real_wedge_is_not(self):
        start=(4,1)
        tip=(5,1)
        returned=(4,1+1e-12)
        outer=[(0,0),(4,0),start,tip,returned,(4,4),(0,4)]
        tiny=return_spur_edges(Polygon(outer))
        self.assertEqual(tiny, {tuple(sorted((start,tip))), tuple(sorted((returned,tip)))})
        outer[4]=(4,1.01)
        self.assertFalse(return_spur_edges(Polygon(outer)))

    def test_true_border_still_reaches_the_coastal_contact(self):
        coast = LineString([(0, 0), (4, 0)])
        tail = [(0, 0.01), (4, 0)]
        border = [(4, 0), (4, 5)]
        lines = visible_stroke_changes(MultiLineString([tail, border]), coast, 10)
        self.assertEqual([list(line.coords) for line in lines], [border])

    def test_unchanged_coastal_tail_is_not_a_change_stroke(self):
        old = Polygon([(0, 0), (10, 0), (10, 4), (0, 4)])
        new = Polygon([(4, 0.00004), (4.4, 0.00003), (10, 0), (10, 4), (4, 4)])
        rows = [{'id': 'O', 'life': [['1915-01-01', '', 'O']],
                 'geo': [['1915-01-01', '1920-08-09', 'old'], ['1920-08-10', '', 'new']]}]
        known = {'old': old, 'new': new}
        answer = compare.difference(rows, {'id': 'O', 'before': '1920-08-09', 'date': '1920-08-10'},
                                    lambda key: (known[key],))
        ink = unary_union([LineString(path) for path in answer['paths']])
        self.assertLess(ink.intersection(LineString([(4.4, 0), (10, 0)])).length, 1e-8,
                        'unchanged coast on the retained side is still highlighted')
        self.assertGreater(ink.intersection(LineString([(0, 0), (3.99, 0)])).length, 3.98,
                           'old coast on the actually transferred side must still be visible')
        self.assertGreater(answer['lost'], 0)


if __name__ == '__main__':
    unittest.main()
