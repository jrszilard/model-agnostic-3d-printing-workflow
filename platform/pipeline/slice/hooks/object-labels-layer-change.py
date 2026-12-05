#!/usr/bin/env python3
"""Move each layer change's label switch ahead of the travel, so the piece printed last in a layer can be cancelled.

For plates sliced with `slice.sh --label-pieces` (slice/object_plate.py). PrusaSlicer 2.9.6 labels a
piece's moves `M486 S<n> ... M486 S-1`, and inside a layer it switches the label BEFORE the travel
to the next piece. At a layer change it does not: the retract and the travel to the new layer's
first piece are written first and the label switch after them,

    ...last line of piece 5        <- still under M486 S5
    ;LAYER_CHANGE
    G1 E-.7 F2700                  retract
    G1 X242.333 Y65.541 Z.2 F21000 (where the nozzle already is)
    G1 X161.752 Y66.714 Z1.607     the travel, lifting
    G1 X22.208 Y68.746 Z1.7
    M486 S-1
    M486 S2                        <- piece 2 starts here
    G1 Z.4 F720
    G1 E.7 F1500                   unretract

A filament that wipes (Generic PETG @COREONE HF0.4: filament_wipe = 1, 20% retracted in place and
the rest on the wipe) puts a wipe between the retract and the travel:

    ;LAYER_CHANGE
    G1 E-.16 F2700                 20% in place
    ;WIPE_START
    G1 F16800
    G1 X218.464 Y65.865 E-.10472   the wipe, back along piece 5's last line
    G1 X219.093 Y65.236 E-.13634
    ;WIPE_END
    G1 E-.29479 F2700              the rest, when the wipe was too short to carry it
    G1 X219.093 Y65.236 Z.4 F21000 (where the nozzle already is)
    G1 X179.569 Y135.468 Z1.807    the travel

so that travel belongs to the piece that was printed LAST in the old layer. Buddy firmware 8.0.0
makes every G0-G3 of a cancelled object a no-op (G0_G1.cpp, G2_G3.cpp). Cancel piece 5 and the
travel never happens: piece 2 unretracts wherever the nozzle last was and draws its first line from
there, across the plate at print height, once a layer. Measured 2026-11-27 on a six-piece plate
sliced as objects: verify/object_labels_check.py --simulate found 149 such starts in 149 layer
changes for that one piece and none for the other five.

The fix moves two label lines and no motion: at each layer change the first `M486 S...` after it
(with the `M486 S<n>` that follows an `S-1`) goes to just before the first move that actually leaves
the old position. The retract and the restated position stay with the old piece (skipped with it,
which is right: its unretract was skipped too); the travel belongs to the new piece, as it does
inside a layer. With no object cancelled the printer does exactly what it did before: `M486` only
names the current object.

A wipe is part of the retract, not the travel: it retraces the old piece, so moves between
`;WIPE_START` and `;WIPE_END` never count as leaving. Until 2026-12-05 they did, and the label landed
inside the wipe, splitting the retraction between two pieces' blocks: object_labels_check.py refused
929 blocks of a five-piece PETG plate (one switch in each of its 465 wiping layer changes), which is
why labelled PETG plates were sliced with `--set filament_wipe=0`.

Fails closed: a layer change whose travel passes a deposit before the label, or one it cannot
read, is refused rather than guessed at. Idempotent. A file with one object or none is left alone.
object_labels_check.py is the proof that the result can be cancelled piece by piece.
"""
from __future__ import annotations

import re
import sys

PARAM = re.compile(r"([XYZEIJR])([-+]?(?:\d+(?:\.\d*)?|\.\d+))")
MOVES = ("G0", "G1", "G2", "G3")


def _code(line):
    code = line.partition(";")[0].strip()
    cmd, _, tail = code.partition(" ")
    return cmd, tail.strip()


def _select(tail):
    """The object index of an `M486 S<n>` tail, else None (a name or another parameter)."""
    if not tail.startswith("S"):
        return None
    try:
        return int(tail[1:].split()[0])
    except (ValueError, IndexError):
        raise RuntimeError("unreadable object label: M486 %s" % tail)


