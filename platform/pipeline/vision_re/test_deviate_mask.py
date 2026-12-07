"""Unit tests for Track B3 deviate ROI -> photoref exclusion-box projection."""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import deviate_mask as pm  # noqa: E402

# Shared fixture: STL spans X 0..10 mm, Y 0..20 mm, Z 0..40 mm.
STL_MIN = (0.0, 0.0, 0.0)
STL_MAX = (10.0, 20.0, 40.0)
# cad_px_bbox = (px_xmin, px_xmax, px_ymin, px_ymax) -> X: 100..500, Y: 60..300
CAD_PX = (100.0, 500.0, 60.0, 300.0)


def proj(roi, view, stl_min=STL_MIN, stl_max=STL_MAX, cad_px=CAD_PX, **kw):
    return pm.project_roi_to_box(roi, view, stl_min, stl_max, cad_px, **kw)


class TestViewAxes(unittest.TestCase):
    def test_axes_mapping(self):
        self.assertEqual(pm.VIEW_AXES, {'front': (0, 2), 'top': (0, 1), 'side': (1, 2)})
        self.assertEqual(set(pm.VIEWS), {'front', 'top', 'side'})

    def test_unknown_view_raises(self):
        with self.assertRaises(ValueError):
            proj({'x': [0, 1], 'y': [0, 1], 'z': [0, 1]}, 'iso')


class TestProjection(unittest.TestCase):
    ROI = {'x': [2, 4], 'y': [0, 20], 'z': [10, 20]}

    def test_front_view(self):
        # front: image X <- STL X (0..10 mm -> 100..500 px, 40 px/mm)
        #        image Y <- STL Z, y_up=True inverts (0..40 mm -> 300..60 px, 6 px/mm)
        self.assertEqual(proj(self.ROI, 'front'), (180.0, 180.0, 260.0, 240.0))

    def test_top_view(self):
        # top: image X <- STL X (2..4 -> 180..260), image Y <- STL Y (0..20 -> 300..60)
        self.assertEqual(proj(self.ROI, 'top'), (180.0, 60.0, 260.0, 300.0))
        sub = {'x': [2, 4], 'y': [10, 15], 'z': [0, 40]}
        self.assertEqual(proj(sub, 'top'), (180.0, 120.0, 260.0, 180.0))

    def test_side_view(self):
        # side: image X <- STL Y (0..20 mm -> 100..500 px, 20 px/mm)
        #       image Y <- STL Z (inverted)
        roi = {'x': [0, 10], 'y': [5, 10], 'z': [0, 20]}
        self.assertEqual(proj(roi, 'side'), (200.0, 180.0, 300.0, 300.0))

    def test_y_up_false_inverts_vertical_axis(self):
        front = proj(self.ROI, 'front', y_up=True)
        down = proj(self.ROI, 'front', y_up=False)
        self.assertEqual(down, (180.0, 120.0, 260.0, 180.0))
        self.assertNotEqual(front[1], down[1])

    def test_flip_x_mirrors_horizontal_axis(self):
        flipped = proj(self.ROI, 'front', flip_x=True)
        normal = proj(self.ROI, 'front')
        # x range 2..4 mm maps 180..260 normally, 420..340 (sorted) when mirrored
        self.assertEqual(flipped, (340.0, 180.0, 420.0, 240.0))
        self.assertNotEqual(normal, flipped)
        # mirrored X coordinate is symmetric about CAD mask center (px_xmin + px_xmax = 600)
        self.assertAlmostEqual(flipped[0] + normal[2], CAD_PX[0] + CAD_PX[1])
        self.assertAlmostEqual(flipped[2] + normal[0], CAD_PX[0] + CAD_PX[1])

    def test_pad_expands_all_sides(self):
        norm = {'id': 'a', 'pad_mm': 0.0, 'roi_mm': {'x': [2, 4], 'y': [0, 20], 'z': [10, 20]}}
        padded = dict(norm, pad_mm=2.0)
        b_norm = proj(norm, 'front')
        b_pad = proj(padded, 'front')
        self.assertEqual(b_norm, (180.0, 180.0, 260.0, 240.0))
        # pad 2 mm: X 0..6 mm -> 100..340 px, Z 8..22 mm -> 252..168 px (inverted)
        self.assertEqual(b_pad, (100.0, 168.0, 340.0, 252.0))
        self.assertEqual(b_pad[2] - b_pad[0], (b_norm[2] - b_norm[0]) + 2 * 2.0 * 40.0)

    def test_img_size_clamping(self):
        roi = {'x': [-5, 15], 'y': [0, 20], 'z': [-10, 50]}
        box = proj(roi, 'front', img_size=(256, 256))
        self.assertEqual(box, (0.0, 0.0, 256.0, 256.0))

    def test_img_size_clamps_partial_overflow(self):
        # X 8..12 mm -> 420..580 px (clamped to W=500); Z 0..40 mm -> 60..300 px
        box = proj({'x': [8, 12], 'y': [0, 20], 'z': [0, 40]}, 'front', img_size=(500, 300))
        self.assertEqual(box, (420.0, 60.0, 500.0, 300.0))

    def test_degenerate_axis_span(self):
        box = proj({'x': [5, 5], 'y': [0, 20], 'z': [0, 40]}, 'front')
        self.assertEqual(box[0], box[2])  # zero-width ROI collapses in X

    def test_returns_sorted_box(self):
        box = proj({'x': [4, 2], 'y': [0, 20], 'z': [20, 10]}, 'front')
        self.assertLessEqual(box[0], box[2])
        self.assertLessEqual(box[1], box[3])


