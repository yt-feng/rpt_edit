"""Stage and reassemble single-report translation jobs in a private run-scoped handoff."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil

from build_portal_translated_reports import infer_institution_name, parse_institution_filter
from portal_translation_shards import create_plan, download_results, load_plan, merge_shards, selected_reports, write_json
from private_workflow_handoff import download_directory, upload_directory

MANIFEST = Path('_institution_latest_pdfs/institution_run_manifest.json')


def stage(date_dir, prefix, state, count, limit, institutions):
    # The final coverage check requires the whole extracted batch. Validate its
    # selection before launching workers or generating any paid editorial copy.
    plan = create_plan(date_dir, limit, reports_per_shard=1, institution=True)
    included = parse_institution_filter(institutions)
    excluded = parse_institution_filter('rand,brookings')
    if plan['selected_count'] != count or plan['source_count'] != count or count > 256:
        raise ValueError('Incomplete or unsupported Institution translation selection')
    for row in plan['reports']:
        name = infer_institution_name(row['relative_dir'])
        if name in excluded or (included and name not in included):
            raise ValueError('Institution selection would omit an extracted report')
    write_json(state / 'plan.json', plan)
    # The complete bundle retains batch metadata such as resumable dependency
    # acknowledgements; workers only need the selected report and its images.
    upload_directory(date_dir, f'{prefix}/translation-sources.tar.gz')
    for index, record in enumerate(plan['reports']):
        upload_directory(date_dir / record['relative_dir'], f'{prefix}/source_{index}.tar.gz')
    return list(range(count))


def prepare(args, prefix, state, date_dir):
    state.mkdir(parents=True)
    shutil.copyfile(MANIFEST, state / MANIFEST.name)
    indices = stage(date_dir, prefix, state, args.count, args.limit, args.institutions)
    if ":after:" in os.environ.get("FAILED_INSTITUTION_REPLAY", ""):
        from restore_failed_institution_sources_difference import reuse
        indices = reuse(state, prefix)
    upload_directory(state, f'{prefix}/translation-plan.tar.gz')
    # The finalizer checks out the intake's exact base revision. Its ordinary
    # commit helper still merges generated changes against the live branch.
    upload_directory(Path('institution_feeds'), f'{prefix}/provisional-feeds.tar.gz')
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        output.write(f'indices={json.dumps(indices)}\n')


def restore_plan(prefix, state):
    download_directory(f'{prefix}/translation-plan.tar.gz', state)
    MANIFEST.parent.mkdir(exist_ok=True)
    shutil.copyfile(state / MANIFEST.name, MANIFEST)


def materialize(args, prefix, state, date_dir):
    restore_plan(prefix, state)
    plan = load_plan(state / 'plan.json', institution=True)
    if args.index not in range(plan['shard_count']):
        raise ValueError('Unknown Institution report index')
    record = plan['reports'][args.index]
    download_directory(f'{prefix}/source_{args.index}.tar.gz', date_dir / record['relative_dir'])
    selected_reports(plan, args.index, date_dir)
    with open(os.environ['GITHUB_ENV'], 'a') as env:
        env.write('REPORT_CHECKPOINT_SCOPE=institution-' + record['source_sha256'][:32] + '\n')


def assemble(args, prefix, state, date_dir):
    restore_plan(prefix, state)
    download_directory(f'{prefix}/provisional-feeds.tar.gz', Path('institution_feeds'))
    plan = load_plan(state / 'plan.json', institution=True)
    if plan['selected_count'] != args.count:
        raise ValueError('Institution assembled report count changed')
    download_directory(f'{prefix}/translation-sources.tar.gz', date_dir)
    for index in range(plan['shard_count']):
        selected_reports(plan, index, date_dir)
    shards = Path(os.environ['RUNNER_TEMP']) / 'institution-translated-shards'
    download_results(plan, prefix, shards)
    summary = merge_shards(plan, shards, Path('.'))
    print(f"Verified and merged {summary['successful_count']} translated Institution PDFs")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['prepare', 'materialize', 'assemble'])
    parser.add_argument('--date', required=True)
    parser.add_argument('--count', type=int, default=0)
    parser.add_argument('--limit', default='all')
    parser.add_argument('--institutions', default='all')
    parser.add_argument('--index', type=int, default=-1)
    args = parser.parse_args()
    prefix = f"{os.environ['PRIVATE_HANDOFF_ROOT']}/{os.environ['GITHUB_RUN_ID']}/{args.date}"
    state = Path(os.environ['RUNNER_TEMP']) / 'institution-plan'
    date_dir = Path('xhs_notes/institutions') / args.date
    {'prepare': prepare, 'materialize': materialize, 'assemble': assemble}[args.operation](args, prefix, state, date_dir)


if __name__ == '__main__':
    main()
