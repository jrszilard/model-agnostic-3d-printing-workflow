import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile
import xml.etree.ElementTree as ET

from layer_band import add_band, ENTRY


class BandTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(); self.addCleanup(td.cleanup)
        self.p = Path(td.name) / 'base.3mf'
        self.xml = b'<model><object><vertex z="-5"/><vertex z="5"/></object><build><item/></build></model>'
        with ZipFile(self.p, 'w') as z:
            z.writestr('3D/3dmodel.model', self.xml)

    def test_only_one_local_range_no_mesh_edit(self):
        add_band(self.p, '2:8:.25')
        with ZipFile(self.p) as z:
            self.assertEqual(z.read('3D/3dmodel.model'), self.xml)
            node = ET.fromstring(z.read(ENTRY)).find('./object[@id="1"]/range')
            self.assertEqual(node.attrib, dict(min_z='2.0', max_z='8.0'))
            self.assertEqual(node.find('option[@opt_key="layer_height"]').text, '0.25')
        with self.assertRaises(ValueError): add_band(self.p, '2:8:.25')

    def test_bad_ranges_leave_no_entry(self):
        for band in ('2:1:.25', '1:3:0', 'nan:2:.2', '2:11:.2', '-1:1:.2'):
            with self.assertRaises(ValueError): add_band(self.p, band)
        with ZipFile(self.p) as z: self.assertNotIn(ENTRY, z.namelist())
