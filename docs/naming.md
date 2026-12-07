# Naming — one-pager

Enforced summary of the naming convention. Full rationale, examples, and the migration table live in
`docs/superpowers/specs/2026-07-07-naming-convention-design.md` — read that for the "why."

## Identity model (4 levels)
| Level | Form | Example |
|---|---|---|
| Repo / venture | `<repo>:` (omitted in-repo) | `3d-printing:`, `car-parts:` |
| Category | kebab folder | `vent`, `clips`, `tools` |
| Part | `category/[qualifier-]thing` | `vent/k1c-elbow` |
| Component | `part:component` (chat/prose only — never a filename) | `k1c-elbow:filter-collar` |

Qualifiers (`printer`, `duct`, `mounts`, `fan`, …) are `spec.yaml` fields — deep context, NOT part of the name.

## Canonical part name — `category/[qualifier-]thing`
- Lowercase **kebab-case** everywhere (dirs, part names, file stems). No `Caps`, no `snake_case`, no `build_` prefix.
- One distinguishing qualifier + the noun; must be **self-documenting enough to stand alone as a filename**
  (files get detached — copied to `build/`, sent to the printer, shared).
- Exact dims/model/duct size → `spec.yaml` qualifier fields, never the name.

## Chat handle
- The shortest unambiguous form — usually the noun (`elbow`, `fan-adapter`).
- **Auto-qualify on collision:** the moment a second one exists, expand to the distinguishing qualifier
  (`k1c-elbow` vs `e30-elbow`). Uniqueness enforced by `parts/index.yaml`.

## Component handle — `part:component`
- Kebab, namespaced under the part: `k1c-elbow:filter-collar`, `window-fan-adapter:bolt-pattern`.
- No own geometry file — a named region of the part, listed in the spec, referenced by coupons/QA.

## Human-first version grammar (REQUIRED for new and revised work)

One universal version ladder replaces ad-hoc session acronyms (`fa`, `kc`, `ol`, `td`, `sf`, `sc`,
`tr`, `c1pf`, `k72b`) everywhere humans read, write, or point an LLM to a model:

| Form | Meaning | Example |
|---|---|---|
| `<handle> v<N> (<short-slug>)` | **Geometry revision** (increments when CAD changes) + 2–3 word human memory tag | `rack-riser v3 (open-coral-52mm)` |
| `<handle> v<N>a`, `v<N>b`, `v<N>c` | **Side-by-side variants** tested on the same plate (winner becomes `v<N+1>`) | `mirror-cover v3a (tight-clip)` |
| `<handle> v<N>.p<M>` | **Print / slice attempt** of the *same* geometry (re-slicing never bumps `v<N>`) | `rack-riser v3.p2 (petg-nobrim)` |

**Rules for all models and humans:**
- **Never invent opaque 2–4 letter prefixes** (`FA23`, `KC6`, `OL1`, `TD1`, `SF1`, `SC6`, `TR7`,
  `K72B`, `R104`) as folder names, titles, build dirs, or chat handles for new parts. Use plain
  English words + `vN` (`rack-key v2 (four-clip-braces)`).
- **Keep legacy codes as aliases only:** when backfilling active parts, preserve existing folder
  paths and record old codes (`fa23`, `kc6`, `r104`, `k72b`, `gd7`) under `legacy_code` in
  `<part>/versions.yaml` so both old and new names resolve deterministically without breaking
  catalog links or `source_dependencies`.
- **New version vs. coupon vs. new folder (3-way rule):**
  1. **Same physical piece evolving over time** (fit tweak, wall thickness, clip-off braces,
     fillet) → **same folder, increment `vN`**.
  2. **Test coupon for one feature of a part** → **inside the part** at
     `parts/<cat>/<part>/coupons/<feature>/` (preferred over spawning sibling `-coupon` folders).
  3. **Distinct physical piece in an assembly** → plain-role name (`kitchenaid-rack-riser`,
     `kitchenaid-rack-key`, `kitchenaid-rack-holder`), **never** version/dimension codes in the
     folder name.

## Physical part marking (decoupled from human names)

The bed-face deboss mark is a **tiny engraving shorthand** — never let it hijack folder names,
titles, or chat handles:

| Place | Form | Example |
|---|---|---|
| **Debossed on the part's bed face** | Short UPPERCASE version mark (`V<N>` or `V<N><A/B>`) | `V4`, `V4B` |
| Generator `VARIANTS` dict | Matches the short mark or variant slug | `"V4B": dict(...)` |
| Human ledger (`<part>/versions.yaml`) | Maps `v4b` ↔ deboss `V4B` ↔ memory slug ↔ commit/geom/QA | `id: v4b`, `deboss: V4B`, `slug: four-clip-braces` |
| Optional STL variant filename | `<part>--v4b-<slug>.stl` (or primary `<part>.stl`) | `rack-key--v4b-four-clip-braces.stl` |

