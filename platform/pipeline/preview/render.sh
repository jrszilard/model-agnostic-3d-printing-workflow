#!/usr/bin/env bash
# render.sh — render the REAL exported STL to review views or a model-input view pack.
# Usage: render.sh [--profile review-5|zero-to-cad-8] <part.stl> <outdir>
set -euo pipefail
# shellcheck source=../stamp.sh
. "$(dirname "$(readlink -f "$0")")/../stamp.sh"
PROFILE=review-5
if [ "${1:-}" = --profile ]; then PROFILE=${2:?--profile needs a value}; shift 2; fi
case "$PROFILE" in review-5|zero-to-cad-8) ;; *) echo "unknown render profile: $PROFILE" >&2; exit 2;; esac
STL=${1:?stl}; OUT=${2:?outdir}; mkdir -p "$OUT"
OSC=${OPENSCAD:-openscad}

# ONE canonicalisation per render, here, before anything reads the STL. It used to happen six
# times and all six ran too LATE: geom_id and geom_sha each run canon_stl (stamp.sh:23-24),
# write_stamp calls both, :106 calls geom_id again, and plan-drawing.py redid it once per view
# -- so the five views below were rendered from the PRE-canonical bytes the stamp at :105 then
# says they depict. c14n_stl.py:48-51 rewrites its input IN PLACE and non-atomically
# (open(path,'wb'), no temp+rename): polling a 3.5 MB STL through that rewrite catches it at
# 0 bytes on every run, so any reader that overlaps it -- a sibling drawing, or these five
# OpenSCAD views once they are parallelised -- hashes or renders a truncated file. A freshly
# exported STL is the normal input here (bench.sh:66-70 canonicalises at the COMMIT gate exactly
# because every part README documents running the exporter directly), so it is not hypothetical.
canon_stl "$STL" || :   # non-fatal as before: the old calls sat inside $( ), where set -e stops
                        # at the subshell and the render carried on regardless
canon_stl(){ :; }       # canonical for the rest of the run. write_stamp still hashes the file
                        # itself, so identity still travels with the bytes (stamp.sh:11-13) --
                        # only the re-normalisation of bytes it cannot change is dropped.
b=$(basename "${STL%.stl}")
tmp=$(mktemp --suffix=.scad)
trap 'rm -f "$tmp"' EXIT
printf 'import("%s");\n' "$(readlink -f "$STL")" > "$tmp"

if [ "$PROFILE" = zero-to-cad-8 ]; then
    # Zero-to-CAD publishes the model-facing contract as eight 256px renders: four upper/front
    # quadrants and four lower/rear quadrants. It does not publish exact camera matrices. This
    # versioned local profile therefore pins the observed convention (45-degree azimuth, 90-degree
    # steps; +55/-55 degree elevation) without claiming pixel identity with private training code.
    # Keep the order stable: image_0..3 upper, image_4..7 lower.
    # Eight independent renders; same per-PID discipline as the review-5 set below. The manifest
    # step that follows already refuses a missing or zero-byte view, so a failed render cannot
    # reach the JSON -- but collect the statuses anyway so the diagnosis names the render, not the
    # manifest.
    _angles=(45 135 225 315)
    _index=0
    _z2c_pids=()
    for _tilt in 55 125; do
        for _azimuth in "${_angles[@]}"; do
            "$OSC" -o "$OUT/${b}_image_${_index}.png" --imgsize=256,256 --viewall --autocenter \
                --camera="0,0,0,$_tilt,0,$_azimuth,0" --colorscheme=Tomorrow "$tmp" &
            _z2c_pids+=("$!")
            _index=$((_index + 1))
        done
    done
    _z2c_rc=0
    for _p in "${_z2c_pids[@]}"; do wait "$_p" || _z2c_rc=1; done
    [ "$_z2c_rc" = 0 ] || { echo "render.sh: a zero-to-cad view failed to render" >&2; exit 1; }
    python3 - "$STL" "$OUT" "$b" <<'PY'
import hashlib, json, os, sys
stl, out, stem = sys.argv[1:]
angles = [(55, a) for a in (45, 135, 225, 315)] + [(125, a) for a in (45, 135, 225, 315)]
def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()
views = []
for index, (tilt, azimuth) in enumerate(angles):
    path = os.path.join(out, "%s_image_%d.png" % (stem, index))
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        raise SystemExit("renderer did not produce a non-empty view: " + path)
    views.append({
        "index": index, "path": os.path.basename(path), "sha256": digest(path),
        "camera": {"rotation_x_deg": tilt, "rotation_z_deg": azimuth},
        "hemisphere": "upper-front" if index < 4 else "lower-rear",
    })
