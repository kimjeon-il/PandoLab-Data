import sys
from pathlib import Path
import unittest
import shapely as sh

sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'tools/gis/borders/common'))
from boundary_graph import Binding, Compiler, Graph, schema, digest_geometry
from history_sources import database
from boundary_migration import set_active, staged, historical_splits, check_modern_delta


class BoundaryGraphTest(unittest.TestCase):
    def test_sync_does_not_approve_modern_drift(self):
        before, after = {'A':'old'}, {'A':'new'}
        check_modern_delta(before,before,[])
        for approval in ([],['A=other:new'],['B=old:new']):
            with self.assertRaises(ValueError):
                check_modern_delta(before,after,approval)
        check_modern_delta(before,after,['A=old:new'])

    def test_explicit_closed_period_split(self):
        before = ('RUS','1926-12-06','1929-12-31')
        first = ('RUS',before[1],'1929-12-04')
        second = ('RUS','1929-12-05',before[2])
        parts = dict.fromkeys([first,second])
        self.assertEqual(historical_splits({before:1},parts,['RUS']),{before:[first,second]})
        with self.assertRaises(ValueError):
            historical_splits({before:1},parts,[])
        for day in ['1929-12-04','1929-12-06']:
            with self.assertRaises(ValueError):
                historical_splits({before:1},{first:1,('RUS',day,before[2]):2},['RUS'])

    def test_partial_period_split_and_inclusive_shared_use(self):
        old = ('A', '1820', '1820-09')
        parts = [('A', '1820', '1820-02'), ('A', '1820-03', '1820-09')]
        self.assertEqual(historical_splits({old: 1}, dict.fromkeys(parts), ['A']), {old: parts})
        with self.assertRaises(ValueError):
            historical_splits({old: 1}, {parts[0]: 1, ('A', '1820-03-02', '1820-09'): 2}, ['A'])

        content = self.add('A', sh.box(0, 0, 1, 1), '1820-02', '1820-09')
        version = self.graph.recipe(content)[1][0][0][0][0]
        binding = Binding('A', '1820-02', '1820-09', content)
        for day in ('1820-02-01', '1820-02-29', '1820-09-30'):
            self.assertEqual([b for b, _, _ in self.graph.uses('v1', version, day, day)], [binding])
        for day in ('1820-01-31', '1820-10-01'):
            self.assertEqual(self.graph.uses('v1', version, day, day), [])
        with self.assertRaises(ValueError):
            Binding('A', '1820-10', '1820-09', content)

    def setUp(self):
        self.db = database(':memory:')
        self.addCleanup(self.db.close)
        schema(self.db)
        self.graph = Graph(self.db)
        self.compiler = Compiler(self.graph)

    def add(self, owner, geometry, start='1900-01-01',end=''):
        h = digest_geometry(geometry)
        self.compiler.convert(h,geometry,'fixture')
        self.graph.bind('v1',Binding(owner,start,end,h))
        return h

    def test_shared_payloads_survive_replacement_and_rollback(self):
        import face_ownership
        face_ownership.tables(self.db)
        path = b'a' * 24 + b'X'
        other = b'a' * 24 + b'Y'
        with self.db:
            for edition in ('first', 'second'):
                self.db.execute('INSERT INTO face_arc VALUES (?,1,2,3,?,0,0,1,1)', (edition,path))
            self.assertEqual(self.db.execute('SELECT count(*) FROM face_arc_values').fetchone(), (1,))
            self.db.execute("UPDATE face_arc SET path=? WHERE edition='second'", (other,))
        with self.assertRaises(RuntimeError), self.db:
            self.db.execute("UPDATE face_arc SET path=? WHERE edition='first'", (other,))
            raise RuntimeError('cancel')
        self.assertEqual(self.db.execute('SELECT path FROM face_arc ORDER BY edition').fetchall(),
                         [(path,), (other,)])
        with self.db:
            for key in ('one','two'):
                self.db.execute('INSERT INTO audits VALUES (?,?)', (key,path))
                self.db.execute('INSERT INTO footprints VALUES (?,?)', (key,'[[0,0,1,1]]'))
            self.db.execute("INSERT OR REPLACE INTO audits VALUES ('one',?)", (other,))
            self.assertEqual(self.db.execute("SELECT result FROM audits WHERE hash='two'").fetchone(), (path,))
            self.db.execute("INSERT OR REPLACE INTO audits VALUES ('two',?)", (other,))
            self.assertEqual(self.db.execute('SELECT count(*) FROM audits_values').fetchone(), (1,))
            self.assertEqual(self.db.execute('SELECT count(*) FROM footprints_values').fetchone(), (1,))

    def test_shared_interval_and_historical_reuse(self):
        h = self.add('A',sh.box(0,0,1,1))
        self.graph.bind('v1',Binding('A','1800-01-01','1899-12-31',h))
        k = self.add('B',sh.box(1,0,2,1))
        v,i,j = self.db.execute("""SELECT b.version,b.first,b.last FROM boundary_use a
             JOIN boundary_use b USING(version) WHERE a.content=? AND b.content=?""",(h,k)).fetchone()
        lo,hi=sorted((i,j))
        points = self.graph.line(v)
        line = [points[lo],(1.1,.5),points[hi]]
        edit = lambda owners:self.graph.propose('v1',v,lo,hi,line,'1900-01-01','',owners)
        with self.assertRaisesRegex(ValueError,'Incomplete'):
            edit(['B'])
        draft = edit(['A','B'])
        self.assertEqual(len(draft),2)
        left,right=draft.values()
        self.assertEqual(left.intersection(right).area,0)
        self.assertTrue(left.union(right).equals(sh.box(0,0,2,1)))
        self.assertEqual(digest_geometry(self.graph.compose(h)),h)
        self.assertEqual(digest_geometry(self.graph.compose(k)),k)

    def test_islands_holes_frontier_and_resume(self):
        land=sh.Polygon([(0,0),(3,0),(3,0),(3,3),(0,3),(0,0)],
                        [[(.1,.1),(.1,.2),(.2,.2),(.2,.1),(.1,.1)]])
        h=self.add('A',sh.MultiPolygon([land,sh.box(4,0,5,1)]))
        v=self.graph.recipe(h)[1][0][0][0][0]
        self.assertEqual(len(self.graph.uses('v1',v)),1)
        self.compiler=Compiler(self.graph)
        self.compiler.resume('v1')
        self.add('B',sh.box(3,0,4,3))
        self.assertEqual({x.owner for x,_,_ in self.graph.uses('v1',v)},{'A','B'})
        self.assertEqual(digest_geometry(self.graph.compose(h)),h)

    def test_fragmented_principalities(self):
        hashes=[]
        for i in range(301):
            hashes.append(self.add(str(i),sh.MultiPolygon([sh.box(i,0,i+1,1),sh.box(301-i,2,302-i,3)]),
                                   '1789-01-01','1799-12-31' if i<2 else ''))
        self.assertEqual(len(self.compiler.segments),2*(301*3+1))
        self.assertEqual(self.db.execute('SELECT count(*) FROM boundary_binding').fetchone()[0],301)
        original=[self.graph.compose(h) for h in hashes[:2]]
        merged=sh.union_all(original)
        merged_hash=self.add('union',merged,'1800-01-01')
        version,lo,hi,direction=self.graph.locate(hashes[0],[(1,0),(1,1)])
        edits=self.graph.propose('v1',version,lo,hi,[(1,0),(1.1,.5),(1,1)][::direction],
                                 '1789-01-01','1799-12-31',{'0','1'})
        self.assertEqual({b.owner for b in edits},{'0','1'})
        a,b=edits.values()
        self.assertEqual(a.intersection(b).area,0)
        self.assertTrue(a.union(b).equals(merged))
        self.assertEqual(digest_geometry(self.graph.compose(merged_hash)),merged_hash)
        self.assertFalse(any(min(i,j)<hi and max(i,j)>lo for _,i,j in
                             self.graph.uses('v1',version,'1800-01-01')))

    def test_switch_requires_all_modern_bindings_and_keeps_provenance_per_period(self):
        h=self.add('A',sh.box(0,0,1,1))
        with self.assertRaisesRegex(ValueError,'Incomplete'):
            set_active(self.db,'v1',{'A':h,'B':'pending'},None)
        self.assertIsNone(self.db.execute("SELECT v FROM state WHERE k='active'").fetchone())
        early=Binding('A','1800-01-01','1899-12-31',h)
        self.graph.bind('v1',early)
        set_active(self.db,'v1',{'A':h},None)
        with self.assertRaisesRegex(ValueError,'Active edition changed'):
            set_active(self.db,'v1',{'A':h},None)
        self.graph.decision(early,dict(parameters=dict(boundaryCertainty='estimated',oppositeSide='unknown'),
            comparison=dict(arcSha256='c'*64),fixedAnchors=[[0,0],[1,0]]),'source-revision')
        self.assertEqual(staged(self.db,'v1'),{'A':h})
        self.assertEqual(self.db.execute(
            'SELECT start,end,kind,certainty,evidence FROM boundary_decision').fetchall(),
            [(early.start,early.end,'unknown','estimated','source-revision')])


if __name__=='__main__':
    unittest.main()
