"""Restore the translation checkpoint through authenticated storage, never a public URL."""
import argparse
import hashlib
import json
import re
import sys
import os
from pathlib import Path


# One resumable object. Its source release and compiler digest are checked so
# an interrupted translation cannot replace progress from a later publication.
RESUME_KEY = "_private-checkpoints/core-locales/v1/resume.json.gz"
MAX_BYTES = 256 * 1024 * 1024


def resume_identity(state):
    release = state.get("release_id")
    if not isinstance(release, str) or not re.fullmatch("[0-9a-f]{32}", release):
        raise ValueError("Invalid checkpoint source release")
    compiler = Path(__file__).with_name("build_portal_locales.py")
    return {"source-release": release, "compiler": hashlib.sha256(compiler.read_bytes()).hexdigest()}


def save_resume(client, bucket, state, path):
    from validate_portal_locale_checkpoint import validate_checkpoint
    if not (0 < path.stat().st_size <= MAX_BYTES):
        raise ValueError("Private translation checkpoint size invalid")
    validate_checkpoint(path, kind="locale")
    data = path.read_bytes()
    metadata = {**resume_identity(state), "sha256": hashlib.sha256(data).hexdigest()}
    client.put_object(Bucket=bucket, Key=RESUME_KEY, Body=data, CacheControl="private, no-store",
                      ContentType="application/gzip", Metadata=metadata)
    head = client.head_object(Bucket=bucket, Key=RESUME_KEY)
    if head.get("Metadata") != metadata or head.get("ContentLength") != len(data):
        raise ValueError("Private translation checkpoint verification failed")


def restore_resume(client, bucket, state, output):
    from publish_static_slot import upload_error_code
    from r2_transport import read_r2_bytes
    from validate_portal_locale_checkpoint import CheckpointValidationError, validate_checkpoint
    try:
        head = client.head_object(Bucket=bucket, Key=RESUME_KEY)
    except Exception as error:
        if isinstance(error, KeyError) or upload_error_code(error) in {"404", "nosuchkey", "notfound"}:
            return False
        raise
    metadata = head.get("Metadata") or {}
    size = head.get("ContentLength", 0)
    if (not 0 < size <= MAX_BYTES
            or any(metadata.get(key) != value for key, value in resume_identity(state).items())):
        return False
    raw = read_r2_bytes(client, bucket, RESUME_KEY, maximum=size)
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != metadata.get("sha256"):
        return False
    temporary = output.with_suffix(".resume.tmp.gz")
    try:
        temporary.write_bytes(raw)
        validate_checkpoint(temporary, kind="locale")
        temporary.replace(output)
    except CheckpointValidationError:
        return False
    finally:
        temporary.unlink(missing_ok=True)
    return True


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
    p.add_argument('--save-resume', action='store_true')
    args = p.parse_args()
    client, bucket, state = build_r2_client()[0], os.environ['R2_BUCKET'], json.loads(args.state.read_bytes())
    if args.save_resume:
        save_resume(client, bucket, state, args.output)
    else:
        try:
            resumed = restore_resume(client, bucket, state, args.output)
        except Exception:
            print("Private resumable checkpoint unavailable; checking the immutable active release", file=sys.stderr)
            resumed = False
        print(200 if resumed else restore(client, bucket, state, args.output))
