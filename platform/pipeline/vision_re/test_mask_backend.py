"""Unit tests for Track B1 mask_backend (threshold, mask_file, COLMAP export, IoU)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mask_backend as mb  # noqa: E402


class TestMaskBackend(unittest.TestCase):
    def test_threshold_and_colmap_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            # White background with a centered dark rectangle (part) + tiny corner noise
            img = np.full((64, 64, 3), 240, dtype=np.uint8)
            img[16:48, 20:44] = 25
            img[2:4, 2:4] = 10  # small noise speck must be dropped by largest-component
            photo_p = Path(td) / "part.png"
            Image.fromarray(img).save(photo_p)

            mask = mb.extract_part_mask(photo_p, backend="threshold", thresh=80)
            gt = np.zeros((64, 64), dtype=bool)
            gt[16:48, 20:44] = True
            self.assertAlmostEqual(mb.mask_iou(mask, gt), 1.0, places=5)

            out_mask = Path(td) / "part.png.png"
            mb.save_colmap_mask(mask, out_mask)
            reloaded = mb.extract_part_mask(photo_p, backend="mask_file", mask_file=out_mask)
            self.assertAlmostEqual(mb.mask_iou(reloaded, gt), 1.0, places=5)


if __name__ == "__main__":
    unittest.main()