manifest = {
    "schema": 1,
    "profile": "zero-to-cad-8-v1",
    "source_stl": {"path": os.path.realpath(stl), "sha256": digest(stl)},
    "image_size": [256, 256],
    "views": views,
    "compatibility": {
        "dataset": "ADSKAILab/Zero-To-CAD-1m",
        "dataset_revision": "09dbd1805a5e73a2757f380b93042b8089cd4f3f",
        "published_contract": "four front-facing plus four rear-facing 256x256 renders",
        "exact_upstream_camera_matrices_published": False,
    },
    "authority": "model input only; no dimensional, fit, or fabrication approval",
}
with open(os.path.join(out, stem + ".zero-to-cad-8.json"), "w", encoding="utf-8") as stream:
    json.dump(manifest, stream, indent=2, sort_keys=True)
PY
    rm -f "$tmp"; trap - EXIT
    echo "rendered $OUT/${b}_image_{0..7}.png (zero-to-cad-8-v1)   [geom $(geom_id "$STL")]"
    exit 0
fi

# FIVE views, not three. iso/top/front cannot show a back face, and on 2026-08-11 that cost a
# print: LFB2's debossed label was mirrored and read backwards (commit 7a9f08c) -- a defect that
# lives entirely on the surface no camera was pointed at. The two added angles are the ones
# agentcad settled on for agent self-review: an orthographic BACK (catches mirrored lettering) and
# a second ISO from the opposite quadrant (catches geometry hiding behind the near face).
# Camera is translate_xyz, rot_xyz, dist -- rot_z + 180 is the opposite side.
# The five are independent OpenSCAD processes reading one .scad, and 93% of each is fixed
# process+GL startup, so serially they cost 687 ms to do ~50 ms of drawing. Safe to overlap only
# because the canonicalisation above now happens ONCE and BEFORE them: while plan-drawing.py still
# rewrote the STL in place per view, five concurrent readers of that file was a race, not a saving.
#
# Each PID is waited INDIVIDUALLY. A bare `wait` returns the status of the last job only, and under
# `set -e` the serial version aborted before write_stamp on a failed view -- with a bare wait the
# script would sail on and stamp a preview set that is missing an image, which handoff.sh:186-192
# then accepts on the stamp's geom= alone because it never opens the PNGs.
render_view(){ "$OSC" -o "$OUT/${b}_$1.png" --imgsize=800,600 --viewall --autocenter \
                     --camera="0,0,0,$2,0,$3,0" --colorscheme=Tomorrow "$tmp"; }
_view_pids=()
render_view iso       55  25  & _view_pids+=("$!")   # front-right
render_view iso_back  55  205 & _view_pids+=("$!")   # back-left  (25 + 180)
render_view top        0   0  & _view_pids+=("$!")
render_view front     90   0  & _view_pids+=("$!")
render_view back      90 180  & _view_pids+=("$!")
_view_rc=0
for _p in "${_view_pids[@]}"; do wait "$_p" || _view_rc=1; done
rm -f "$tmp"; trap - EXIT
if [ "$_view_rc" != 0 ]; then
    echo "render.sh: a view failed to render — refusing to stamp an incomplete preview set" >&2
    exit 1
fi
# Stamp: these PNGs depict THESE bytes. handoff.sh refuses if the plate was sliced from others.
# Also remove any legacy *_labelled.png / *_labelled.stamp / *.labels.json / *.labelmap.json left
# over from older renders so stale face-ID wireframes never clutter preview/ or consume tokens.
rm -f "$OUT/${b}"_{top,front,side}_labelled.png \
      "$OUT/${b}"_{top,front,side}_labelled.stamp \
      "$OUT/${b}"_{top,front,side}.labels.json \
      "$OUT/${b}.labelmap.json"
write_stamp "$OUT/${b}.stamp" "$STL" "views=${b}_iso.png ${b}_iso_back.png ${b}_top.png ${b}_front.png ${b}_back.png"
echo "rendered $OUT/${b}_{iso,iso_back,top,front,back}.png   [geom $(geom_id "$STL")]"
