"""Offline codec boundary: require an independent pin and decode/compare before publishing bytes."""
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from transport_identity import ASCII, BINARY, encode, sha256_file


class Transport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup); self.p = Path(temp.name)
        self.src = self.p / ASCII
        self.src.write_bytes(b'G1 X10 E1 ; example\nM486 S-1\n; prusaslicer_config = begin\n; layer_height = 0.2\n; prusaslicer_config = end\n')
        tool = self.p/'fixture-codec'
        tool.write_text('''#!/usr/bin/env python3
import os,sys
from pathlib import Path
p=Path(sys.argv[1]); data=p.read_bytes()
if p.suffix == '.gcode': p.with_suffix('.bgcode').write_bytes(b'GCDE' + data)
else:
    data=data[4:].replace(b' ; example', b'')
    match os.getenv('FIXTURE_MODE'):
        case 'move': data=data.replace(b'G1 X10', b'G1 X11')
        case 'label': data=data.replace(b'M486 S-1', b'')
        case 'config': data=data.replace(b'0.2', b'0.3')
        case 'crc': sys.exit(1)
    p.with_suffix('.gcode').write_bytes(data)
'''); tool.chmod(0o755)
        env = patch.dict(os.environ, BGCODE_BIN=str(tool), BGCODE_SHA256=sha256_file(tool)); env.start(); self.addCleanup(env.stop)

    def test_equivalence_and_exact_bytes(self):
        sha = sha256_file(self.src); rec = encode(self.p, sha)
        self.assertEqual(sha, sha256_file(self.src)); self.assertEqual(rec['sha256'], sha256_file(self.p/BINARY))
        self.assertEqual(rec['command_count'], 2); self.assertEqual(rec['commands_sha256'], hashlib.sha256(b'G1 X10 E1\nM486 S-1\n').hexdigest())

    def test_mutated_commands_config_bad_pin_or_codec_failure_never_publish(self):
        for mode in ('move', 'label', 'config', 'crc', 'pin'):
            env = {'FIXTURE_MODE': mode} if mode != 'pin' else {'BGCODE_SHA256': '0'*64}
            with self.subTest(mode=mode), patch.dict(os.environ, env), self.assertRaises(ValueError):
                encode(self.p, sha256_file(self.src))
            self.assertFalse((self.p/BINARY).exists())
