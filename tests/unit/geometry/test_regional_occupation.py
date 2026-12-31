import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from shapely.geometry import box, mapping

common = Path(__file__).resolve().parents[3] / 'tools/gis/borders/common'
sys.path[:0] = [str(common), str(common / 'workbench')]
from workbench import compare, rooms


class RegionalOccupation(unittest.TestCase):
    def test_room_intersection_and_date(self):
        start, end = '1918-09-22', '1918-11-11'
        local = dict(territorialOwnerId='D', owner={'name':'Duchy'},
                     sourceId='decree', validFrom=start, validTo=end)
        period = dict(occupierId='G', territorialOwnerId='R', phase='wartime',
                      validFrom='1918-06-21', validTo=end, regionalOwners=[local])
        admin = dict(id='A', occupation=[period])
        self.assertIsNone(compare.occupation_link(admin, {'id':'D'}, '1918-09-21'))
        self.assertIs(compare.occupation_link(admin, {'id':'D'}, start), local)
        self.assertIsNone(compare.occupation_link(admin, {'id':'X'}, start))
        self.assertIs(compare.occupation_link(admin, {'id':'R'}, start), period)
        rows = [dict(id=id, start=start, end=end, geometry=mapping(box(i,0,i+2,1)))
                for i,id in enumerate(('A','D'))]
        packet = dict(definitions=[admin], territories=rows)
        rooms.check_regional_occupations(packet)
        rows[1]['geometry'] = mapping(box(2,0,3,1))
        with self.assertRaisesRegex(ValueError, 'Empty occupation'):
            rooms.check_regional_occupations(packet)
        rows[1]['start'] = '1918-09-23'
        with self.assertRaisesRegex(ValueError, 'Missing or duplicate'):
            rooms.check_regional_occupations(packet)

    def test_room_keeps_last_valid_attachment_when_overlap_outlasts_permission(self):
        start, end = '1918-09-22', '1918-11-11'
        local = dict(territorialOwnerId='D', owner={'name':'Duchy'}, sourceId='decree',
                     validFrom=start, validTo=end)
        admin = dict(id='A', occupation=[dict(occupierId='G', territorialOwnerId='R',
                     phase='wartime', validFrom=start, validTo=end, regionalOwners=[local])])
        packet = dict(reviewOnly=True, stamp='s', faceAction='territories',
                      definitions=[admin, dict(id='D')], territories=[
                          dict(id=owner, start=start, end=end, geometry=mapping(box(i,0,i+2,1)))
                          for i,owner in enumerate(('A','D'))])
        with tempfile.TemporaryDirectory() as tmp, patch.object(rooms, 'WORK', Path(tmp).resolve()), \
                patch.object(rooms, 'STORE', Path(tmp)/'rooms.sqlite'):
            self.addCleanup(rooms._packet.cache_clear)
            room = rooms.handle(dict(action='create', name='Test', date=start))
            def attach(name, version):
                path = Path(tmp)/(name+'.json.gz')
                path.write_bytes(gzip.compress(json.dumps(packet).encode()))
                return rooms.attach_preview(room['id'], version, path, name, 'revision', 's')
            self.assertEqual(attach('approved', 1), 2)
            local['validTo'] = '1918-11-10'
            with self.assertRaisesRegex(ValueError, 'Undeclared occupation intersection D 1918-11-11'):
                attach('invalid', 2)
            saved, = rooms.handle({})['rooms']
            self.assertEqual(saved['version'], 2)
            data = rooms.preview(dict(id=saved['id'], digest=saved['preview']['digest']), None)
            self.assertEqual(data['definitions'][0]['occupation'][0]['regionalOwners'][0]['validTo'], end)