The deboss is cut with `parts/_lib/deboss.py` (mirror-in-XZ so it reads when flipped;
cut from a plain primitive BEFORE fusing into complex solids; start 0.2mm below the
face). New parts MUST include it — when a pile of prints sits on the desk, the bottom face maps
straight back to `<part>/versions.yaml` and `<part>/VERSIONS.png`.

**Physical legibility baseline (LD6 / R5 evidence):** where the face permits, use `legible_deboss`:
6mm DejaVu Sans Bold with a true 1.0mm recess (`legible_deboss` enforces full XY containment and
full recess depth on the declared face for any label length, including short `V4`/`V4B` marks;
`stencil_deboss` scales its 95% cut-volume check to the actual glyphs). R4's 3mm regular text at a
shallow recess was nearly unreadable. A smaller part may use smaller text only with its own
physical legibility evidence. A duplicate normal-reading top-face mark is allowed for handling,
but never replaces the authoritative mirrored bed-face mark.

## Version lineup & visual recall (`versions.yaml` + `VERSIONS.png`)

Every active or iterated part maintains a small, Git-tracked **`<part>/versions.yaml`** ledger
(plural — deliberately distinct from any downstream catalog `version.yaml`) managed by
`platform/pipeline/versions.py` (consumer wrapper: `scripts/platform/versions.sh`):

- **Terminal lookup:** `scripts/platform/versions.sh list <part>` (or `--match <family>`) prints a
  plain-English table (`vN`, memory slug, status, date, deboss, legacy alias, commit/geom);
  `versions.sh show <part> <vN|slug|legacy>` and `versions.sh resolve <query>` resolve any
  non-latest version to exact Git/file pointers.
- **Visual contact sheet:** `scripts/platform/versions.sh render <part>` stitches a grid of iso
  thumbnails at **`<part>/VERSIONS.png`** (with compact cached thumbnails in `<part>/.versions/`).
  Both `VERSIONS.png` and `.versions/` sit **outside `preview/`** and are **git-ignored** so they
  never bloat Git, dirty `version_line()`, or collide with `handoff.sh`'s `preview/*.png` stamp
  check.
- **Milestone cadence:** `render.sh` stays pure during `iterate.sh` / subagent compile loops;
  record meaningful candidates explicitly with `versions.sh record <part> --slug <words>`.

## Build tree
`build/` mirrors the part hierarchy, never a flat dump:

- **Single-part plate** → `build/<category>/<part-id>/<slug>/`
  (e.g. `build/lighting/bottle-lamp-carrier/c3c/`)
- **Multi-part plate** → `build/plates/<slug>/` (e.g. `build/plates/base-plus-stopper/`)
  - Slicing experiments that retain the same part geometry nest beneath that plate as
    `support-variants/<strategy>/` (with a README recording settings, result, and status);
    they are not new part variants or upload candidates.
- Anything unidentifiable from older sessions → `build/_legacy/`

## The rule: `:` is chat-only, NEVER in a path
`:` is illegal in Windows filenames, is the legacy macOS path separator, trips `scp`/`rsync`/`PATH`, and
is ambiguous in YAML (`foo:bar` scalar vs `foo: bar` mapping). On disk, components appear only as:
- **bare names** in `spec.yaml` — `components: [filter-collar, k1c-notches]` (no `part:` prefix — implicit
  inside the part's own spec), or
- the **`--` variant form** if a component ever needs its own file — `k1c-elbow--coupon-filter-collar.stl`.

## File & artifact naming
- **Stem = the canonical part name:** `k1c-elbow.scad`, `k1c-elbow.py`, `k1c-elbow.stl`, `k1c-elbow.step`.
- **Variants** append `--` from a controlled vocabulary:
  - `--coupon-<region>` (`k1c-elbow--coupon-base`, `window-fan-adapter--coupon-face`)
  - `--print` / `--print-<orientation>` (orientation baked into the STL)
  - `--test-<what>` (`window-fan-adapter--test-thread`)
- **Build outputs:** `build/<part>[--variant]/` holds `plate_1.gcode`, `plate.3mf`, previews,
  `verify_slice.txt`, `verify_report.txt`. G-code shipped to the printer = `<part>[--variant].gcode` —
  never `Unnamed`, never an embedded space.
