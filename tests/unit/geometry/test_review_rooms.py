import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import shapely as sh

common = Path(__file__).resolve().parents[3] / 'tools/gis/borders/common'
sys.path[:0] = [str(common), str(common / 'workbench')]
import boundary_restore
import rooms


class ReviewRooms(unittest.TestCase):
    def test_outline_identity_survives_room_refresh(self):
        from contextlib import closing
        import world_faces as faces
        binding = dict(id='A', start='1920-10-12', end='1921-04-29', expected='a'*64)
        record = dict(stamp='repair', request=dict(bindings=[binding], outlineRepairs={'input': {}}),
                      ranges=[dict(owners=['A'], start=binding['start'], end=binding['end'])])
        with tempfile.TemporaryDirectory() as folder, patch.object(faces, 'JOURNAL', Path(folder)/'draft.sqlite'):
            with closing(faces.journal()) as db:
                self.assertTrue(faces.append_record(db,'rev',0,record))
            state = faces.snapshot('rev',True)
            self.assertEqual(state['ranges']['A'], [['1920-10-12','1921-04-29',1,'a'*64]])
            self.assertNotIn('expected',record['ranges'][0])

    def test_concurrent_membership_and_stale_notes(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(rooms, 'STORE', Path(folder)/'rooms.db'):
            room = rooms.handle(dict(action='create', name='Baltic', date='1930-01-01'))
            for entity in ['LTU','POL','LTU']:
                rooms.handle(dict(action='add',id=room['id'],entity=entity))
            note = dict(action='note',id=room['id'],key='POL@1930-01-01',previous='',value='first')
            rooms.handle(note)
            with self.assertRaises(ValueError):
                rooms.handle(dict(note,value='other'))
            with self.assertRaises(ValueError):
                rooms.handle(dict(action='delete',id=room['id'],version=1))
            current, = rooms.handle({})['rooms']
            self.assertEqual(current['ids'], ['LTU','POL'])
            self.assertEqual(current['notes'][note['key']], 'first')

    def test_display_only_dissolves_internal_edges(self):
        import review
        g = sh.MultiPolygon([sh.box(0,0,1,1),sh.box(1,0,2,1)])
        self.assertTrue(review.display_outline(g).equals(sh.box(0,0,2,1)))
        self.assertEqual(len(g.geoms),2)

    def test_both_directions_and_ambiguous_junction(self):
        a,b,c = [0,0],[1,1],[2,0]
        line = [(11,[a,c])]
        bent = [(12,[a,b]),(13,[c,b])]
        piece = sh.Polygon([a,b,c])
        for target,source in [(line,bent),(bent,line)]:
            old,new,_ = boundary_restore.match(target,source,lambda x:x,piece)
            self.assertEqual({len(old),len(new)}, {2,3})
        with self.assertRaises(ValueError):
            boundary_restore.match(line,bent+bent,lambda x:x,piece)

    def test_stop_at_gap_and_keep_dated_neighbour(self):
        def lookup(day):
            for year,peer in [('1921','B'),('1922','C'),('1924','D')]:
                if day.startswith(year):
                    return [(k,year+'-01-01',year+'-12-31') for k in ('A',peer)]
        rows=boundary_restore.paired_intervals(lookup,'1922-05-01',None)
        self.assertEqual([x['id'] for x in rows],['A','B','A','C'])
        self.assertEqual(boundary_restore.contiguous(
            [dict(start=x['start'],end=x['end'],owners=[x['id']]) for x in rows],
            'A','1922-05-01'),['1921-01-01','1922-12-31'])
