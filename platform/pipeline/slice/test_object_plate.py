"""object_plate.py: a plate split into one named slicer object per detached piece."""
import importlib.util
import json
import os
import struct
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.realpath(__file__))
_spec = importlib.util.spec_from_file_location("object_plate", os.path.join(HERE, "object_plate.py"))
op = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(op)


def box(x0, y0, size=10.0, height=5.0):
    """Twelve triangles of an axis-aligned box standing on the bed."""
    x1, y1, z0, z1 = x0 + size, y0 + size, 0.0, height
    v = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0), (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    quads = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
    return [(v[a], v[b], v[c]) for q in quads for a, b, c in ((q[0], q[1], q[2]), (q[0], q[2], q[3]))]


def write_stl(path, tris):
    with open(path, "wb") as stream:
        stream.write(b"\0" * 80 + struct.pack("<I", len(tris)))
        for tri in tris:
            stream.write(struct.pack("<12fH", 0, 0, 0, *[c for p in tri for c in p], 0))


class ObjectPlate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = self.tmp.name

    def path(self, name):
        return os.path.join(self.d, name)

    def build(self, tris):
        write_stl(self.path("plate.stl"), tris)
        return op.build(self.path("o.3mf"), self.path("o.json"), self.path("plate.stl"))

    def test_two_detached_boxes_become_two_named_objects_left_to_right(self):
        data = self.build(box(30, 0) + box(0, 0))            # written right piece first
        self.assertEqual([p["name"] for p in data["pieces"]], ["P1", "P2"])
        self.assertEqual([p["bbox"][0] for p in data["pieces"]], [0.0, 30.0])
        self.assertEqual([p["triangles"] for p in data["pieces"]], [12, 12])
        with zipfile.ZipFile(self.path("o.3mf")) as z:
            model = z.read("3D/3dmodel.model").decode()
            config = z.read("Metadata/Slic3r_PE_model.config").decode()
        self.assertEqual(model.count("<object "), 2)
        self.assertEqual(model.count("<item "), 2)
        self.assertIn('key="name" value="P1"', config)
        self.assertIn('key="name" value="P2"', config)
        with open(self.path("o.json")) as stream:
            self.assertEqual(json.load(stream)["pieces"], data["pieces"])

    def test_one_piece_writes_nothing_and_clears_a_stale_project(self):
        self.build(box(0, 0) + box(30, 0))
        self.assertTrue(os.path.exists(self.path("o.3mf")))
        data = self.build(box(0, 0))
        self.assertEqual(data["pieces"], [])
        self.assertFalse(os.path.exists(self.path("o.3mf")))
        self.assertFalse(os.path.exists(self.path("o.json")))

    def test_boxes_a_hair_apart_are_two_pieces_and_boxes_sharing_an_edge_are_one(self):
        self.assertEqual(len(self.build(box(0, 0) + box(10.5, 10.5))["pieces"]), 2)
        # Corner to corner they share the vertical edge: one piece, by the inventory's own rule
        # (inventory_geometry.connected joins through shared edges), so nothing to label.
        self.assertEqual(self.build(box(0, 0) + box(10, 10))["pieces"], [])

    def test_names_number_a_repeated_id_and_fall_back_to_position(self):
        self.assertEqual(op.name_pieces(["CLIP", "D03", "CLIP", None]), ["CLIP-1", "D03", "CLIP-2", "P4"])

    def test_names_fit_the_firmware(self):
        names = op.name_pieces(["a b/c", "x" * 40, "x" * 40])
        self.assertEqual(names[0], "a_b_c")                          # no spaces: meatpack can eat them
        self.assertTrue(all(len(n) <= op.NAME_MAX for n in names))
        self.assertEqual(len(set(names)), 3)

    def test_the_inventory_reads_the_project_back_as_the_same_pieces(self):
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest("numpy not installed")
        sys.path.insert(0, os.path.join(HERE, "..", "verify"))
        from inventory_geometry import bodies
        self.build(box(0, 0) + box(30, 0) + box(60, 0))
        self.assertEqual([len(m) for m in bodies(self.path("o.3mf"))], [12, 12, 12])

    def test_cli_reports_bad_input(self):
        with open(self.path("bad.stl"), "wb") as stream:
            stream.write(b"not an stl")
        self.assertEqual(op.main(["build", "--out", self.path("o.3mf"), "--map", self.path("o.json"), self.path("bad.stl")]), 3)


if __name__ == "__main__":
    unittest.main()
