"""Read a verified active static slot independently of the public response filter."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'scripts'))
from publish_static_slot import manifest_key, slot_prefix, safe_relative_path, valid_manifest
from r2_transport import read_r2_bytes, read_r2_into
from verify_prepared_static_slot import static_tree_sha256

LIMIT = 192 * 1024 * 1024

class SlotSource:
    def __init__(self, client, bucket, get_state):
        self.client, self.bucket, self.get_state = client, bucket, get_state
        self.state = get_state()
        slot = self.state['slot']
        raw = read_r2_bytes(client, bucket, manifest_key(slot), maximum=64 * 1024 * 1024)
        m = valid_manifest(json.loads(raw), slot)
        if not m or any(m[k] != self.state[k] for k in ('slot','release_id','tree_sha256')) or static_tree_sha256(m['files']) != self.state['tree_sha256']:
            raise ValueError('Active public source manifest failed identity verification')
        self.prefix, self.files = slot_prefix(slot), m['files']

    def _key(self, path, optional):
        path = path.removeprefix('/')
        if path.endswith('/'):
            path += 'index.html'
        path = safe_relative_path(path)
        desc = self.files.get(path)
        if desc is None and optional:
            return None
        if not desc or not 0 <= desc['size'] <= LIMIT:
            raise ValueError('Missing or oversized public slot file')
        return path, desc

    def _copy(self, path, desc, out):
        digest = hashlib.sha256()
        def reset():
            nonlocal digest
            out.seek(0)
            out.truncate()
            digest = hashlib.sha256()
        def write(chunk):
            digest.update(chunk)
            out.write(chunk)
        n = read_r2_into(self.client, self.bucket, self.prefix + path, maximum=max(1,desc['size']),
                         reset=reset, write=write, require_content_length=True)
        if (n, digest.hexdigest()) != (desc['size'], desc['sha256']):
            raise ValueError('Public slot object differs from its signed-off release')

    def __call__(self, path, optional=False):
        if path == '/.well-known/edge-state':
            return json.dumps(self.get_state()).encode()
        key = self._key(path, optional)
        if key is None:
            return None
        out = io.BytesIO()
        self._copy(*key, out)
        return out.getvalue()

    def to_file(self, path, target):
        key = self._key(path, False)
        with Path(target).open('wb') as out:
            self._copy(*key, out)
