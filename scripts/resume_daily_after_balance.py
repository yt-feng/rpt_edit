"""Resume a failed Daily's empty draft batch once, using its saved MinerU sources."""
from __future__ import annotations

from github_latest_jobs import named_jobs
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlencode
import zipfile

from provider_health_monitor import probe
from recover_neutral_runner_loss import GitHub, jobs_for
from wake_daily_report_source import (
    BEIJING, WAKEUP, artifacts_for, parse_date_folder, require, batch_titles, title_for, trusted,
)

RECOVERY = 'recover-report-article-delivery.yml'
SLOT = 'DEEPSEEK_REPORT_NOTES_API_KEY'
GENERATE = 'deliver-recovered-report-articles / generate'
PUBLISHER = 'push-xhs-notes-wechat-drafts'
GATE = 'validate-report-delivery'


def existing(github, daily, day):
    query = urlencode({'branch': 'main', 'created': '>=' + daily['created_at'], 'per_page': 100})
    data = github.api(f'actions/workflows/{RECOVERY}/runs?{query}')
    rows = data['workflow_runs']
    require(len(rows) == data['total_count'] <= 100 and len({r['id'] for r in rows}) == len(rows),
            'recovery_inventory_incomplete')
    # A failed, queued or cancelled manual attempt also owns this batch.
    title = f"Recover report articles {day} from Daily {daily['id']}"
    current = f"Batch recovery {day} from {daily['id']}"
    titles = {title, title + ' [drafts only]', current, current + ' [partial]'}
    return [row['id'] for row in rows if row['display_title'] in titles]


def payment_rejected(github, daily):
    """Accept only a run-bound 402 from Flash writing, never classification or translation."""
    run_id = str(daily['id'])
    pattern = rf'deepseek-usage-process-shard-shard-[0-9]+-{run_id}-1'
    for item in sorted(artifacts_for(github, daily['id']), key=lambda value: value['name']):
        if not re.fullmatch(pattern, item['name']) or item['expired']:
            continue
        require(item['workflow_run']['id'] == daily['id'] and 0 < item['size_in_bytes'] <= 1024**2,
                'usage_artifact_invalid')
        result = subprocess.run(['gh', 'api', f"repos/{github.repository}/actions/artifacts/{item['id']}/zip"],
                                capture_output=True, timeout=30, check=False)
        require(result.returncode == 0 and len(result.stdout) <= 1024**2, 'usage_artifact_unavailable')
        with zipfile.ZipFile(io.BytesIO(result.stdout)) as archive:
            for entry in archive.infolist():
                if not re.fullmatch(r'\d{4}-\d\d-\d\d/[a-f0-9]{32}\.json', entry.filename):
                    continue
                require(entry.file_size <= 16384, 'usage_record_invalid')
                row = json.loads(archive.read(entry))
                if (row.get('kind') == 'deepseek_http_attempt' and row.get('run_id') == run_id
                        and row.get('run_attempt') == '1' and row.get('job') == 'process-shard'
                        and row.get('stage') == 'report-notes' and row.get('operation') == 'wechat_flash_reading'
                        and row.get('http_status') == 402 and row.get('outcome') == 'http_error'):
                    return True
    return False


def empty_batch(github, daily):
    jobs = named_jobs(jobs_for(github, daily), {
        'Initialize incremental delivery plan': 'Initialize progressive WeChat delivery plan',
        'Save complete recovered inputs to private storage': 'Save complete recovered MinerU sources to private R2',
    })
    expected = {PUBLISHER: 'failure', 'recover-market-sources': 'success', GENERATE: 'failure',
                'deliver-recovered-report-articles / deliver': 'skipped', GATE: 'failure',
                'push-portal-translated-wechat-drafts': 'skipped'}
    selected = {}
    for name, outcome in expected.items():
        matches = [job for job in jobs if job['name'] == name]
        if len(matches) != 1 or matches[0]['conclusion'] != outcome:
            return None
        selected[name] = matches[0]
    for name, step, outcome in (
        (PUBLISHER, 'Initialize progressive WeChat delivery plan', 'success'),
        ('recover-market-sources', 'Save complete recovered MinerU sources to private R2', 'success'),
        (GENERATE, 'Authenticate original upload and restore exact recovery sources', 'success'),
        (GENERATE, 'Generate only missing bound report articles', 'failure'),
        (GENERATE, 'Save generation progress even after interruption', 'success'),
    ):
        if [s['conclusion'] for s in selected[name]['steps'] if s['name'] == step] != [outcome]:
            return None
    # The runner's process exit code can be masked by a later archive failure.
    # Only the publisher's own structured zero-count result establishes an empty batch.
    logs = github.api(f"actions/jobs/{selected[PUBLISHER]['id']}/logs", raw=True)
    states = [json.loads(line.split(' ', 1)[1]) for line in logs.splitlines()
              if re.match(r'^\S+Z \{"state":', line)]
    if [row['state'] for row in states] != ['plan_ready', 'partial']:
        return None
    if not re.fullmatch('[a-f0-9]{64}', str(states[0].get('plan_sha256', ''))):
        return None
    accounts = states[1].get('verified_drafts_by_account')
    if (not isinstance(accounts, dict) or not accounts or any(accounts.values())
            or any(states[1].get(field) != 0 for field in ('ready_source_count', 'article_count', 'draft_count'))):
        return None
    gate = github.api(f"actions/jobs/{selected[GATE]['id']}/logs", raw=True)
    def values(key):
        return re.findall(rf'^\S+Z   {key}: (\S+)[ \t]*$', gate, re.M)
    if values('WECHAT_ENABLED') != ['true'] or values('WECHAT_PUBLISH') != ['false'] or values('WECHAT_SOURCE') != ['xhs_notes']:
        return None
    counts = values('SELECTED_COUNT')
    if len(counts) == 1 and re.fullmatch('[1-9][0-9]{0,2}', counts[0]):
        return counts[0]
    return None


