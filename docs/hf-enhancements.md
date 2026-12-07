# Advisory AI & Hugging Face Pipeline Enhancements

This document describes three optional, portable capability modules shipped under `platform/pipeline/`
that accelerate parametric CAD revisions, photo + caliper reverse engineering, and organic/decorative
FDM parts—while preserving all deterministic verification (`verify.sh`, `mesh_verify.py`,
`verify-slice.sh`) and human approval (`APPROVED=1`, `CONFIRMED=1`) boundaries.

> **Authority rule:** Models and datasets may propose and critique. They may never attest,
> fabricate `provenance: measured`, or bypass deterministic geometry/slice checks.

## 1. Reactive Lower-Tier CAD Feedback (`platform/pipeline/feedback/`)
- **`worker_assist.py` (`strike1_hint`):** Automatically wired into `platform/pipeline/iterate.py`
  on Strike-1 failures (zero Turn-1 distraction, zero overhead on passing runs). Maps known OCCT /
  probe failure signatures (`BRep_API`, `faces_gt_z`, `SPEC_DRIFT`, `probe_fail`, `cylinder_lost`,
  `missed_cut`, `non_manifold`, `fillet_fail`) to concise <=15-line CadQuery fix recipes before
  Strike-2 triggers escalation.
- **`step_diff_summary.py`:** Deterministic OCCT STEP-vs-STEP boolean diff (`only_in_old_mm3`,
  `only_in_new_mm3`, `changed_bbox`, and per-box `fit_core_drift_mm3`).
- **`feature_inventory.py`:** Extracts solids/shells/faces and deduplicated coaxial cylinder/bore
  inventories (`radius_mm`, canonical `axis`, `center_mm`, `height_mm`) plus revision diffing.
- **`checked_cut.py`:** Volume-verified CadQuery cut guard raising `MissedCutError` with
  `solid_bbox` vs `tool_bbox` when a boolean cut removes zero material.

## 2. Private Vision Reverse-Engineering Helpers (`platform/pipeline/vision_re/`)
- **`re_intake.py`:** Sends 1–6 workshop photos + partial human caliper notes strictly to a
  **local/LAN OpenAI-compatible vision endpoint** (refuses non-private/cloud hosts in code via
  `assert_local_or_lan_url()`). Emits `spec.draft.yaml` (`kind: prototype`) and
  `measurement_checklist.md`. `sanitize_provenance()` deterministically downgrades any
  model-generated `measured` tag that is not in the human-supplied caliper list.
- **`deviate_mask.py`:** Projects declared 3D `deviations[].roi_mm` (or `reference: deviate`
  dimensions) from `spec.yaml` through orthographic view axes (`front`, `top`, `side`) into
  render-pixel `--exclude x0,y0,x1,y1` boxes so deliberate FDM deviations do not skew photo fits.
- **`mask_backend.py`:** Pluggable silhouette extractor (`sam2` using pinned Apache-2.0
  `facebook/sam2.1-hiera-tiny`, `mask_file`, or legacy RGB `threshold`) plus COLMAP binary mask
  export.

## 3. Hybrid Organic Sculpt + Exact CAD Mount (`platform/pipeline/organic/`)
Separates artistic form from precision mechanical interfaces:
1. **Commercial-clean sculpt generation (`run_hf_sculpt_job.py` + `assets.yaml`):**
   - Enforces `tier == commercial_ok` and 40-hex commit pins before launching any ephemeral
     scale-to-zero Hugging Face Job (`<= 15m` hard cap, allowed single-GPU flavors only).
   - Blocks private donor photo directories and quarantines models with non-commercial upstream
     dependencies (e.g., `TRELLIS.2-4B` depends on `CC-BY-NC` `RMBG-2.0` + gated DINOv3;
     `microsoft/TRELLIS-image-large` v1 + `wgsxm/PartCrafter` + `Ruicheng/moge-2-vitl-normal` +
     `segmind/SSD-1B` are clean MIT / Apache-2.0).
2. **Local CPU print-prep & exact mount merge (`prep_sculpt.py`, `screen_organic.py`, `merge_mount.py`, `depth_to_relief.py`):**
   - Uniformly scales, optionally runs headless Blender voxel remeshing, clips a dead-flat bed face
     (`z = 0`) and optional wall-back plane, strips detached floating specks via
     largest-component filtering, screens overhang angles (`>45°`/`>55°`/`>65°`) and bed contact,
     cuts exact CadQuery/manifold3d hardware mounts (wall cleat receivers, insert bosses, deboss
     stamps), and verifies the final STL through `platform/pipeline/verify/mesh_verify.py`
     (`geometry_kind: implicit-mesh`) + box probes.
