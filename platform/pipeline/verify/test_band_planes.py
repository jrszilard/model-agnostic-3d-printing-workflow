import unittest
import numpy as np
from inventory_paths import band_planes_match


class LayerPlaneAudit(unittest.TestCase):
    def test_band_is_per_plane_not_permission_for_larger_gaps(self):
        zz = np.array([.2, .35, .50, .75, 1., 1.25, 1.40, 1.55, 1.70])
        check = lambda z, b: band_planes_match(z, .2, .15, 1.7, b)
        b = (.5, 1.25, .25)
        self.assertTrue(check(zz, b))
        for i in range(len(zz)-1):
            self.assertFalse(check(np.delete(zz, i), b))
        self.assertFalse(check(zz, (.5, 1.25, .15)))
        self.assertFalse(check(zz, (.35, 1.25, .25)))
        self.assertFalse(check(np.sort(np.append(zz, 1.30)), b))
