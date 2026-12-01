"""Add one native PrusaSlicer layer-height range to a fresh single-STL export."""
import math
import sys
import xml.etree.ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

ENTRY = 'Metadata/Prusa_Slicer_layer_config_ranges.xml'


def add_band(project, band):
    lo, hi, height = map(float, band.split(':'))
    if not (all(map(math.isfinite, (lo, hi, height))) and 0 <= lo < hi and 0 < height <= hi-lo):
        raise ValueError('expected lo:hi:height in mm, with 0 <= lo < hi and a positive layer fitting the band')
    with ZipFile(project, 'a') as z:
        if ENTRY in z.namelist():
            raise ValueError('project already has layer ranges')
        model = ET.fromstring(z.read('3D/3dmodel.model'))
        if len(model.findall('.//{*}object')) != 1 or len(model.findall('.//{*}item')) != 1:
            raise ValueError('expected a one-object, one-instance STL export')
        zs = [float(v.attrib['z']) for v in model.iterfind('.//{*}vertex')]
        if hi > max(zs) - min(zs) + 1e-5:
            raise ValueError('band extends above the model')
        root = ET.Element('objects')
        obj = ET.SubElement(root, 'object', id='1')  # Prusa 1-based object index, not a resource ID
        row = ET.SubElement(obj, 'range', min_z=str(lo), max_z=str(hi))
        ET.SubElement(row, 'option', opt_key='layer_height').text = str(height)
        z.writestr(ENTRY, ET.tostring(root), compress_type=ZIP_DEFLATED)


if __name__ == '__main__':
    add_band(*sys.argv[1:])
