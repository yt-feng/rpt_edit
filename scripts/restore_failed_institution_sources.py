"""Restore one failed pre-handoff Institution intake from its private originals."""
from __future__ import annotations

from github_latest_jobs import named_jobs
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from fetch_institution_latest_pdfs import (
    INSTITUTIONS, append_archive, bis_publication_guid, recovered_publication_key, short_hash, slug,
)
from institution_original_cache import MAX_TOTAL, OPTIONS, OriginalCache, validate_binding
from mineru_task_ledger import digest, encoded
from private_workflow_handoff import build_r2_client, r2_bucket
from validate_wechat_image_receipt_source import github_json

WORKFLOW = '.github/workflows/institution-latest-pdf-to-wechat.yml'
FEEDS = Path('institution_feeds')
MANIFEST = 'institution_run_manifest.json'
MAX_MANIFEST_BYTES = 256 * 1024


def require(condition, message):
    if not condition:
        raise ValueError('Institution intake recovery: ' + message)


def selection(value):
    match = re.fullmatch(r'([1-9][0-9]{0,19}):([0-9]{6}):([a-f0-9]{64})', value)
    require(match, 'expected run ID, date and manifest SHA-256')
    run_id, date, checksum = match.groups()
    datetime.strptime(date, '%y%m%d')
    return run_id, date, checksum


def step_conclusion(steps, name):
    matches = [step.get('conclusion') for step in steps if step.get('name') == name]
    return matches[0] if len(matches) == 1 else None


def verify_failed_run(repo, run_id, date, api):
    run = api(f'actions/runs/{run_id}')
    quiet = run.get('event') == 'schedule' and run.get('conclusion') == 'success'
    require(run.get('id') == int(run_id) and run.get('path') == WORKFLOW
            and run.get('head_branch') == 'main' and run.get('status') == 'completed'
            and (run.get('conclusion') == 'failure' or quiet)
            and (run.get('head_repository') or {}).get('full_name') == repo,
            'expected a failed main Institution producer')
    attempt = run.get('run_attempt')
    require(type(attempt) is int and attempt > 0, 'run attempt unavailable')
    job_data = api(f'actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100')
    step_aliases = {
        'Extract source data and original images without paid generation': 'Extract MinerU source and original images without paid copy',
        'Build translated documents': 'Build Portal translated report PDFs',
        'Upload translated documents to private storage': 'Upload translated reports to private R2 handoff',
    }
    records = named_jobs(job_data['jobs'], step_aliases)
    jobs = {job['name']: job for job in records}
    build = jobs.get('fetch-and-build', {})
    steps = build.get('steps', [])
    prepare = jobs.get('prepare-institution', build)
    extraction = step_conclusion(prepare.get('steps', []), 'Extract MinerU source and original images without paid copy')
    translated = step_conclusion(steps, 'Build Portal translated report PDFs')
    handoff_step = 'Upload translated reports to private R2 handoff'
    failed_translation = (extraction == 'success' and translated in {'failure', 'timed_out'}
                          and step_conclusion(steps, handoff_step) == 'skipped')
    # A matrix failure skips final assembly entirely. A stock rerun can reuse
    # its completed siblings; exact replay is also safe before any handoff.
    split_before_handoff = ('prepare-institution' in jobs and build.get('conclusion') == 'skipped'
                            and (extraction == 'failure' or (extraction == 'success' and any(
                                name.startswith('translate-institution-report (') and job.get('conclusion') in {'failure', 'timed_out'}
                                for name, job in jobs.items()))))
    require(len(jobs) == job_data['total_count']
            and ((build.get('conclusion') == 'failure' and (extraction == 'failure' or failed_translation))
                 or split_before_handoff)
            and jobs.get('upload-wechat-drafts', {}).get('conclusion') == 'skipped',
            'source run did not fail before the translated handoff')
    if quiet:
        # Only the split producer records scheduled failures. An unrelated source
        # health warning must never authorize replay of a completed intake.
        def recorded(job):
            details = job.get('steps', [])
            return (job.get('conclusion') == 'failure'
                    and step_conclusion(details, 'Record incomplete scheduled work') == 'success'
                    and any(s.get('conclusion') == 'failure' for s in details))

        require(split_before_handoff and (recorded(prepare) if extraction == 'failure' else any(
            re.fullmatch(r'translate-institution-report \(\d+\)', name) and recorded(job)
            for name, job in jobs.items())), 'scheduled intake failure was not recorded')
    if failed_translation or split_before_handoff:
        for earlier in range(1, attempt):
            data = api(f'actions/runs/{run_id}/attempts/{earlier}/jobs?per_page=100')
            old_jobs = {job['name']: job for job in named_jobs(data['jobs'], step_aliases)}
            old_builder = old_jobs.get('fetch-and-build', {})
            require(len(old_jobs) == data['total_count']
                    and (step_conclusion(old_builder.get('steps', []), handoff_step) == 'skipped'
                         or ('prepare-institution' in old_jobs and old_builder.get('conclusion') == 'skipped'))
                    and old_jobs.get('upload-wechat-drafts', {}).get('conclusion') == 'skipped',
                    'an earlier attempt may have reached the translated handoff')
    name = f'institution-pdf-run-{date}-{run_id}'
    artifacts = api(f'actions/runs/{run_id}/artifacts?name={name}')
    rows = artifacts.get('artifacts', [])
    require(len(rows) == artifacts.get('total_count') == 1 and rows[0].get('name') == name
            and rows[0].get('expired') is False and type(rows[0].get('size_in_bytes')) is int
            and 0 < rows[0]['size_in_bytes'] <= 2 * 1024 * 1024, 'source artifact unavailable')
    return name


