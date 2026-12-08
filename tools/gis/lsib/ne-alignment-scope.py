"""Read the recorded NE correction scope without materializing archive blobs."""
import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import gzip
from hashlib import sha256
import json
from pathlib import Path
import subprocess

INDEX = "assets/data/builtin-world/generated/v1/index.json"
ARC_RECEIPTS = "assets/data/builtin-world/source/ne-alignment/"


@contextmanager
def archive_reader(repository, revision):
    process = subprocess.Popen(
        ["git", "-C", str(repository), "cat-file", "--batch"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )

    def read(path):
        process.stdin.write(f"{revision}:{path}\n".encode())
        process.stdin.flush()
        fields = process.stdout.readline().split()
        if len(fields) != 3:
            raise ValueError(f"Missing archived path: {path}")
        result = process.stdout.read(int(fields[2]))
        process.stdout.read(1)
        return result

    try:
        yield read
    finally:
        process.stdin.close()
        process.stdout.close()
        process.wait()


def rings(geometry):
    return [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]


def edge_key(a, b):
    return tuple(sorted((tuple(a), tuple(b))))


def retained_lock(section):
    reason = section.get("reason", "").lower()
    return section["owner"] != "COAST" and (
        section["status"] == "corrected"
        or any(word in reason for word in ("previous", "protected", "completed", "validated", "shared", "fixed"))
    )


def outside_review(section):
    reason = section.get("reason", "").lower()
    return section["status"] == "held" and not retained_lock(section) and (
        reason.startswith("outside-") or reason == "land-border-outside-review"
    )


def section_source(section, document, receipt, section_index):
    named = (section.get("sourceId") or section.get("sourceLabel")
             or section.get("referenceSource") or section.get("shorelineSource"))
    if isinstance(named, str) and named.strip():
        return named
    source = document.get("source", {})
    source_key = "worldPolygonsSha256" if section["owner"] == "COAST" else "boundarySha256"
    digest = source.get(source_key, "")
    if isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
        return f"receipt:{receipt}#sections/{section_index}"
    return None


def read_logical(read, entries, path):
    entry = entries[path]
    value = read(entry["stored"])
    if entry["encoding"] == "gzip":
        value = gzip.decompress(value)
    elif entry["encoding"] != "identity":
        raise ValueError(f"Unsupported archive encoding for {path}")
    if sha256(value).hexdigest() != entry["sha256"]:
        raise ValueError(f"Archive hash mismatch for {path}")
    return value


def open_geometries(read, index, targets):
    assets = {(row["id"], row["version"]): row for row in index["geometryAssets"]}
    out = {}
    for row in index["readIndex"]["records"]["geometryBindings"]:
        object_id = row["objectRef"]["id"]
        if row["validTo"] is not None or object_id not in targets:
            continue
        ref = row["geometryRef"]
        asset = assets[ref["id"], ref["version"]]
        content = read(INDEX.rsplit("/", 1)[0] + "/" + asset["file"])
        if asset["encoding"] == "gzip":
            content = gzip.decompress(content)
        if object_id in out:
            raise ValueError(f"Multiple open geometries for {object_id}")
        out[object_id] = {"ref": ref, "geometry": json.loads(content)}
    return out


def inventory(repository, revision):
    with archive_reader(repository, revision) as read:
        entries = json.loads(read("archive/index.json"))["files"]
        receipts = [(path, row) for path, row in entries.items() if path.startswith(ARC_RECEIPTS)]
        logical_read = lambda path: read_logical(read, entries, path)
        index = json.loads(logical_read(INDEX))
        targets = set()
        scopes = defaultdict(set)
        # Read the bounded receipts one at a time to avoid retaining prior full geometries.
        for path, _ in receipts:
            document = json.loads(logical_read(path))
            if document.get("schema") == "pandolab-reviewed-ne-coastline":
                targets.update(document["territorial"])
                continue
            targets.update(document["scope"])
            scopes[document.get("target")].update(document["scope"])
        current = open_geometries(logical_read, index, targets)
        current_edges = {}
        current_points = {}
        for owner, row in current.items():
            edges = defaultdict(list)
            points = defaultdict(list)
            for part, polygon in enumerate(rings(row["geometry"])):
                for i, (a, b) in enumerate(zip(polygon[0], polygon[0][1:])):
                    edges[edge_key(a, b)].append((part, i))
                    points[tuple(a)].append((part, i))
            current_edges[owner] = edges
            current_points[owner] = points

        all_sections = []
        selected = defaultdict(dict)
        locked = defaultdict(set)
        source_routes = defaultdict(dict)
        for path, entry in receipts:
            document = json.loads(logical_read(path))
            if document.get("schema") == "pandolab-reviewed-ne-coastline":
                shared = document["sharedBoundary"]
                for owner in shared["owners"]:
                    locked[owner].update(edge_key(a, b) for a, b in zip(shared["coordinates"], shared["coordinates"][1:]))
                all_sections.append({"receipt": entry["sha256"], "target": "HRV",
                                     "status": "structuralEvidence", "kind": ["reviewedCoastline"]})
                continue
            target = document.get("target")
            if not target or target not in current:
                all_sections.append({"receipt": entry["sha256"], "target": target,
                                     "status": "structuralEvidence", "scope": document["scope"]})
                continue
            change = next((row for row in document["changes"] if row["id"] == target), None)
            if not change:
                raise ValueError(f"No geometry for {path}")
            removed = {row["partIndex"] for row in document.get("coastalMerges", [])}
            post = rings(change["geometry"])
            for section_index, section in enumerate(document["sections"]):
                part = section.get("partIndex", document.get("partIndex", 0))
                after_part = part - sum(i < part for i in removed)
                start, end = section["indices"]
                arc = post[after_part][0][start:end + 1]
                info = {"receipt": entry["sha256"], "target": target, "part": part,
                        "indices": [start, end], "owner": section["owner"], "prior": section["status"],
                        "section": section_index}
                if outside_review(section):
                    all_sections.append({**info, "status": "outsideReview"})
                    continue
                matches = []
                for a, b in zip(arc, arc[1:]):
                    locations = current_edges[target].get(edge_key(a, b), ())
                    matches.append(locations[0] if len(locations) == 1 else None)
                # A later refinement can change interior coordinates while preserving both endpoint anchors.
                anchor_a = current_points[target].get(tuple(arc[0]), []) if arc else []
                anchor_b = current_points[target].get(tuple(arc[-1]), []) if arc else []
                if (matches and any(m is None for m in matches) and len(anchor_a) == len(anchor_b) == 1
                        and anchor_a[0][0] == anchor_b[0][0] and anchor_a[0][1] < anchor_b[0][1]
                        and anchor_b[0][1] - anchor_a[0][1] == end - start
                        and all(m is None or m == (anchor_a[0][0], anchor_a[0][1] + j) for j, m in enumerate(matches))):
                    if any(m is not None for m in matches) or after_part == anchor_a[0][0]:
                        matches = [(anchor_a[0][0], i) for i in range(anchor_a[0][1], anchor_b[0][1])]
                valid = [m for m in matches if m is not None]
                info.update(matchedEdges=len(valid), recordedEdges=end-start, reason=section.get("reason"))
                all_sections.append(info)
                raw = section.get("referenceLonLat")
                if valid and len(valid) == end-start and raw and len(raw) >= 2:
                    first_part, first_edge = valid[0]
                    if all(m == (first_part, first_edge + j) for j, m in enumerate(valid)):
                        span = (first_part, first_edge, first_edge + len(valid), section["owner"])
                        source_routes[target][span] = {
                            "part": first_part, "edges": [first_edge, first_edge + len(valid)],
                            "owner": section["owner"], "raw": raw, "record": len(all_sections)-1,
                            "sourceId": section_source(section, document, entry["sha256"], section_index),
                            "reason": section.get("reason"), "prior": section["status"],
                        }
                for location in valid:
                    previous = selected[target].get(location)
                    if not previous or section["status"] == "corrected":
                        selected[target][location] = (section["owner"], section["status"])
                    if retained_lock(section):
                        p, i = location
                        ring = rings(current[target]["geometry"])[p][0]
                        locked[target].add(edge_key(ring[i], ring[i + 1]))

            if any(document.get(k) for k in ("partition", "coastalSplit", "coastalMerges", "junctions")):
                all_sections.append({"receipt": entry["sha256"], "target": target, "status": "structuralEvidence",
                                     "kind": [k for k in ("partition", "coastalSplit", "coastalMerges", "junctions") if document.get(k)]})
        lock_edges = set().union(*locked.values())
        output = {"baseline": revision, "receiptCount": len(receipts), "current": current,
                  "scopes": {k: sorted(v) for k, v in scopes.items() if k}, "history": all_sections,
                  "sourceRoutes": {k: list(v.values()) for k, v in source_routes.items()},
                  "targets": {k: [[p, i, *value, edge_key(*rings(current[k]["geometry"])[p][0][i:i+2]) in lock_edges]
                                   for (p, i), value in sorted(v.items())] for k, v in selected.items()}}
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = inventory(args.repository, args.revision)
    with args.output.open("x", encoding="utf8") as stream:
        json.dump(output, stream, separators=(",", ":"))
    print(json.dumps({"receipts": output["receiptCount"], "targets": len(output["targets"]),
                      "currentObjects": len(output["current"]), "edges": sum(map(len, output["targets"].values())),
                      "records": dict(Counter(row["status"] if "status" in row
                          else "mapped" if row["matchedEdges"] == row["recordedEdges"]
                          else "partial" if row["matchedEdges"] else "unmapped" for row in output["history"]))}))


if __name__ == "__main__":
    main()
