import sys
import unittest
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]/'tools/gis/borders/common'))
from territorial_faces import repartition, signed_partition, reviewed_partition, arc_predecessors, joint_windows, dated_claims, partition_holds


def loop(*points, sign=1):
    return [(a,b,sign) for a,b in zip(points, points[1:]+points[:1])]


class JointBoundary(unittest.TestCase):
    def test_hold_splits_prior_overlap_and_preserves_unowned_gap(self):
        third = Fraction(1,3)
        mask = loop((0,0),(3,0),(3,1),(0,1))
        a = loop((-1,0),(1,0),(1,1),(-1,1))
        b = loop((third,-1),(2,-1),(2,2),(third,2))
        parts, arcs = partition_holds({9:mask},{1:a,2:b},{9:{1,2}})
        self.assertCountEqual([sorted(v) for n,v in parts.values()],[[1],[1,2],[2],[]])
        self.assertTrue(any((third,0) in path for path,l,r in arcs if l and r))
        with self.assertRaisesRegex(ValueError,'Missing original'):
            partition_holds({9:mask},{1:a},{9:{1,2}})

    def test_disputed_run_requires_adjacent_independent_agreement(self):
        a, b = ('A',), ('B',)
        both = [a,b]
        rows = [(1,2,[a],[a]), (2,3,both,both), (3,4,both,both), (4,5,both,[a])]
        self.assertEqual(dated_claims(rows), [(a,'one'),(a,'surround'),(a,'surround'),(a,'original')])
        for last in [(5,6,both,[a]), (4,5,both,[b]), (4,5,both,[])]:
            self.assertEqual(dated_claims(rows[:3]+[last])[1:3], [(None,'both')]*2)
        self.assertEqual(dated_claims(rows,{(2,3):b})[1:3], [(b,'approved'),(None,'both')])

    def test_temporal_overlay_reuses_faces_across_different_junctions(self):
        def window(left,owner):
            return dict(parts=[[1,[owner],[17]]],arcs=[[1,0,[
                [left,0],[left+2,0],[left+2,1],[left,1],[left,0]]]])
        parts,arcs=joint_windows([window(0,'A'),window(1,'B'),window(0,'C')])
        self.assertEqual(sorted(tuple(i for i,_ in history) for history in parts.values()),
                         [(0,1,2),(0,2),(1,)])
        self.assertEqual(sum(bool(l and r) for _,l,r in arcs),2)

    def test_corresponding_independent_peer_transfer_moves_parent(self):
        faces={1:(('P','A'),loop((0,0),(1,0),(1,1),(0,1))),
               2:(('B',),loop((1,0),(2,0),(2,1),(1,1)))}
        change=loop((1,0),(Fraction(3,2),0),(1,1))
        proof={}
        repartition(faces,{'A':change,'B':[(a,b,-n) for a,b,n in change]},inherited=proof)
        self.assertEqual(len(proof['P']),3)

    def test_tiny_overlaps_retain_peer_and_follow_parent(self):
        a,b=(0,0),(1,0)
        source={1:(('P','A'),loop(a,b,(1,1),(0,1))),
                2:(('P','B'),loop(a,(0,-1),(1,-1),b))}
        tiny=Fraction(1,10**18)
        for dy in (tiny,-tiny):
            proof={}
            owner='B' if dy>0 else 'A'
            repartition(source,{owner:loop(a,b,(1,dy),sign=1 if dy>0 else -1)},inherited=proof)
            self.assertIn(owner,proof)
        with self.assertRaisesRegex(ValueError,'Conflicting'):
            repartition(source,{'B':loop(a,b,(1,1))},inherited={})
        proof={}
        parts,_=repartition(source,{'B':loop(a,b,(1,1))},inherited=proof,
                           decisions={(1,frozenset(('P','A','B'))):frozenset(('P','A'))})
        self.assertEqual(len(parts),2)
        proof={}
        repartition(source,{'A':loop((0,1),(1,1),(0,1+tiny))},inherited=proof)
        self.assertIn('A',proof)

    def test_partial_arc_ancestry_excludes_point_contacts(self):
        p=(Fraction(2,3),0)
        paths=[(1,0,[(0,0),(1,0)]),(2,0,[(1,0),(2,0)])]
        arcs=[([(2,0),p],2,0), ([(1,0),(1,2)],2,1), ([(0,0),p],1,0)]
        self.assertEqual(arc_predecessors(paths,arcs),[[0,1],[],[0]])

    def test_parent_retreat_requires_common_exterior_segment(self):
        boundary = [(0,0),(3,0),(3,3),(0,3),(0,0)]
        changes = {'P':loop((1,0),(2,0),(2,1),(1,1),sign=-1)}
        paths = [(11,0,boundary)]
        owners = {11:('P','A')}
        proof = {}
        parts,_ = reviewed_partition(paths,owners,changes,inherited=proof)
        self.assertEqual(list(parts.values()),[(('P','A'),(11,))])
        self.assertEqual(len(proof['A']),4)
        failed = {}
        with self.assertRaisesRegex(ValueError,'Conflicting'):
            reviewed_partition(paths,owners,{'P':changes['P']+loop((1,2),(2,2),(1,2.5),sign=-1)},
                               inherited=failed)
        self.assertEqual(failed,{})
        with self.assertRaisesRegex(ValueError,'Conflicting'):
            reviewed_partition(paths+[(12,0,[(0,0),(0,-1),(3,-1),(3,0),(0,0)])],
                               {**owners,12:('Q',)},changes,inherited={})
        for p in [(1,1),(1,0)]:
            with self.assertRaisesRegex(ValueError,'Conflicting'):
                reviewed_partition(paths,owners,{'P':loop(p,(2,1),(1,2),sign=-1)},inherited={})
        # The same line borders another child and is internal to P.
        with self.assertRaisesRegex(ValueError,'Conflicting'):
            reviewed_partition(paths+[(12,0,[(0,0),(0,-1),(3,-1),(3,0),(0,0)])],
                               {**owners,12:('P','B')},changes,inherited={})

    def test_shift_tripoint_preserves_parent_and_retires_old_seam(self):
        a = loop((0,0),(1,0),(1,2),(0,2))
        b = loop((1,0),(2,0),(2,1),(1,1))
        c = loop((1,1),(2,1),(2,2),(1,2))
        faces = {11:(('P','A'),a),12:(('P','B'),b),13:(('P','C'),c)}
        # Transfer the entire lower-right face to A. The parent remains
        # continuous; an internal seam is still needed at C.
        parts, paths = repartition(faces, {'A':b,'B':[(p,q,-1) for p,q,_ in b]})
        self.assertEqual({chain for chain,_ in parts.values()}, {('P','A'),('P','C')})
        self.assertTrue(any(l and r and parts[l][0]!=parts[r][0] for _,l,r in paths))
        self.assertIn((('P','A'),(12,)),parts.values())
        with self.assertRaisesRegex(ValueError,'Conflicting'):
            repartition(faces,{'A':b})

    def test_signed_cut_and_hole(self):
        a = loop((0,0),(4,0),(4,4),(0,4))
        hole = loop((1,1),(1,2),(2,2),(2,1))
        b = loop((0,-1),(1,2),(0,2))
        lines,cells = signed_partition({'A':a+hole,'B':b,'delta':[(p,q,-1) for p,q,_ in b]})
        self.assertTrue(any((Fraction(1,3),0) in edge[:2] for edge in lines))
        self.assertIn({'A':1,'B':1,'delta':-1},cells.values())
        self.assertEqual(sum(not value for value in cells.values()),2)

    def test_exact_collinear_and_distinct_fraction(self):
        a = loop((0,0),(2,0),(0,1))
        b = loop((0,0),(1,0),(2,0),(0,1),sign=-1)
        self.assertEqual(signed_partition({'delta':a+b}),([], {0:{}}))
        above = Fraction(2**60+1, 2**60)
        _,cells = signed_partition({'delta':a+loop((0,0),(2,0),(0,above),sign=-1)})
        self.assertIn({'delta':-1},cells.values())
