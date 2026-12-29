#!/usr/bin/env python3
"""Start one Daily batch from a verified Dropbox signal or settled metadata."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from download_dropbox_latest_pdfs import (
    dated_folders, dropbox_access_token, list_folder, parse_date_folder, select_date_folder,
)
from recover_neutral_runner_loss import GitHub, execution_started

WORKFLOW = '.github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml'
WAKEUP = '.github/workflows/daily-report-source-wakeup.yml'
ACTIVE = ('in_progress', 'queued', 'pending', 'waiting', 'requested')
BEIJING = ZoneInfo('Asia/Shanghai')


@dataclass(frozen=True)
class SourceReceipt:
    date_folder: str
    upstream_run_id: int
    pdf_count: int
    manifest_sha256: str


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def parse_source_receipt(event):
    require(isinstance(event, dict), 'source_receipt_event_invalid')
    inputs = event.get('inputs')
    if inputs is None:
        return None
    require(isinstance(inputs, dict), 'source_receipt_event_invalid')
    fields = ('date_folder', 'upstream_run_id', 'pdf_count', 'manifest_sha256')
    values = [inputs.get(field, '') for field in fields]
    if values == [''] * len(fields):
        return None
    patterns = (r'[0-9]{6}', r'[1-9][0-9]{0,15}', r'[1-9][0-9]{0,7}', r'[0-9a-f]{64}')
    require(all(isinstance(value, str) and re.fullmatch(pattern, value)
                for pattern, value in zip(patterns, values)), 'source_receipt_inputs_invalid')
    day, upstream_run_id, pdf_count, manifest_sha256 = values
    try:
        parse_date_folder(day)
    except RuntimeError:
        raise ValueError('source_receipt_date_invalid') from None
    return SourceReceipt(day, int(upstream_run_id), int(pdf_count), manifest_sha256)


def pdf_manifest_sha256(pdfs):
    identities = set()
    lines = []
    for row in pdfs:
        identity = row.get('id')
        revision = row.get('rev')
        require(all(isinstance(value, str) and re.fullmatch(r'[\x21-\x7e]+', value)
                    for value in (identity, revision)), 'source_pdf_revision_invalid')
        require(identity not in identities, 'source_pdf_identity_duplicate')
        identities.add(identity)
        lines.append(f'{identity}\t{revision}\n')
    return hashlib.sha256(''.join(sorted(lines)).encode('ascii')).hexdigest()


def read_source(now, *, receipt=None, token=None, reader=list_folder):
    if receipt is not None:
        day = receipt.date_folder
        age = (now.astimezone(BEIJING).date() - parse_date_folder(day)).days
        if not 0 <= age <= 1:
            return {'state': 'waiting_for_fresh_source', 'date_folder': day}
    token = token or dropbox_access_token()
    folders = reader(token, '/zip_backup', recursive=False)
    if receipt is None:
        # Daytime website uploads can sit unchanged for hours before the final sync.
        # Only a verified receipt can admit today's folder before midnight.
        yesterday = now.astimezone(BEIJING).date() - timedelta(days=1)
        candidates = [row for date, row in dated_folders(folders) if date == yesterday]
        if not candidates:
            return {'state': 'waiting_for_fresh_source', 'date_folder': yesterday.strftime('%y%m%d')}
        folder = select_date_folder(candidates)
        day = str(folder['name'])
    else:
        exact = [row for row in folders if row.get('.tag') == 'folder' and row.get('name') == day]
        if not exact:
            return {'state': 'source_not_visible', 'date_folder': day}
        require(len(exact) == 1, 'source_folder_identity_invalid')
        folder = exact[0]
    path = folder.get('path_lower') or folder.get('path_display')
    require(isinstance(path, str) and path.lower() == '/zip_backup/' + day,
            'source_folder_identity_invalid')
    pdfs = [row for row in reader(token, path, recursive=True)
            if row.get('.tag') == 'file' and str(row.get('name', '')).lower().endswith('.pdf')]
    if not pdfs:
        return {'state': 'source_empty', 'date_folder': day}
    if receipt is not None:
        if len(pdfs) != receipt.pdf_count or pdf_manifest_sha256(pdfs) != receipt.manifest_sha256:
            return {'state': 'source_inventory_changed', 'date_folder': day}
        return {'state': 'ready', 'date_folder': day, 'pdf_count': len(pdfs)}
    modified = []
    for row in pdfs:
        stamp = row.get('server_modified', '')
        require(isinstance(stamp, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', stamp),
                'source_modification_time_unknown')
        modified.append(datetime.fromisoformat(stamp.replace('Z', '+00:00')))
    if (now - max(modified)).total_seconds() < 900:
        return {'state': 'source_still_arriving', 'date_folder': day}
    return {'state': 'ready', 'date_folder': day, 'pdf_count': len(pdfs)}


def trusted(run, repository):
    return (isinstance(run, dict) and type(run.get('id')) is int and run['id'] > 0
            and run.get('path') == WORKFLOW and run.get('head_branch') == 'main'
            and run.get('event') in {'schedule', 'workflow_dispatch'}
            and (run.get('head_repository') or {}).get('full_name') == repository
            and (run.get('repository') or {}).get('full_name') == repository)


def runs(github, *, status=None, since=None, active_only=False, sleep=time.sleep):
    """Read a bounded complete inventory, or one trusted proof of an active run.

    GitHub may update total_count and workflow_runs at different instants. An
    active candidate already prevents dispatch; proving absence still requires
    a consistent complete scan, retried from page one when the inventory moves.
    """
    require(not active_only or status in ACTIVE, 'daily_run_status_invalid')
    query = {'branch': 'main', 'per_page': 100}
    if status:
        query['status'] = status
    if since:
        query['created'] = '>=' + since
    reason = 'daily_run_inventory_incomplete'
    for delay in (0, 3, 8, 15, 30):
        if delay:
            sleep(delay)
        rows, seen, total = [], set(), None
        for page in range(1, 11):
            result = github.api('actions/workflows/' + WORKFLOW.rsplit('/', 1)[-1]
                                + '/runs?' + urlencode({**query, 'page': page}))
            require(isinstance(result, dict), 'daily_run_inventory_incomplete')
            chunk, observed = result.get('workflow_runs'), result.get('total_count')
            require(isinstance(chunk, list) and len(chunk) <= 100, 'daily_run_inventory_incomplete')
            require(all(trusted(row, github.repository) for row in chunk), 'daily_run_identity_invalid')
            require(all(row.get('status') in {*ACTIVE, 'completed'} for row in chunk), 'daily_run_status_invalid')
            if active_only:
                active = [row for row in chunk if row['status'] in ACTIVE]
                if active:
                    # No count, later page or Dropbox read is needed to stop.
                    return active[:1]
                if chunk:
                    reason = 'daily_run_status_changed'
                    break
            require(type(observed) is int and observed >= 0, 'daily_run_inventory_incomplete')
            ids = [row['id'] for row in chunk]
            if (observed > 1000 or (total is not None and observed != total)
                    or len(chunk) != min(100, observed - len(rows))
                    or len(ids) != len(set(ids)) or seen.intersection(ids)):
                reason = 'daily_run_inventory_incomplete'
                break
            total = observed
            seen.update(ids)
            rows.extend(chunk)
            if len(rows) == total:
                return rows
    raise ValueError(reason)


def active_run(github, *, sleep=time.sleep):
    for status in ACTIVE:
        rows = runs(github, status=status, active_only=True, sleep=sleep)
        if rows:
            return rows[0]['id']
    return None


def title_for(day):
    parse_date_folder(day)
    return 'Batch processing [' + day + ']'


def batch_titles(day):
    return {title_for(day), f'Daily report articles and translations [{day}]'}


def artifacts_for(github, run_id):
    # Forty processing and translation shards can legitimately retain more than
    # one API page. Keep a complete bounded inventory before declaring a date.
    rows, total, seen = [], None, set()
    for page in range(1, 6):
        result = github.api(f'actions/runs/{run_id}/artifacts?per_page=100&page={page}')
        chunk, observed = result.get('artifacts'), result.get('total_count')
        require(isinstance(chunk, list) and type(observed) is int and 0 <= observed <= 500
                and (total is None or observed == total)
                and len(chunk) == min(100, observed - len(rows)), 'daily_artifact_inventory_incomplete')
        total = observed
        for row in chunk:
            require(isinstance(row, dict) and type(row.get('id')) is int and row['id'] > 0
                    and row['id'] not in seen, 'daily_artifact_inventory_incomplete')
            seen.add(row['id'])
        rows.extend(chunk)
        if len(rows) == total:
            return rows
    raise ValueError('daily_artifact_inventory_incomplete')


def attempted_date(github, run):
    match = re.fullmatch(r'(?:Batch processing|Daily report articles and translations) \[([0-9]{6}|[0-9]{8})\]',
                         str(run.get('display_title', '')))
    if match:
        return parse_date_folder(match[1])
    rows = artifacts_for(github, run['id'])
    days = set()
    for row in rows:
        name = str(row.get('name', ''))
        patterns = (
            rf'daily-source-batch-([0-9]{{6}}|[0-9]{{8}})-{run["id"]}',
            r'final-dropbox-shard-diagnostics-([0-9]{6}|[0-9]{8})-[0-9]+',
            rf'(?:xhs-notes-wechat-drafts|publish-ready|portal-translated-reports)-([0-9]{{6}}|[0-9]{{8}})-{run["id"]}(?:-attempt-[0-9]+)?',
        )
        for pattern in patterns:
            match = re.fullmatch(pattern, name)
            if match:
                days.add(parse_date_folder(match[1]))
    require(len(days) <= 1, 'daily_source_date_ambiguous')
    if days:
        return days.pop()
    # Older runs can have completed source selection without retaining a
    # date-named marker or shard diagnostic. Their small selected manifest
    # still binds the batch, including a run cancelled during draft upload.
    manifests = [row for row in rows if row.get('name') == f'selected-macro-manifest-{run["id"]}']
    if manifests:
        require(len(manifests) == 1 and manifests[0].get('expired') is False,
                'daily_selection_manifest_unavailable')
        return selected_manifest_date(github, run['id'])
    # A failed source download can recover once fresh originals arrive. Only
    # prove that case when selection and every processing job never executed.
    result = github.api(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")
    jobs, total = result.get('jobs'), result.get('total_count')
    require(isinstance(jobs, list) and type(total) is int and total == len(jobs) <= 100,
            'daily_job_inventory_incomplete')
    require(jobs and all(row.get('run_id') == run['id'] for row in jobs), 'daily_job_identity_invalid')
    selections = [job for job in jobs if job.get('name') == 'select-macro-reports']
    require(len(selections) == 1, 'daily_source_identity_unproven')
    steps = selections[0].get('steps') or []
    selection = [step for step in steps if step.get('name') in ('Select reports with DeepSeek', 'Select input documents')]
    downloads = [step for step in steps if step.get('name') in ('Download PDFs from latest Dropbox date folder', 'Download documents from the latest dated folder')]
    require(len(selection) == len(downloads) == 1 and selection[0].get('conclusion') == 'skipped'
            and downloads[0].get('conclusion') == 'failure'
            and all(not execution_started(job) for job in jobs
                    if str(job.get('name', '')).startswith('process-shard')),
            'daily_source_identity_unproven')
    return None


def selected_manifest_date(github, run_id):
    with tempfile.TemporaryDirectory(prefix='daily-source-identity-') as directory:
        result = subprocess.run(
            ['gh', 'run', 'download', str(run_id), '--repo', github.repository,
             '--name', f'selected-macro-manifest-{run_id}', '--dir', directory],
            capture_output=True, check=False, timeout=60,
        )
        require(result.returncode == 0, 'daily_selection_manifest_read_failed')
        path = Path(directory) / 'selected_to_process_manifest.json'
        require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= 1024 * 1024,
                'daily_selection_manifest_invalid')
        try:
            rows = json.loads(path.read_bytes())
        except (ValueError, UnicodeError):
            raise ValueError('daily_selection_manifest_invalid') from None
        require(isinstance(rows, list) and 0 < len(rows) <= 1000, 'daily_selection_manifest_invalid')
        days = set()
        for row in rows:
            require(isinstance(row, dict), 'daily_selection_manifest_invalid')
            match = re.fullmatch(r'/zip_backup/([0-9]{6}|[0-9]{8})/[^\r\n]+\.pdf',
                                 str(row.get('dropbox_path', '')), re.I)
            require(match is not None and '..' not in Path(row['dropbox_path']).parts,
                    'daily_selection_manifest_source_invalid')
            days.add(parse_date_folder(match[1]))
        require(len(days) == 1, 'daily_source_date_ambiguous')
        return days.pop()


def dispatch(github, day) -> int | bool:
    # A lost acknowledgement is inspected by wake(); never retry this POST.
    result = subprocess.run(
        ['gh', 'api', f'repos/{github.repository}/actions/workflows/{WORKFLOW.rsplit("/", 1)[-1]}/dispatches',
         '--method', 'POST', '--input', '-'],
        input=json.dumps({'ref': 'main', 'inputs': {'dropbox_date_folder': day}, 'return_run_details': True}),
        text=True, capture_output=True, timeout=35, check=False,
    )
    if result.returncode != 0:
        return False
    try:
        reply = json.loads(result.stdout or '')
    except ValueError:
        return True
    run_id = reply.get('workflow_run_id') if isinstance(reply, dict) else None
    return run_id if type(run_id) is int and run_id > 0 else True


def wake(github, now, *, receipt=None, source_reader=read_source, submit=dispatch, sleep=time.sleep):
    require(now.tzinfo is not None, 'wakeup_clock_invalid')
    beijing_now = now.astimezone(BEIJING)
    if beijing_now.hour < 2 and (
            receipt is None or beijing_now.date() - parse_date_folder(receipt.date_folder) != timedelta(days=1)):
        return {'state': 'before_daily_start'}
    proof = {}
    if receipt is not None:
        source = source_reader(now, receipt=receipt)
        if source['state'] != 'ready':
            return source
        proof = {'source_proof': 'verified', 'date_folder': source['date_folder'], 'pdf_count': source['pdf_count']}
    active = active_run(github, sleep=sleep)
    if active:
        return {'state': 'daily_active', 'run_id': active, **proof}
    if receipt is None:
        source = source_reader(now)
        if source['state'] != 'ready':
            return source
    day = source['date_folder']
    since = (now - timedelta(days=3)).strftime('%Y-%m-%dT%H:%M:%SZ')
    recent = runs(github, since=since, sleep=sleep)
    for run in recent:
        if attempted_date(github, run) == parse_date_folder(day):
            result = {'state': 'batch_already_attempted', 'date_folder': day, 'run_id': run['id'], **proof}
            if (run.get('conclusion') == 'failure' and run.get('run_attempt') == 1
                    and run.get('display_title') in batch_titles(day)):
                result['failed_daily'] = True
            return result
    # Inspect the queue again immediately before the single dispatch.
    active = active_run(github, sleep=sleep)
    if active:
        return {'state': 'daily_active', 'run_id': active, **proof}
    previous = {run['id'] for run in recent}
    try:
        acknowledged = submit(github, day)
    except (OSError, subprocess.TimeoutExpired):
        acknowledged = False
    dispatched = {'state': 'dispatched', 'date_folder': day, 'pdf_count': source['pdf_count'], **proof}
    if type(acknowledged) is int:
        require(acknowledged > 0 and acknowledged not in previous, 'daily_dispatch_identity_invalid')
        return {**dispatched, 'run_id': acknowledged}
    # GitHub can accept the request before a new run appears in the list.
    for delay in (0, 3, 8, 15, 30):
        if delay:
            sleep(delay)
        observed = runs(github, since=since, sleep=sleep)
        accepted = [run for run in observed if run['id'] not in previous
                    and run.get('display_title') in batch_titles(day)]
        require(len(accepted) <= 1, 'daily_dispatch_identity_ambiguous')
        if accepted:
            return {**dispatched, 'run_id': accepted[0]['id']}
    raise ValueError('daily_dispatch_readback_pending' if acknowledged else 'daily_dispatch_outcome_unknown')


def main():
    repository = os.environ.get('GITHUB_REPOSITORY', '')
    require(os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('GITHUB_REF') == 'refs/heads/main'
            and os.environ.get('GITHUB_EVENT_NAME') in {'schedule', 'workflow_dispatch'}
            and os.environ.get('GITHUB_WORKFLOW_REF') == repository + '/' + WAKEUP + '@refs/heads/main',
            'daily_wakeup_requires_main')
    try:
        receipt = None
        if os.environ['GITHUB_EVENT_NAME'] == 'workflow_dispatch':
            event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes())
            receipt = parse_source_receipt(event)
        result = wake(GitHub(repository), datetime.now(timezone.utc), receipt=receipt)
        if receipt is not None:
            result['upstream_run_id'] = receipt.upstream_run_id
    except Exception as error:
        # Provider messages can contain credentials or private filenames.
        result = {'state': 'blocked', 'error_type': type(error).__name__}
        if isinstance(error, ValueError) and re.fullmatch(r'[a-z_]+', str(error)):
            result['reason'] = str(error)
    if result.get('failed_daily') and os.environ.get('GITHUB_OUTPUT'):
        with Path(os.environ['GITHUB_OUTPUT']).open('a') as output:
            output.write(f"failed_daily={result['run_id']}\nfailed_date={result['date_folder']}\n")
    print(json.dumps(result, sort_keys=True))
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as output:
            output.write('Daily source wake-up: ' + json.dumps(result, sort_keys=True) + '\n')
    return int(result['state'] == 'blocked')


if __name__ == '__main__':
    raise SystemExit(main())
