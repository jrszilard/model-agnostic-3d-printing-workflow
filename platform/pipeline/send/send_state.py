"""Local identity, readback decisions and atomic records. This module never contacts a printer."""
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / 'slice'))
from transport_identity import selected, ASCII
from slice_identity import sha256_file


def checked(wire):
    p = wire.parent
    fields = {}
    for line in (p / 'handoff.txt').read_text().splitlines():
        key, _, val = line.partition('=')
        fields.setdefault(key, []).append(val)
    src = sha256_file(p / ASCII)
    if fields.get('gcode_sha') != [src]:
        sys.exit('REFUSING: ASCII G-code changed after handoff')
    q = p / 'qualification_manifest.json'
    if fields.get('qualification_manifest') != [str(q)] or not q.is_file() or q.is_symlink():
        raise ValueError('no exact qualification manifest; archived handoffs are not upload authority')
    if fields.get('qualification_manifest_sha') != [sha256_file(q)]:
        raise ValueError('qualification manifest changed after handoff')
    data = json.loads(q.read_bytes())
    if (data['schema'] != 1 or data['human_evaluation'] != 'not-evaluated'
            or data['plate']['gcode']['sha256'] != src):
        raise ValueError('qualification manifest is malformed or names different G-code bytes')
    name, sha = selected(p, data, fields)
    if wire.name != name or wire.is_symlink():
        raise ValueError(f'handoff selects {name}, not {wire.name}')
    return sha


def atomic(path, data):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
        json.dump(data, stream, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def evidence(log, key):
    code = (log / (key + '.http')).read_text().strip()
    if code != '200':
        return code, {}
    data = json.loads((log / (key + '.json')).read_bytes())
    if not isinstance(data, dict):
        raise ValueError('invalid ' + key + ' response')
    return code, data


def disposition(log, name, storage, size, retry=False):
    s, status = evidence(log, 'status'); j, job = evidence(log, 'job')
    t, _ = evidence(log, 'transfer'); f, file = evidence(log, 'file')
    state = status.get('printer', {}).get('state')
    idle = ('IDLE', 'READY', 'FINISHED', 'STOPPED')
    if s != '200' or not state or j not in ('200', '204') or t not in ('200', '204') or f not in ('200', '404'):
        return 'unproven'
    def match(obj):
        return (name.casefold() in {str(obj.get(k)).casefold() for k in ('display_name', 'name')}
                and obj.get('size') == size)
    current = job.get('file') or {}
    if t == '200':
        return 'active-transfer'
    if (j == '200' and f == '200' and match(file) and file.get('type') == 'PRINT_FILE'
            and match(current) and current.get('path') == '/' + storage
            and job.get('id') is not None and job.get('id') == (status.get('job') or {}).get('id')
            and job.get('state') in ('PRINTING', 'PAUSED') and state == job['state']):
        return 'matching-active-job'
    if state not in idle or j != '204' or status.get('job'):
        return 'busy-or-inconsistent'
    if f == '200':
        return 'present-same-name-size' if match(file) and file.get('type') == 'PRINT_FILE' else 'present-different-or-partial'
    if retry and state != 'IDLE':
        return 'retry-needs-idle-no-job'
    return 'clear'


def intent(wire, host, storage, name, start, sha, hsha):
    return dict(transport_file=wire.name, transport_sha256=sha, host=host, storage=storage,
                name=name, started=start == '1', handoff_sha256=hsha)


def main(args):
    cmd, *args = args
    if cmd == 'checked':
        print(checked(Path(args[0])))
    elif cmd == 'destination':
        folder, host, storage = args; p = Path(folder); mark = p / 'send-attempt.json'
        rec = json.loads(mark.read_bytes())['intent'] if mark.exists() else json.loads((p/'sent.json').read_bytes())
        if rec['host'] != host or rec['storage'] != storage:
            raise ValueError('select the recorded host/storage explicitly to reconcile')
        print(rec['name'])
    elif cmd == 'observe':
        log, name, storage, size, retry = args
        print(disposition(Path(log), name, storage, int(size), retry == '1'))
    else:
        filename, host, storage, name, start, sha, hsha, run = args
        wire = Path(filename); plate = wire.parent
        mark = plate / 'send-attempt.json'
        record = intent(wire, host, storage, name, start, sha, hsha)
        if cmd == 'same':
            if record != json.loads(mark.read_bytes())['intent']:
                raise ValueError('prior uncertain attempt: destination, bytes, handoff or start intent differ')
        elif cmd == 'mark':
            atomic(mark, dict(intent=record, run=run))
        elif cmd == 'receipt':
            receipt = dict(record, sent_at=dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                           gcode=ASCII, gcode_sha256=(Path(run) / 'ascii.sha').read_text().strip(),
                           approved_env_was_set=True, transfer_log=run)
            atomic(plate / 'sent.json', receipt)
        else:
            raise ValueError('unknown command')


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except (ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
        sys.exit(f'REFUSING: {exc}')