class TestExtraction(unittest.TestCase):
    SPEC = {
        'deviations': [
            {'id': 'thickened-root-rib', 'kind': 'process',
             'roi_mm': {'x': [-12, 12], 'y': [-5, 5], 'z': [0, 8]}, 'pad_mm': 1.0},
            {'id': 'no-pad'},
        ],
        'dimensions': [
            {'id': 'wall', 'reference': 'nominal', 'nominal_mm': 3.0},
            {'id': 'root-fillet', 'reference': 'deviate',
             'roi_mm': {'x': [-2, 2], 'y': [-2, 2], 'z': [0, 2]}},
        ],
    }

    def test_extract_top_level_and_reference_deviate(self):
        rois = pm.extract_deviate_rois(self.SPEC)
        ids = [r['id'] for r in rois]
        self.assertEqual(ids, ['thickened-root-rib', 'root-fillet'])
        thick = rois[0]
        self.assertEqual(thick['kind'], 'process')
        self.assertEqual(thick['roi_mm']['x'], (-12.0, 12.0))
        self.assertEqual(thick['roi_mm']['z'], (0.0, 8.0))
        self.assertEqual(thick['pad_mm'], 1.0)
        fillet = rois[1]
        self.assertEqual(fillet['kind'], 'deviate')
        self.assertEqual(fillet['pad_mm'], 0.0)
        self.assertEqual(fillet['roi_mm']['y'], (-2.0, 2.0))

    def test_extract_skips_entries_without_roi(self):
        rois = pm.extract_deviate_rois({'deviations': [{'id': 'x'}], 'dimensions': []})
        self.assertEqual(rois, [])

    def test_extract_empty_spec(self):
        self.assertEqual(pm.extract_deviate_rois({}), [])

    def test_extract_normalizes_inverted_bounds_and_scalars(self):
        spec = {'deviations': [{'id': 'a', 'roi_mm': {'x': [4, 1], 'y': 2, 'z': [8]}}]}
        rois = pm.extract_deviate_rois(spec)
        self.assertEqual(rois[0]['roi_mm']['x'], (1.0, 4.0))
        self.assertEqual(rois[0]['roi_mm']['y'], (2.0, 2.0))
        self.assertEqual(rois[0]['roi_mm']['z'], (8.0, 8.0))

    def test_duplicate_ids_disambiguated(self):
        spec = {'deviations': [{'id': 'dup', 'roi_mm': {'x': [0, 1], 'y': [0, 1], 'z': [0, 1]}},
                               {'id': 'dup', 'roi_mm': {'x': [0, 1], 'y': [0, 1], 'z': [0, 1]}}]}
        self.assertEqual([r['id'] for r in pm.extract_deviate_rois(spec)], ['dup', 'dup#1'])


class TestSpecProjection(unittest.TestCase):
    SPEC = {
        'deviations': [
            {'id': 'rib', 'roi_mm': {'x': [2, 4], 'y': [0, 20], 'z': [10, 20]}},
        ],
    }

    def test_project_spec_deviations_box_and_cli_arg(self):
        out = pm.project_spec_deviations(self.SPEC, 'front', STL_MIN, STL_MAX, CAD_PX)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['id'], 'rib')
        self.assertEqual(out[0]['box'], (180.0, 180.0, 260.0, 240.0))
        self.assertEqual(out[0]['cli_arg'], '180,180,260,240')

    def test_format_photoref_excludes(self):
        out = pm.project_spec_deviations(self.SPEC, 'front', STL_MIN, STL_MAX, CAD_PX)
        self.assertEqual(pm.format_photoref_excludes(out),
                         ['--exclude', '180,180,260,240'])

    def test_format_excludes_multiple(self):
        spec = {'deviations': [
            {'id': 'a', 'roi_mm': {'x': [0, 1], 'y': [0, 0], 'z': [0, 0]}},
            {'id': 'b', 'roi_mm': {'x': [2, 4], 'y': [0, 0], 'z': [10, 20]}},
        ]}
        out = pm.project_spec_deviations(spec, 'front', STL_MIN, STL_MAX, CAD_PX)
        args = pm.format_photoref_excludes(out)
        self.assertEqual(args[0], '--exclude')
        self.assertEqual(len(args), 4)
        self.assertEqual(args[1], '100,300,140,300')
        self.assertEqual(args[3], '180,180,260,240')

    def test_img_size_threaded_through(self):
        out = pm.project_spec_deviations(self.SPEC, 'front', STL_MIN, STL_MAX, CAD_PX,
                                         img_size=(200, 200))
        self.assertEqual(out[0]['box'], (180.0, 180.0, 200.0, 200.0))


