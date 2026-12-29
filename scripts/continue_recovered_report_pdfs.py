"""Resume only stopped PDF groups whose original segment checkpoint was saved."""
import re

from github_latest_jobs import jobs_from_checks
from portal_extended_locales import ExpansionError
from portal_extended_recovered_admission import GitHub, attempt_jobs
from portal_translation_shards import checkpoint_scope, shard_records
from private_translation_checkpoint import checkpoint_key


def verified_reports(repository, replay_id, daily_id, recovery_id, plan, indices):
    if not re.fullmatch(r'[1-9][0-9]*', replay_id):
        raise ValueError('A numeric original PDF replay run is required')
    github = GitHub(repository)
    run = github.api(f'actions/runs/{replay_id}')
    date = plan['date_folder']
    if (str(run.get('id')) != replay_id or run.get('run_attempt') != 1
            or run.get('path') != '.github/workflows/replay-report-translation-shards.yml'
            or run.get('event') != 'workflow_dispatch' or run.get('head_branch') != 'main'
            or run.get('display_title') not in {f'Shard replay recovered for {date} from {daily_id}',
                                                 f'Replay PDF shards from recovered articles for {date} from {daily_id}'}
            or any((run.get(key) or {}).get('full_name') != repository for key in ('repository', 'head_repository'))):
        raise ValueError('The source must be the original recovered-article PDF replay on main')
    try:
        jobs = attempt_jobs(github, replay_id, 1)
    except ExpansionError as error:
        if str(error) not in {'recovered_github_json_invalid', 'recovered_github_read_failed'}:
            raise
        # The checks endpoint reports the latest attempt. Bind it back to the
        # original attempt before using the same step, receipt and log checks.
        names = {f'replay-shard ({index})' for index in indices}
        jobs = jobs_from_checks(github, run, hydrate=lambda job: job['name'] in names)
        current = github.api(f'actions/runs/{replay_id}')
        if (current.get('run_attempt') != 1 or current.get('check_suite_id') != run['check_suite_id']
                or any(job.get('run_attempt') != 1 for job in jobs if job['name'] in names)):
            raise ValueError('The original PDF replay attempt changed during verification')
    reports = []
    disconnected = []
    for index in indices:
        matches = [job for job in jobs if job.get('name') == f'replay-shard ({index})']
        if (len(matches) != 1 or matches[0].get('run_id') != run['id']
                or matches[0].get('head_sha') != run['head_sha']
                or matches[0].get('status') != 'completed' or matches[0].get('conclusion') != 'failure'):
            raise ValueError(f'Only a finished failed PDF group can continue: {index}')
        job = matches[0]
        steps = {step['name']: step.get('conclusion') for step in job['steps']}
        if (steps.get('Render failed PDF shard using original global indices') not in {'failure', 'timed_out'}
                or steps.get('Preserve completed translation segments even on failure') != 'success'):
            annotations = github.api(f"check-runs/{job['id']}/annotations")
            lost = any(row.get('annotation_level') == 'failure' and
                       str(row.get('message', '')).startswith('The hosted runner lost communication with the server.')
                       for row in annotations)
            started = any(step['name'] == 'Render failed PDF shard using original global indices'
                          and step.get('started_at') for step in job['steps'])
            if not lost or not started or steps.get('Restore original shard translation checkpoint') != 'success':
                raise ValueError(f'Group {index} has no confirmed checkpoint or runner disconnect')
            disconnected.append(index)
            reports.extend(record['global_index'] for record in shard_records(plan, index))
            continue
        log = github.raw(f"actions/jobs/{job['id']}/logs", 16 * 1024 * 1024).decode()
        scope = checkpoint_scope(plan, index)
        expected = {'SOURCE_RUN_ID': daily_id, 'ARTICLE_RECOVERY_RUN_ID': recovery_id,
                    'DATE_FOLDER': date, 'PLAN_SHA256': plan['plan_sha256'],
                    'SHARD_INDEX': str(index), 'SOURCE_PREFIX': plan['source_prefix'],
                    'TRANSLATION_CHECKPOINT_SCOPE': scope}
        for key, value in expected.items():
            found = re.findall(r'^\S+Z   ' + key + r': ([^\r\n]*)', log, re.M)
            if set(found) != {value}:
                raise ValueError(f'Group {index} differs from the expected {key}')
        key = checkpoint_key(scope, date)
        if not re.search(r'^\S+Z Uploaded private handoff: key=' + re.escape(key)
                         + r', files=[1-9][0-9]*, bytes=[1-9][0-9]*\s*$', log, re.M):
            raise ValueError(f'No verified private checkpoint upload for group {index}')
        reports.extend(record['global_index'] for record in shard_records(plan, index))
    # A disconnected runner may have no log archive. At least one sibling of
    # the same first attempt must independently bind this exact plan and receipt.
    if len(disconnected) == len(indices):
        raise ValueError('Include a checkpointed sibling to verify the disconnected group’s frozen plan')
    return reports, disconnected
