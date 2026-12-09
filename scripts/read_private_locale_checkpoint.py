"""Restore the translation checkpoint through authenticated storage, never a public URL."""
import argparse
import json
import os
from pathlib import Path


def restore(client, bucket, state, output):
    from resume_portal_locale_candidate import read_pinned_manifest
    from publish_static_slot import slot_prefix
    from verify_prepared_static_slot import read_verified_candidate_body
    manifest = read_pinned_manifest(client, bucket, state)
    relative = 'data/i18n/cache-v1.json.gz'
    descriptor = manifest['files'].get(relative)
    if descriptor is None:
        return 404
    raw = read_verified_candidate_body(client, bucket, slot_prefix(state['slot']) + relative,
                                       descriptor, maximum=256 * 1024 * 1024)
    output.write_bytes(raw)
    return 200


if __name__ == '__main__':
    from publish_static_slot import build_r2_client
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--state', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args()
    print(restore(build_r2_client()[0], os.environ['R2_BUCKET'], json.loads(args.state.read_bytes()), args.output))