def dispatch(github, inputs):
    # Exactly one POST. A timeout or missing acknowledgement is resolved by readback.
    try:
        subprocess.run(['gh', 'api', f'repos/{github.repository}/actions/workflows/{RECOVERY}/dispatches',
                        '--method', 'POST', '--input', '-'], capture_output=True, timeout=35,
                       input=json.dumps({'ref': 'main', 'inputs': inputs}), text=True, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def resume(github, run_id, day, now, *, submit=dispatch, sleep=time.sleep):
    require(re.fullmatch('[1-9][0-9]{0,18}', run_id) and re.fullmatch('[0-9]{6}', day), 'invalid_batch')
    if now.astimezone(BEIJING).date() - parse_date_folder(day) != timedelta(days=1):
        return 'outside_daily_window'
    path = f'actions/runs/{run_id}'
    daily = github.api(path)
    def eligible(row):
        return (trusted(row, github.repository) and str(row['id']) == run_id and row.get('run_attempt') == 1
                and row.get('status') == 'completed' and row.get('conclusion') == 'failure'
                and row.get('display_title') in batch_titles(day))
    if not eligible(daily):
        return 'ineligible_original'
    if prior := existing(github, daily, day):
        return f'recovery_already_attempted {prior}'
    count = empty_batch(github, daily)
    if not count or not payment_rejected(github, daily):
        return 'no_empty_payment_failure'
    status = probe(['deepseek:' + SLOT], os.environ, workflow=WAKEUP)['checks'][0]['status']
    if status not in ('healthy', 'low_balance'):
        return f'waiting_for_report_notes_balance {status}'
    current = github.api(path)
    if not eligible(current) or current['head_sha'] != daily['head_sha'] or existing(github, daily, day):
        return 'recovery_state_changed'
    submit(github, {'source_run_id': run_id, 'source_handoff_run_id': run_id,
                    'date_folder': day, 'source_kind': 'mineru-recovery', 'expected_articles': count,
                    'upload_wechat': True, 'drafts_only': True})
    for delay in (1, 3, 8, 15, 30):
        sleep(delay)
        if matches := existing(github, daily, day):
            require(len(matches) == 1, 'recovery_run_ambiguous')
            return f'recovery_confirmed {matches[0]}'
    raise ValueError('recovery_dispatch_unconfirmed')


def main():
    repository = os.environ['GITHUB_REPOSITORY']
    require(os.environ.get('GITHUB_REF') == 'refs/heads/main'
            and os.environ.get('GITHUB_EVENT_NAME') in ('schedule', 'workflow_dispatch')
            and os.environ.get('GITHUB_WORKFLOW_REF') == f'{repository}/{WAKEUP}@refs/heads/main',
            'daily_wakeup_requires_main')
    run_id = os.environ['SOURCE_RUN_ID']
    try:
        result = resume(GitHub(repository), run_id, os.environ['DATE_FOLDER'], datetime.now(timezone.utc))
    except Exception as error:
        # Keep all logs, artifact bytes and provider responses private.
        print('Draft recovery check failed:', type(error).__name__)
        return 1
    message = f'Daily {run_id} draft recovery: {result}'
    print(message)
    with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as output:
        output.write(message + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