def read_manifest(path, date, checksum):
    require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= MAX_MANIFEST_BYTES,
            'invalid source manifest size')
    raw = path.read_bytes()
    require(digest(raw) == checksum, 'source manifest checksum changed')
    manifest = json.loads(raw)
    rows = manifest.get('downloaded', [])
    require(manifest.get('date') == date and 1 <= len(rows) == manifest.get('downloaded_count') <= 100,
            'source date or report count changed')
    bindings, seen_keys = {}, {}
    for row in rows:
        name, institution, source = row['local_filename'], row['institution'], row['source_page_url']
        public_source = (source.startswith('https://') or
                         (institution == 'worldbank' and source.startswith('http://documents.worldbank.org/')))
        require(Path(name).name == name and name not in bindings and row.get('date') == date
                and re.fullmatch(r'[a-z][a-z0-9_-]*', institution) and public_source
                and isinstance(row.get('published'), str) and row['pdf_url'].startswith('https://'),
                'invalid original publication record')
        guid = bis_publication_guid(source) if institution == 'bis' else source
        key = f'{institution}:{guid}'
        if not name.endswith(f'_{short_hash(key)}.pdf'):
            # Some accepted feed items used an opaque GUID absent from older manifests.
            # Bind the replay to the authenticated filename and publication metadata.
            suffix = re.search(r'_([a-f0-9]{8})\.pdf$', name)
            config = INSTITUTIONS.get(institution)
            title = row.get('title')
            require(suffix and config and isinstance(title, str) and title
                    and name == f"{config['token']}_{slug(title)}{suffix[0]}",
                    'original feed identity unavailable')
            key = recovered_publication_key(institution, source, row['published'], suffix[1])
        require(key not in seen_keys, 'original feed identity unavailable')
        seen_keys[key] = name
        binding = dict(source=name, sha256=row['sha256'], size=row['bytes'], scope='institution',
                       endpoint='https://mineru.net', options=OPTIONS)
        binding['id'] = digest(encoded(binding))
        validate_binding(binding)
        bindings[name] = binding
    require(sum(binding['size'] for binding in bindings.values()) <= MAX_TOTAL, 'original bytes bound')
    return raw, rows, bindings, seen_keys


def restore(cache, output, raw, bindings):
    require(not output.exists() or (not output.is_symlink() and not any(output.iterdir())),
            'original output must be empty')
    output.mkdir(parents=True, exist_ok=True)
    for name, binding in bindings.items():
        payload = cache.get(binding)  # Checks immutable metadata, size, digest and PDF signature.
        require(payload is not None, 'a retained original is unavailable')
        (output / name).write_bytes(payload)
    (output / MANIFEST).write_bytes(raw)


def record_handoff(directory, date, rows, seen_keys):
    archive, seen = directory / 'institution_pdf_archive.jsonl', directory / 'seen_state.json'
    state = json.loads(seen.read_bytes()) if seen.exists() else {'version': 1, 'items': {}}
    require(isinstance(state.get('items'), dict), 'existing feed seen state is invalid')
    archived = set(map(identity, map(json.loads, archive.read_text().splitlines()))) if archive.exists() else set()
    for row in rows:
        if identity(row) not in archived:
            append_archive(archive, row)
    first_seen = datetime.strptime(date, '%y%m%d').date().isoformat()
    for key in seen_keys:
        state['items'].setdefault(key, {'first_seen': first_seen, 'status': 'downloaded'})
    seen.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')


def identity(row):
    return tuple(row.get(field) for field in ('institution', 'source_page_url', 'published', 'sha256'))


def handoff_already_recorded(rows, seen_keys, seen):
    accepted = {key for key, item in seen.items() if item.get('status') == 'downloaded'}
    if accepted.intersection(seen_keys):
        return True
    # An older entry may already have been marked by its original opaque GUID.
    suffixes = {(key.split(':', 1)[0], short_hash(key)) for key in accepted}
    return any((row['institution'], Path(row['local_filename']).stem.rsplit('_', 1)[-1]) in suffixes
               for row in rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['restore', 'record'])
    args = parser.parse_args()
    repo = os.environ.get('GITHUB_REPOSITORY', '')
    require(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo)
            and os.environ.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
            and os.environ.get('GITHUB_WORKFLOW_REF') == f'{repo}/{WORKFLOW}@refs/heads/main',
            'manual main producer required')
    run_id, date, checksum = selection(os.environ['FAILED_INSTITUTION_REPLAY'])
    output = Path('_institution_latest_pdfs')
    if args.operation == 'record':
        _, rows, _, seen_keys = read_manifest(output / MANIFEST, date, checksum)
        record_handoff(FEEDS, date, rows, seen_keys)
        return
    token = os.environ['GH_TOKEN']
    name = verify_failed_run(repo, run_id, date, lambda path: github_json(repo, path, token))
    with tempfile.TemporaryDirectory(prefix='institution-replay-', dir=os.environ.get('RUNNER_TEMP')) as directory:
        subprocess.run(['gh', 'run', 'download', run_id, '--repo', repo, '--name', name, '--dir', directory],
                       timeout=90, check=True)
        raw, rows, bindings, seen_keys = read_manifest(Path(directory) / output / MANIFEST, date, checksum)
    seen = json.loads((FEEDS / 'seen_state.json').read_bytes())['items']
    require(not handoff_already_recorded(rows, seen_keys, seen),
            'these sources overlap a previously handed-off intake')
    cache = OriginalCache.single_attempt(build_r2_client(), r2_bucket())
    restore(cache, output, raw, bindings)
    print(f'Restored {len(rows)} exact original PDFs from failed run {run_id}')
    with open(os.environ['GITHUB_OUTPUT'], 'a') as stream:
        stream.write(f'date_folder={date}\npdf_count={len(rows)}\nsource_health=accepted_source_recovery\n')


if __name__ == '__main__':
    main()
