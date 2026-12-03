"""Start only a missing Daily translation plan after verified article recovery."""
import json
import os
import subprocess
import sys
import time
from urllib.parse import urlencode

from recovered_daily_translation_plan import GitHub, generation_receipt, inventory, original_daily, original_limit

REPLAY = 'replay-report-translation-shards.yml'


def existing(github, daily, date):
    query = urlencode({'branch': 'main', 'created': '>=' + daily['created_at']})
    runs = inventory(github, f'actions/workflows/{REPLAY}/runs?{query}&', 'workflow_runs')
    suffix = f" for {date} from {daily['id']}"
    return [run['id'] for run in runs if run['display_title'].endswith(suffix)]


def resume(github, recovery_id):
    run = github.api(f'actions/runs/{recovery_id}')
    if str(run['id']) != recovery_id:
        raise ValueError('Unexpected recovery run')
    source = generation_receipt(github, run)
    if source is None:
        return 'No complete recovered article archive'
    daily_id, date = source['source_run_id'], source['date_folder']
    original = github.api(f'actions/runs/{daily_id}')
    if original['conclusion'] == 'success':
        return 'Original Daily already succeeded'
    if original['run_attempt'] != 1:
        return 'Daily has multiple attempts. Preserve its existing recovery history.'
    daily = original_daily(github, daily_id, daily=original)
    if original_limit(github, daily, optional=True, source_count=source['source_report_count']) is None:
        return 'No missing Daily PDF plan'
    if matches := existing(github, daily, date):
        return f'PDF replay already exists for Daily {daily_id}: {matches}'
    # The replay revalidates the source archive and daily request before creating
    # its matrix. Keep this workflow serialized until GitHub exposes the run.
    inputs = dict(source_run_id=daily_id, date_folder=date, article_recovery_run_id=recovery_id)
    try:
        subprocess.run(['gh', 'api', '--method', 'POST',
                        f'repos/{github.repository}/actions/workflows/{REPLAY}/dispatches', '--input', '-'],
                       input=json.dumps(dict(ref='main', inputs=inputs)), text=True, check=True, timeout=60)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        print('Dispatch response uncertain. Checking GitHub before any further action.')
    for delay in (1, 2, 4, 8, 15, 30):
        time.sleep(delay)
        if matches := existing(github, daily, date):
            return f'Confirmed PDF replay for Daily {daily_id}: {matches}'
    raise RuntimeError('Could not confirm dispatch. Check GitHub before rerunning this relay.')


if __name__ == '__main__':
    print(resume(GitHub(os.environ['GITHUB_REPOSITORY']), sys.argv[1]))
