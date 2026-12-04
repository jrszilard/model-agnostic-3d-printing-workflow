"""Real gates and curl against a loopback-only Buddy stand-in. Never use bench credentials."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from test_next_action import bound_example
import next_action


class Device(BaseHTTPRequestHandler):
    def log_message(self, *args): pass

    def reply(self, code, obj=None):
        body = b'' if obj is None else json.dumps(obj).encode()
        self.send_response(code); self.send_header('Content-Length', str(len(body))); self.end_headers()
        if body: self.wfile.write(body)

    def do_GET(self):
        s = self.server; s.calls.append('GET')
        if self.path.endswith('/status'):
            self.reply(200, {'printer': {'state': 'PRINTING' if s.job else 'IDLE'}, 'job': {'id': 1} if s.job else None})
        elif self.path.endswith('/job'): self.reply(200 if s.job else 204, s.job)
        elif self.path.endswith('/transfer'): self.reply(s.transfer, {} if s.transfer == 200 else None)
        else: self.reply(200 if s.file else 404, s.file)

    def do_PUT(self):
        s = self.server; s.calls.append('PUT'); s.headers_seen = dict(self.headers)
        s.payload = self.rfile.read(int(self.headers['Content-Length']))
        time.sleep(s.delay)
        if s.answer == 201 or s.answer == 'lost':
            s.file = dict(display_name=self.path.split('/')[-1], size=len(s.payload), type='PRINT_FILE')
            if self.headers.get('Print-After-Upload') == '?1':
                s.job = dict(state='PRINTING', id=1, file=dict(s.file, path='/usb'))
        if s.answer != 'lost': self.reply(s.answer)


class Send(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.p = Path(temp.name); bound_example(self.p); self.wire = self.p/'plate_1.gcode'
        self.server = s = ThreadingHTTPServer(('127.0.0.1', 0), Device)
        self.addCleanup(s.server_close); self.addCleanup(s.shutdown)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        s.job = s.file = None; s.answer = 201; s.delay = 0; s.transfer = 204; s.calls = []
        conf = self.p/'fixture.env'; conf.write_text('PRUSALINK_KEY=fixture\n')
        self.env = dict(PATH=os.defpath, HOME=str(self.p), PRUSALINK_ENV=str(conf), APPROVED='1')

    def invoke(self, *flags, rc=0, approved=True, detached=False):
        env = self.env.copy()
        if not approved: env.pop('APPROVED')
        if detached:
            for k in ('XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS'):
                if k in os.environ: env[k] = os.environ[k]
        cmd = [HERE/'send.sh', '--host', f'127.0.0.1:{self.server.server_port}', '--storage', 'usb',
               '--name', 'fixture' + self.wire.suffix, *([] if detached else ['--foreground']), *flags, self.wire]
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
        return r.stdout

    def receipt(self): return json.loads((self.p/'sent.json').read_text())

    def test_stage_and_duplicate_guard(self):
        self.invoke(approved=False, rc=9); self.assertEqual([], self.server.calls)
        self.invoke(); self.assertFalse(self.receipt()['started']); self.assertEqual(self.wire.read_bytes(), self.server.payload)
        self.assertNotIn('Print-After-Upload', self.server.headers_seen); self.invoke(rc=4)
        self.assertEqual(self.server.calls.count('PUT'), 1)

    def test_ambiguous_start_only_reads_after_loss(self):
        self.server.answer = 'lost'; self.invoke('--start', rc=4)
        self.assertFalse((self.p/'sent.json').exists()); self.assertEqual(next_action.inspect(self.p)['action'], 'inspect_receipt')
        self.assertIn('matching-active-job', self.invoke('--reconcile', approved=False)); self.invoke('--retry', '--start', rc=4)
        self.assertEqual(self.server.calls.count('PUT'), 1)

    def test_409_not_success_and_retry_requires_idle_absent_and_fresh_approval(self):
        self.server.answer = 409; self.invoke(rc=4); self.invoke(rc=4)
        self.server.answer = 201; self.invoke('--retry', approved=False, rc=9)
        self.server.transfer = 200; self.invoke('--retry', rc=4)
        self.server.transfer = 503; self.invoke('--retry', rc=4)
        self.server.transfer = 204; self.server.file = {'size': 1}; self.invoke('--retry', rc=4)
        self.server.file = None; self.invoke('--retry', '--start', rc=4)  # intent differs
        self.assertEqual(self.server.calls.count('PUT'), 1)
        self.invoke('--retry'); self.assertFalse(self.receipt()['started'])

    def choose_binary(self):
        src = self.wire; self.wire = self.p/'plate_1.bgcode'; self.wire.write_bytes(b'GCDEfixture')
        sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
        q = self.p/'qualification_manifest.json'; old = sha(q); data = json.loads(q.read_bytes())
        from transport_identity import OPTIONS
        data['plate']['slice_meta'] = {'identity': {'artifacts': {'effective_config_sha256': 'a'*64}}}
        data['plate']['transport'] = dict(file=self.wire.name, sha256=sha(self.wire), size=self.wire.stat().st_size,
            source_sha256=sha(src), commands_sha256='b'*64, layers_sha256='c'*64, config_sha256='a'*64,
            codec_sha256='d'*64, command_count=12, options=list(OPTIONS))
        q.write_text(json.dumps(data)); h = self.p/'handoff.txt'
        h.write_text(h.read_text().replace(old, sha(q)) + f'transport_file={self.wire.name}\ntransport_sha={sha(self.wire)}\n')
        return src

    def test_binary_only_exact_reviewed_bytes_can_reach_device(self):
        src = self.choose_binary(); binfile = self.wire
        self.wire = src; self.invoke(rc=12); self.wire = binfile
        original = binfile.read_bytes(); binfile.write_bytes(original+b'.'); self.invoke(rc=12)
        self.assertEqual(next_action.inspect(self.p)['action'], 'rebuild_handoff')
        binfile.write_bytes(original); ascii_bytes = src.read_bytes(); src.write_bytes(b'wrong'); self.invoke(rc=11)
        self.assertEqual(self.server.calls, []); src.write_bytes(ascii_bytes)
        self.invoke('--start'); receipt = self.receipt(); self.assertTrue(receipt['started']); self.assertEqual(self.server.payload, original)
        self.assertEqual(receipt['gcode_sha256'], hashlib.sha256(ascii_bytes).hexdigest()); self.assertEqual(next_action.inspect(self.p)['action'], 'await_observation')

    @unittest.skipUnless(os.getenv('TEST_USER_SYSTEMD') == '1', 'opt-in: requires a running user systemd manager')
    def test_supervised_service_receipt_outlives_launcher(self):
        self.server.delay = 2; self.invoke(detached=True)
        self.assertFalse((self.p/'sent.json').exists())
        for _ in range(100):
            if (self.p/'sent.json').exists(): break
            time.sleep(.1)
        log, = (self.p/'transfers').glob('run.*/worker.log')
        self.assertTrue((self.p/'sent.json').exists(), log.read_text()); self.assertFalse(self.receipt()['started'])
        self.assertEqual((log.parent/'curl.exit').read_text().strip(), '0'); self.assertTrue((log.parent/'progress.log').stat().st_size)
