"""Resume only stopped PDF groups whose original segment checkpoint was saved."""
import re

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
            or run.get('display_title') != f'Replay PDF shards from recovered articles for {date} from {daily_id}'
            or any((run.get(key) or {}).get('full_name') != repository for key in ('repository', 'head_repository'))):
        raise ValueError('The source must be the original recovered-article PDF replay on main')
    jobs = attempt_jobs(github, replay_id, 1)
    reports = []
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
            raise ValueError(f'Group {index} has no confirmed checkpoint step after rendering stopped')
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
    return reports
