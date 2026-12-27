"""Exact source subdivision requests; screen points select a parameter, never a new coordinate."""
from fractions import Fraction
import math
import re


def source_tokens(inside, start, end, source_sha=None):
    """Return None for intentional re-tracing; otherwise validate pure subdivision."""
    if not any(isinstance(p, dict) for p in inside):
        return None
    expected = start + 1
    last = Fraction(0)
    out = []
    for item in inside:
        if type(item) is int:
            if item + start != expected or expected >= end:
                raise ValueError("Source subdivision must retain original vertices in order")
            out.append(expected)
            expected += 1
            last = Fraction(0)
            continue
        if not isinstance(item, dict) or set(item) != {"sourceCut", "preview"}:
            raise ValueError("Do not mix source subdivision with a newly drawn path")
        cut = item["sourceCut"]
        if not isinstance(cut, dict) or set(cut) != {"segmentIndex", "parameter"}:
            raise ValueError("Invalid source segment")
        idx = cut["segmentIndex"]
        t = cut["parameter"]
        if type(idx) is not int or idx + start != expected - 1 or not start <= idx+start < end:
            raise ValueError("Out-of-order source segment")
        if type(t) is str and re.fullmatch(r'[0-9]+/[1-9][0-9]*', t):
            f = Fraction(t)
        elif type(t) in (int, float) and 0 < t < 1 and math.isfinite(t):
            f = Fraction(t)
        else:
            raise ValueError("Source parameter must be strictly interior")
        if not 0 < f < 1:
            raise ValueError("Source parameter must be strictly interior")
        if f <= last:
            raise ValueError("Duplicate or reordered source point")
        last = f
        token = {"segmentIndex": idx+start, "parameter": f"{f.numerator}/{f.denominator}"}
        if source_sha is not None:
            token["sourceSha256"] = source_sha
        out.append({"sourceCut": token})
    if expected != end:
        raise ValueError("Source subdivision must retain all original vertices")
    return out


def legacy_exact_points(path, tokens):
    out = []
    for item in tokens:
        if type(item) is int:
            out.append(path[item])
        else:
            cut = item["sourceCut"]
            i, t = cut["segmentIndex"], Fraction(cut["parameter"])
            out.append(tuple(Fraction(a) + t * (Fraction(b) - Fraction(a))
                             for a, b in zip(path[i], path[i+1], strict=True)))
    return out


def raw_pairs(points):
    return [[str(v) if isinstance(v, Fraction) else v for v in p] for p in points]
