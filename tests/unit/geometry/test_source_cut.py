import sys
import unittest
from fractions import Fraction
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/"tools/gis/borders/common"))
from workbench.source_cut import source_tokens,legacy_exact_points,raw_pairs


class SourceCutTests(unittest.TestCase):
    def test_distinct_source_parameters_with_the_same_display_value(self):
        params = ["1/3", "1000000000000000001/3000000000000000000"]
        self.assertEqual(*[float(Fraction(v)) for v in params])
        cuts = [{"sourceCut":{"segmentIndex":0,"parameter":s},"preview":[0,0]} for s in params]
        self.assertEqual([Fraction(x["sourceCut"]["parameter"]) for x in source_tokens(cuts,0,1)],
                         list(map(Fraction, params)))
        with self.assertRaises(ValueError):
            source_tokens(cuts[::-1],0,1)

    def test_exact_original_segment(self):
        a=(43.990602450467534,42.56913733519396)
        b=(44.000158103508184,42.580132758009384)
        request=[{"sourceCut":{"segmentIndex":0,"parameter":0.75},"preview":[44,42.58]}]
        tokens=source_tokens(request,0,1,"source-hash")
        self.assertEqual(tokens[0]["sourceCut"]["parameter"],"3/4")
        self.assertEqual(tokens[0]["sourceCut"]["sourceSha256"],"source-hash")
        (x,y),=legacy_exact_points([a,b],tokens)
        ax,ay=map(Fraction,a);bx,by=map(Fraction,b)
        self.assertEqual((x-ax)*(by-ay)-(y-ay)*(bx-ax),0)
        self.assertEqual(Fraction(raw_pairs([(x,y)])[0][0]),x)
    def test_refuse_mixed_or_missing_original(self):
        cut={"sourceCut":{"segmentIndex":0,"parameter":0.5},"preview":[0,0]}
        with self.assertRaises(ValueError):source_tokens([cut],0,2)
        with self.assertRaises(ValueError):source_tokens([cut,[1,1]],0,2)
        with self.assertRaises(ValueError):source_tokens([cut,cut],0,1)
        self.assertIsNone(source_tokens([[1,1]],0,1))
    def test_relative_vs_absolute(self):
        cut={"sourceCut":{"segmentIndex":1,"parameter":0.25},"preview":[0,0]}
        result=source_tokens([1,cut],5,7)
        self.assertEqual(result,[6,{"sourceCut":{"segmentIndex":6,"parameter":"1/4"}}])


if __name__=="__main__":unittest.main()