def relabel(lines):
    """-> (new lines, layer changes seen under a piece's label, label switches moved)"""
    objects = {s for s in (_select(t) for c, t in map(_code, lines) if c == "M486") if s is not None and s >= 0}
    if len(objects) < 2:
        return lines, 0, 0
    out, x, y, z, cur = [], None, None, None, None
    seen = moved = 0
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if line.strip() == ";LAYER_CHANGE" and cur is not None and cur >= 0:
            seen += 1
            px, py, pz = x, y, z
            first = label = fed = None
            wiping = False
            j = i + 1
            while j < n:
                cmd, tail = _code(lines[j])
                mark = lines[j].strip()
                if cmd == "M486" and _select(tail) is not None:
                    label = j
                    break
                if mark == ";WIPE_START":
                    wiping = True
                elif mark == ";WIPE_END":
                    wiping = False
                if mark == ";LAYER_CHANGE":
                    # The whole layer printed under the current label with no switch: only this piece is left
                    # (a tall piece's tail).  Its travel already belongs to it; nothing to move.  The labels
                    # gate still proves every move lies on its own piece.
                    break
                if cmd in MOVES:
                    args = {k: float(v) for k, v in PARAM.findall(tail)}
                    if wiping and args.get("E", 0.0) > 0:
                        raise RuntimeError("line %d: material fed inside a wipe at a layer change; refusing to relabel it" % (j + 1))
                    leaves = not wiping and any(k in args and (p is None or abs(args[k] - p) > 1e-9)
                                                for k, p in (("X", px), ("Y", py), ("Z", pz)))
                    if args.get("E", 0.0) > 0 and first is not None and fed is None:
                        fed = j
                    if leaves and first is None:
                        first = j
                    px, py, pz = args.get("X", px), args.get("Y", py), args.get("Z", pz)
                elif cmd in ("G28", "G92") and any(a[:1] in "XYZ" for a in tail.split()):
                    raise RuntimeError("line %d: %s inside a layer change; refusing to relabel it" % (j + 1, cmd))
                j += 1
            if label is not None and _select(_code(lines[label])[1]) == -1:
                nxt = _code(lines[label + 1]) if label + 1 < n else ("", "")
                after = _select(nxt[1]) if nxt[0] == "M486" else None
                if after is None or after < 0:
                    label = None        # the current piece's block just ends (end of print): not a switch
            if label is not None and fed is not None and fed < label:
                raise RuntimeError("line %d: material is fed between a layer change's travel and its label; "
                                   "this layout is not known, refusing to relabel it" % (fed + 1))
            if label is not None and first is not None and first < label:
                take = [label]
                nxt = _code(lines[label + 1]) if label + 1 < n else ("", "")
                follows = _select(nxt[1]) if nxt[0] == "M486" else None
                if _select(_code(lines[label])[1]) == -1 and follows is not None and follows >= 0:
                    take.append(label + 1)                      # `M486 S-1` then `M486 S<n>`: they travel together
                block = lines[i:first] + [lines[k] for k in take] + lines[first:label]
                lines = lines[:i] + block + lines[take[-1] + 1:]
                moved += 1
        cmd, tail = _code(lines[i])
        if cmd == "M486":
            sel = _select(tail)
            if sel is not None:
                cur = sel
        elif cmd in MOVES:
            args = {k: float(v) for k, v in PARAM.findall(tail)}
            x, y, z = args.get("X", x), args.get("Y", y), args.get("Z", z)
        out.append(lines[i])
        i += 1
    return out, seen, moved


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: object-labels-layer-change.py <gcode>", file=sys.stderr)
        return 2
    try:
        with open(argv[0], encoding="utf-8", errors="surrogateescape") as stream:
            lines = stream.readlines()
        new, seen, moved = relabel(list(lines))
        if sorted(new) != sorted(lines):
            raise RuntimeError("internal: the relabelled file is not the same lines in a new order")
        if moved:
            with open(argv[0], "w", encoding="utf-8", errors="surrogateescape") as stream:
                stream.writelines(new)
        if not seen:
            print("fewer than two labelled objects, or no layer change under a label; nothing to do")
        else:
            print("label switch moved ahead of the travel at %d of %d layer changes (%d already in place)" % (moved, seen, seen - moved))
    except (OSError, RuntimeError) as exc:
        print("FAIL:", exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
