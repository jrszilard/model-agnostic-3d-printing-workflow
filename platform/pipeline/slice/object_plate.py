#!/usr/bin/env python3
"""object_plate.py — one slicer object per physical piece, so the printer can cancel ONE piece.

WHY THIS EXISTS
slice.sh hands PrusaSlicer a plate as ONE merged STL (see arrange.py: the 2.9.6 CLI slices only the
last of several inputs and `--merge` segfaults). One model is one object to the slicer, so the
G-code carries a single `M486` label and the printer's Cancel Object menu can only cancel
everything. On 2026-11-27 a six-piece plate lost its three small standing pieces at about 2 mm of a
30 mm print. The printer went on extruding in mid-air where they had stood, the string was carried
onto the good pieces, and the whole job had to be stopped: three sound pieces thrown away because
nothing could tell the printer to skip the lost ones. A running job's file cannot be edited.

WHAT IT DOES
The plate is split into its detached pieces (surface connectivity through shared edges, the same
rule the plate inventory counts by) and written as a 3MF with one named object per piece, vertices
kept where they are. Measured on PrusaSlicer 2.9.6: the CLI slices such a project as ONE plate with
no `--merge`, and with the vendor profiles' `gcode_label_objects = firmware` it writes

    M486 S0 / M486 A<name> / M486 S-1      once per piece, before the print
    M486 S<n> ... M486 S-1                 round that piece's moves in every layer

The labels are the slicer's own, not a post-hook's guess at which move belongs to which piece. That
matters: Buddy firmware 8.0.0 makes every G0/G1/G2/G3 a no-op while the current object is cancelled
(gcode.cpp get_destination_from_command, G0_G1.cpp, G2_G3.cpp), so a block is only safe to skip if
it sets its own X, Y and Z before it deposits and ends in the retraction state it began in. The
slicer writes blocks that way; verify/object_labels_check.py reads the G-code back and refuses a
file whose blocks do not.

Names are what the person reads on the printer's screen, so they come from the plate inventory when
the plate directory has one (`D03`, `CLIP-1`, `CLIP-2`: the catalogued ID, numbered when repeated);
otherwise `P1`, `P2`, ... The firmware keeps names for the first 16 objects, 32 characters each,
and can cancel up to 1024; past the 16th a piece shows as a number.

A 3MF keeps its own coordinates (an STL is centred by the slicer), so slice.sh passes `--center`
with the bed centre, exactly as it does for a colour plate. The centred group is the same plate the
merged STL would have been.

Commands:
  build  --out <objects.3mf> --map <objects.json> [--plate-dir <dir>] <plate.stl>
         Exit 0 and both files written when the plate has two or more pieces. Exit 0 with NO files
         when it has one (there is nothing to cancel separately; slice.sh then slices as before).
  names  <objects.json>      print index and name per line

Exit codes: 0 ok · 2 usage · 3 bad input (unreadable or empty STL, more pieces than the firmware tracks)
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys
import zipfile
from pathlib import Path

HERE = os.path.dirname(os.path.realpath(__file__))
_spec = importlib.util.spec_from_file_location("colour_plate", os.path.join(HERE, "colour_plate.py"))
cp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cp)

SCHEMA = 1
NAME_MAX = 32      # marlin_vars_t::CANCEL_OBJECT_NAME_LEN, Buddy firmware 8.0.0
NAMED = 16         # marlin_vars_t::CANCEL_OBJECTS_NAME_COUNT: only these show a name on the screen
TRACKED = 1024     # buddy::CancelObject::max_object_count
UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")   # M486.cpp: "Spaces in name can get consumed by meatpack"


def split(faces):
    """Faces grouped into detached pieces: connected through shared edges (inventory_geometry.connected)."""
    parent = list(range(len(faces)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    edges = {}
    for i, (a, b, c) in enumerate(faces):
        for x, y in ((a, b), (b, c), (c, a)):
            key = (x, y) if x < y else (y, x)
            other = edges.setdefault(key, i)
            if other != i:
                ra, rb = root(i), root(other)
                if ra != rb:
                    parent[ra] = rb
    groups = {}
    for i in range(len(faces)):
        groups.setdefault(root(i), []).append(i)
    return list(groups.values())


def bbox(verts, faces, group):
    used = {v for i in group for v in faces[i]}
    lo = [min(verts[v][k] for v in used) for k in range(3)]
    hi = [max(verts[v][k] for v in used) for k in range(3)]
    return lo + hi


def catalogued(plate_dir, meshes):
    """The inventory's ID for each piece, or None: only when the plate directory carries a request
    and a catalog and numpy is here. A piece the catalog cannot place gets a position name; whether
    that is acceptable is the inventory gate's verdict, not this script's."""
    if not plate_dir:
        return [None] * len(meshes), "position (no plate directory given)"
    if not all(os.path.isfile(os.path.join(plate_dir, n)) for n in ("plate-request.json", "inventory-catalog.json")):
        return [None] * len(meshes), "position (no plate inventory in the output directory)"
    try:
        pipeline = str(Path(HERE).parent)
        for extra in (pipeline, os.path.join(pipeline, "verify")):
            if extra not in sys.path:
                sys.path.insert(0, extra)
        import numpy as np
        import plate_inventory
        from inventory_geometry import same_mesh, stl

        _, _, sources = plate_inventory.inputs(Path(plate_dir))
        catalog = {k: stl(Path(ref).read_bytes()) for k, ref in sources.items()}
        ids = []
        for mesh in meshes:
            arr = np.array(mesh, dtype=float)
            hits = [k for k, a in catalog.items() if same_mesh(a, arr)]
            ids.append(hits[0] if len(hits) == 1 else None)
        return ids, "inventory catalog"
    except Exception as error:  # noqa: BLE001 - naming is a convenience; never fail the slice on it
        return [None] * len(meshes), "position (%s: %s)" % (type(error).__name__, error)


def name_pieces(ids):
    """Screen names in piece order: the ID, numbered when it repeats; P<n> for a piece with no ID."""
    total = {}
    for i in ids:
        if i:
            total[i] = total.get(i, 0) + 1
    seen, names, used = {}, [], set()
    for n, i in enumerate(ids, 1):
        if i:
            seen[i] = seen.get(i, 0) + 1
            raw = i if total[i] == 1 else "%s-%d" % (i, seen[i])
        else:
            raw = "P%d" % n
        name = UNSAFE.sub("_", raw)[:NAME_MAX] or "P%d" % n
        while name in used:                        # two IDs that sanitise alike
            tail = "~%d" % n
            name = name[: NAME_MAX - len(tail)] + tail
        used.add(name)
        names.append(name)
    return names


def build(out, map_path, plate, plate_dir=None):
    verts, faces = cp.read_stl(plate)
    if not faces:
        raise ValueError("no triangles in %s" % plate)
    groups = split(faces)
    boxes = [bbox(verts, faces, g) for g in groups]
    # Left to right, then front to back: a fixed order, so the same plate gets the same names.
    order = sorted(range(len(groups)), key=lambda i: (round(boxes[i][0], 2), round(boxes[i][1], 2), len(groups[i])))
    groups = [groups[i] for i in order]
    boxes = [boxes[i] for i in order]
    if len(groups) > TRACKED:
        raise ValueError("%d pieces; the firmware tracks %d" % (len(groups), TRACKED))
    for stale in (out, map_path):
        if os.path.exists(stale):
            os.remove(stale)
    if len(groups) < 2:
        return {"pieces": []}
    meshes = [[[verts[v] for v in faces[i]] for i in g] for g in groups]
    ids, source = catalogued(plate_dir, meshes)
    names = name_pieces(ids)
    resources, items, cfg = [], [], ['<?xml version="1.0" encoding="UTF-8"?>\n<config>']
    for n, group in enumerate(groups, 1):
        local, vs, fs = {}, [], []
        for i in group:
            face = []
            for v in faces[i]:
                if v not in local:
                    local[v] = len(vs)
                    vs.append(verts[v])
                face.append(local[v])
            fs.append(tuple(face))
        resources.append('<object id="%d" type="model"><mesh><vertices>' % n
                         + "".join('<vertex x="%.5f" y="%.5f" z="%.5f"/>' % v for v in vs)
                         + "</vertices><triangles>"
                         + "".join('<triangle v1="%d" v2="%d" v3="%d"/>' % f for f in fs)
                         + "</triangles></mesh></object>")
        items.append('<item objectid="%d"/>' % n)
        cfg.append('<object id="%d" instances_count="1"><metadata type="object" key="name" value="%s"/>'
                   '<volume firstid="0" lastid="%d"><metadata type="volume" key="name" value="%s"/>'
                   '<metadata type="volume" key="volume_type" value="ModelPart"/></volume></object>'
                   % (n, names[n - 1], len(fs) - 1, names[n - 1]))
    cfg.append("</config>")
    model = ('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US" '
             'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources>'
             + "".join(resources) + "</resources><build>" + "".join(items) + "</build></model>")
    tmp = out + ".tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", cp._CT)
        z.writestr("_rels/.rels", cp._RELS)
        z.writestr("3D/3dmodel.model", model)
        z.writestr("Metadata/Slic3r_PE_model.config", "".join(cfg))
    os.replace(tmp, out)
    with open(plate, "rb") as stream:
        plate_sha = hashlib.sha256(stream.read()).hexdigest()
    with open(out, "rb") as stream:
        project_sha = hashlib.sha256(stream.read()).hexdigest()
    data = {
        "schema": SCHEMA,
        "plate_sha256": plate_sha,
        "project_sha256": project_sha,
        "named_from": source,
        "pieces": [{"object": n, "name": names[n], "part_id": ids[n], "triangles": len(groups[n]),
                    "bbox": [round(c, 4) for c in boxes[n]]} for n in range(len(groups))],
    }
    tmp = map_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=1, sort_keys=True)
        stream.write("\n")
    os.replace(tmp, map_path)
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(prog="object_plate.py")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("--out", required=True)
    b.add_argument("--map", required=True)
    b.add_argument("--plate-dir")
    b.add_argument("plate")
    n = sub.add_parser("names")
    n.add_argument("map")
    args = parser.parse_args(argv)
    try:
        if args.command == "names":
            with open(args.map, encoding="utf-8") as stream:
                for piece in json.load(stream)["pieces"]:
                    print("%d %s" % (piece["object"], piece["name"]))
            return 0
        data = build(args.out, args.map, args.plate, args.plate_dir)
    except (OSError, ValueError, KeyError) as error:
        print("object_plate: %s" % error, file=sys.stderr)
        return 3
    pieces = data["pieces"]
    if not pieces:
        print("piece labels: one piece on the plate, nothing to cancel separately; sliced as one object")
        return 0
    print("piece labels: %d pieces, named from %s" % (len(pieces), data["named_from"]))
    for piece in pieces:
        x0, y0, _, x1, y1, z1 = piece["bbox"]
        print("  %2d  %-*s  %6.1f x %6.1f x %5.1f mm at (%.1f, %.1f)"
              % (piece["object"], max(len(p["name"]) for p in pieces), piece["name"],
                 x1 - x0, y1 - y0, z1, (x0 + x1) / 2, (y0 + y1) / 2))
    if len(pieces) > NAMED:
        print("  note: the printer shows names for the first %d objects; the rest appear as numbers" % NAMED)
    return 0


if __name__ == "__main__":
    sys.exit(main())