class TestExclusionKeepMask(unittest.TestCase):
    def setUp(self):
        self.box = pm.project_roi_to_box(
            {'x': [2, 4], 'y': [0, 20], 'z': [10, 20]}, 'front', STL_MIN, STL_MAX, CAD_PX)

    def test_inside_is_excluded_outside_is_kept(self):
        pts = [
            (200.0, 200.0),   # strictly inside -> excluded
            (180.0, 180.0),   # corner on boundary -> excluded (inclusive)
            (260.0, 240.0),   # opposite corner -> excluded
            (99.0, 200.0),    # just left of the box -> kept
            (300.0, 200.0),   # right of the box -> kept
            (200.0, 100.0),   # above the box -> kept
        ]
        self.assertEqual(pm.exclusion_keep_mask(pts, [self.box]),
                         [False, False, False, True, True, True])

    def test_no_boxes_keeps_everything(self):
        self.assertEqual(pm.exclusion_keep_mask([(0, 0), (5, 5)], []), [True, True])

    def test_multiple_boxes_union(self):
        boxes = [(0.0, 0.0, 10.0, 10.0), (100.0, 100.0, 120.0, 120.0)]
        pts = [(5.0, 5.0), (110.0, 110.0), (50.0, 50.0)]
        self.assertEqual(pm.exclusion_keep_mask(pts, boxes), [False, False, True])


class TestSpecLoading(unittest.TestCase):
    def test_load_json_spec(self):
        spec = {'deviations': [{'id': 'a', 'roi_mm': {'x': [0, 1], 'y': [0, 1], 'z': [0, 1]}}]}
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, 'spec.json')
            with open(path, 'w', encoding='utf-8') as fh:
                json.dump(spec, fh)
            loaded = pm.load_spec(path)
        self.assertEqual(len(pm.extract_deviate_rois(loaded)), 1)

    def test_minimal_yaml_fallback_parses_block_document(self):
        text = (
            'deviations:\n'
            '  - id: thickened-root-rib\n'
            '    kind: process\n'
            '    roi_mm: {x: [-12, 12], y: [-5, 5], z: [0, 8]}\n'
            '    pad_mm: 1.0\n'
            'dimensions:\n'
            '  - id: root-fillet\n'
            '    reference: deviate\n'
            '    roi_mm:\n'
            '      x: [-2, 2]\n'
            '      y: [-2, 2]\n'
            '      z: [0, 2]\n'
            '  - id: wall\n'
            '    reference: nominal\n'
        )
        parsed = pm._parse_minimal_yaml(text)
        self.assertEqual(len(pm.extract_deviate_rois(parsed)), 2)
        rois = pm.extract_deviate_rois(parsed)
        self.assertEqual(rois[0]['id'], 'thickened-root-rib')
        self.assertEqual(rois[0]['pad_mm'], 1.0)
        self.assertEqual(rois[0]['roi_mm']['x'], (-12.0, 12.0))
        self.assertEqual(rois[1]['id'], 'root-fillet')

    def test_load_spec_yaml_or_json_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, 'spec.yaml')
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write('deviations:\n  - id: a\n    roi_mm: {x: [0, 1], y: [0, 1], z: [0, 1]}\n')
            self.assertEqual(len(pm.extract_deviate_rois(pm.load_spec(path))), 1)


class TestCli(unittest.TestCase):
    def test_main_json_and_text(self):
        spec = {'deviations': [{'id': 'a', 'roi_mm': {'x': [2, 4], 'y': [0, 20], 'z': [10, 20]}}]}
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, 'spec.json')
            with open(path, 'w', encoding='utf-8') as fh:
                json.dump(spec, fh)
            base = ['--spec', path, '--view', 'front', '--stl-bbox',
                    '0,0,0,10,20,40', '--cad-px', '100,500,60,300']
            self.assertEqual(pm.main(base + ['--json']), 0)
            self.assertEqual(pm.main(base), 0)

    def test_main_clamps_with_img_size(self):
        spec = {'deviations': [{'id': 'a', 'roi_mm': {'x': [-5, 15], 'y': [0, 20], 'z': [-10, 50]}}]}
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, 'spec.json')
            with open(path, 'w', encoding='utf-8') as fh:
                json.dump(spec, fh)
            self.assertEqual(
                pm.main(['--spec', path, '--view', 'top', '--stl-bbox', '0,0,0,10,20,40',
                         '--cad-px', '100,500,60,300', '--img-size', '256,256', '--json']), 0)


if __name__ == '__main__':  # pragma: no cover
    unittest.main()
