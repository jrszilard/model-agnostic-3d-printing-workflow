"""Optional transport envelope for an already verified ASCII slice. Never changes slice_meta."""
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from slice_identity import embedded_config_bytes, sha256_file

ASCII = 'plate_1.gcode'
BINARY = 'plate_1.bgcode'
OPTIONS = ('--checksum=1', '--slicer_metadata_compression=1', '--gcode_compression=3', '--gcode_encoding=2')


def commands(path):
    """Preserve every command byte in order except trailing whitespace/semicolon comments."""
    h = hashlib.sha256()
    layers = hashlib.sha256()
    count = 0
    with path.open('rb') as src:
        for line in src:
            cmd = line.partition(b';')[0].rstrip(b' \t\r\n')
            if cmd:
                h.update(cmd + b'\n')
                count += 1
            elif line.startswith((b';LAYER_CHANGE', b';Z:', b';HEIGHT:', b';TYPE:')):
                layers.update(f'{count}:'.encode() + line.rstrip() + b'\n')
    return count, h.hexdigest(), layers.hexdigest()


def encode(folder, source_sha):
    src = folder / ASCII
    default = Path.home() / '.local/share/3d-printing-workflow/codec'
    codec = Path(os.environ.get('BGCODE_BIN', default / 'bgcode')).resolve()
    pin = os.environ.get('BGCODE_SHA256') or (default / 'sha256').read_text().strip()
    if not re.fullmatch('[a-f0-9]{64}', pin) or sha256_file(codec) != pin:
        raise ValueError('bgcode executable does not match the trusted SHA-256 pin')
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp) / 'source.gcode'
        shutil.copyfile(src, stage)
        if sha256_file(stage) != source_sha:
            raise ValueError('verified ASCII changed before conversion')
        def convert(*args):
            try:
                subprocess.run([codec, *args], check=True)
            except subprocess.CalledProcessError as exc:
                raise ValueError(f'bgcode conversion failed (exit {exc.returncode})') from exc
        convert(stage, *OPTIONS)
        binary = stage.with_suffix('.bgcode')
        with binary.open('rb') as f:
            if f.read(4) != b'GCDE':
                raise ValueError('not binary G-code')
        decoded = Path(tmp) / 'decoded.bgcode'
        binary.rename(decoded)
        convert(decoded)  # libbgcode verifies block CRCs
        back = decoded.with_suffix('.gcode')
        count, digest, layers = commands(stage)
        cfg = embedded_config_bytes(stage)
        if not count or commands(back) != (count, digest, layers) or not cfg or embedded_config_bytes(back) != cfg:
            raise ValueError('decoded commands or embedded configuration differ from verified ASCII')
        record = dict(file=BINARY, sha256=sha256_file(decoded), size=decoded.stat().st_size,
                      source_sha256=source_sha, commands_sha256=digest, command_count=count, layers_sha256=layers,
                      config_sha256=hashlib.sha256(cfg).hexdigest(), codec_sha256=pin, options=list(OPTIONS))
        decoded.replace(folder / BINARY)
        return record


def selected(plate, manifest, fields):
    """Do not follow arbitrary paths from either handoff file. Legacy manifests bind ASCII only."""
    src = manifest['plate']['gcode']['sha256']
    rec = manifest['plate'].get('transport')
    if rec is None:
        if 'transport_file' in fields or 'transport_sha' in fields:
            raise ValueError('transport not bound to qualification manifest')
        return ASCII, src
    if not isinstance(rec, dict) or rec.get('file') != BINARY or rec.get('source_sha256') != src:
        raise ValueError('invalid transport identity')
    hashes = ('commands_sha256', 'layers_sha256', 'config_sha256', 'codec_sha256')
    if (not all(isinstance(rec.get(k), str) and re.fullmatch('[a-f0-9]{64}', rec[k]) for k in hashes)
            or type(rec.get('command_count')) != int or rec['command_count'] < 1 or rec.get('options') != list(OPTIONS)
            or rec['config_sha256'] != manifest['plate']['slice_meta']['identity']['artifacts']['effective_config_sha256']):
        raise ValueError('missing or inconsistent binary equivalence evidence')
    path = plate / BINARY
    sha = sha256_file(path)
    if (path.is_symlink() or path.stat().st_size != rec.get('size') or rec.get('sha256') != sha
            or fields.get('transport_file') != [BINARY] or fields.get('transport_sha') != [sha]):
        raise ValueError('binary bytes differ from handoff')
    return BINARY, sha
