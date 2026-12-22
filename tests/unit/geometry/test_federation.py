import sys
import unittest
from pathlib import Path
import shapely as sh

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'tools/gis/borders/common'))
from boundary_graph import Binding, Graph, Compiler, digest_geometry, schema
from federation import install, periods
from face_ownership import edit, inspect, near, display_rings
from unittest.mock import patch
from history_sources import database


class FederationTest(unittest.TestCase):
    def setUp(self):
        self.db = database(':memory:')
        self.addCleanup(self.db.close)
        schema(self.db)
        self.graph = Graph(self.db)
        self.compiler = Compiler(self.graph)

    def add(self, owner, shape, start='1945', end='1946'):
        h = digest_geometry(shape)
        with self.db:
            self.compiler.convert(h, shape, 'fixture')
        return Binding(owner, start, end, h)

    def test_membership_changes_inside_output_without_annexing_separate_dependency(self):
        direct = sh.box(0, 0, 1, 1)
        child = self.add('A', sh.box(1, 0, 2, 1))
        after = self.add('A', sh.box(0, 0, 2, 1), '1947', '1947')
        other = self.add('B', sh.box(2, 0, 3, 1), '1945', '1947')
        colony = self.add('C', sh.box(6, 0, 7, 1), '1945', '1947')
        original = sh.union_all([direct,self.graph.compose(child.content),self.graph.compose(other.content)])
        outer = self.add('P', original, '1945', '1947')
        rows = [child, after, other, colony, outer]
        records = dict(parentRelations=[dict(parentId='P',objectRef=dict(id=k),
                    validFrom='1945',validTo='1947') for k in ['A','B','C']])
        timeline = list(periods(records, rows, 'P', {'A','B'}))
        self.assertEqual(len(timeline), 2)
        install(self.db, 'test', 'P', timeline, [child, after, other, outer])
        before=inspect(self.db,'test','1946-12-31',[.5,.5])['point']
        after=inspect(self.db,'test','1947-01-01',[.5,.5])['point']
        self.assertTrue(before['unassigned'])
        self.assertEqual(before['faces'],after['faces'])
        self.assertEqual(after['members'],['A'])
        self.assertFalse(inspect(self.db,'test','1946-01-01',[6.5,.5])['point']['inside'])

    def save(self,q):
        draft=edit(self.db,'test',q)
        receipt=dict(reference='fixture',sha256='a'*64)
        approval=dict(confirmed=True,stamp=draft['stamp'],sources=[receipt],visual=receipt,reference=receipt)
        return edit(self.db,'test',dict(q,reason='fixture',approval=approval,stamp=draft['stamp']),True)

    def pair(self):
        a=self.add('A',sh.box(0,0,1,1))
        b=self.add('B',sh.box(1,0,2,1))
        island=sh.box(8,0,9,1)
        outer=self.add('P',sh.MultiPolygon([self.graph.compose(a.content).union(self.graph.compose(b.content)),island]))
        install(self.db,'test','P',[('1945-01-01','1946-12-31',outer,[a,b])],[a,b,outer])

    def test_face_archive_restores_without_country_shapes(self):
        from face_archive import restore, snapshot, ROOT
        import sqlite3
        self.pair()
        revision = 'a' * 40
        with patch('face_archive.USSR', 'P'):
            self.db.execute('CREATE TABLE face_alias(revision TEXT,parent TEXT,edition TEXT)')
            self.db.execute('INSERT INTO face_alias VALUES(?,?,?)', (revision,'P','test'))
            self.db.commit()
            face=inspect(self.db,'test','1945-02-01',[.5,.5])['point']['faces'][0]
            self.save(dict(generation=0,face=face,owner='B',start='1945-02-01',end='1945-03-31',**{'from':'A'}))
            arc=next(n for n,l,r,p in near(self.db,'test',(-180,-90,180,90)) if set(p)=={(1,0),(1,1)})
            self.save(dict(generation=1,arc=arc,start=0,end=1,insideWgs84=[[1.25,.5]],
                           date='1946-01-01',periodRange=['1946-01-01','1946-01-31']))
            files=snapshot(self.db, revision)
            target=sqlite3.connect(':memory:')
            self.addCleanup(target.close)
            broken={**files, ROOT+'arc/00000.json':b'[]'}
            with self.assertRaisesRegex(ValueError,'Corrupt'):
                restore(target, revision, broken.__getitem__)
            self.assertEqual(target.execute('SELECT count(*) FROM face_scope').fetchone()[0],0)
            edition=restore(target, revision, files.__getitem__)
            self.assertEqual(inspect(target,edition,'1945-02-01',[.5,.5])['point']['members'],['B'])
            self.assertEqual(inspect(target,edition,'1946-01-01',[1.1,.5])['point']['members'],['A'])
            self.assertEqual(snapshot(target,revision),files)

    def test_transfer_changes_only_face_history(self):
        self.pair()
        face=inspect(self.db,'test','1945-02-01',[.5,.5])['point']['faces'][0]
        before=self.db.execute('SELECT * FROM face_arc').fetchall()
        q=dict(generation=0,face=face,owner='B',start='1945-02-01',end='1945-03-31')
        q['from']='A'
        with patch.object(Graph,'compose',side_effect=AssertionError),patch.object(Graph,'assemble',side_effect=AssertionError):
            self.save(q)
            for day,owner in [('1945-01-31','A'),('1945-02-01','B'),('1945-03-31','B'),('1945-04-01','A')]:
                self.assertEqual(inspect(self.db,'test',day,[.5,.5])['point']['members'],[owner])
            self.assertEqual(before,self.db.execute('SELECT * FROM face_arc').fetchall())
            self.assertTrue(inspect(self.db,'test','1945-02-01',[8.5,.5])['point']['unassigned'])
            with self.assertRaises(ValueError):
                self.save(q)

    def test_dated_shared_line_and_default_impact(self):
        self.pair()
        arc=next(n for n,l,r,p in near(self.db,'test',(-180,-90,180,90)) if set(p)=={(1,0),(1,1)})
        q=dict(generation=0,arc=arc,start=0,end=1,insideWgs84=[[1.25,.5]],date='1945-02-01')
        self.assertEqual(edit(self.db,'test',q)['change']['ranges'],
                         [dict(start='1945-01-01',end='1946-12-31',owners=['A','B'])])
        self.save(dict(q,periodRange=['1945-02-01','1945-03-31']))
        for day,owner in [('1945-01-31','B'),('1945-02-01','A'),('1945-03-31','A'),('1945-04-01','B')]:
            self.assertEqual(inspect(self.db,'test',day,[1.1,.5])['point']['members'],[owner])
        self.save(dict(q,date='1946-01-01',generation=1,insideWgs84=[[.8,.5]]))
        self.assertEqual(inspect(self.db,'test','1945-02-01',[1.1,.5])['point']['members'],['A'])

    def test_shared_line_write_and_conflict(self):
        self.pair()
        arcs={n:p for n,l,r,p in near(self.db,'test',(-180,-90,180,90))}
        arc=next(n for n,p in arcs.items() if set(p)=={(1,0),(1,1)})
        q=dict(generation=0,arc=arc,start=0,end=1,insideWgs84=[[1.25,.5]])
        with patch.object(Graph,'compose',side_effect=AssertionError),patch.object(Graph,'assemble',side_effect=AssertionError):
            with self.assertRaises(ValueError):
                self.save(dict(q,insideWgs84=[[3,.5]]))
            self.save(q)
            self.assertEqual(inspect(self.db,'test','1945-02-01',[1.1,.5])['point']['members'],['A'])
            self.assertEqual(inspect(self.db,'test','1946-02-01',[1.3,.5])['point']['members'],['B'])
            self.assertEqual([n for n,l,r,p in near(self.db,'test',(-180,-90,180,90)) if arcs[n]!=p],[arc])
            rings=dict(display_rings(self.db,'test','1945-02-01'))
            self.assertIn((1.25,.5),rings['A'][0])
            self.assertIn((1.25,.5),rings['B'][0])
            self.assertFalse(any((1.25,.5) in ring for ring in rings['P']))
            with self.assertRaises(ValueError):
                self.save(q)


if __name__ == '__main__':
    unittest.main()
