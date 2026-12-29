"""Plan the originally requested PDFs after a separate Daily article recovery."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import tempfile

import portal_translation_shards as shards
from portal_extended_recovered_admission import GitHub, attempt_jobs
from private_workflow_handoff import download_directory, list_keys
from recover_report_articles import RECEIPT, validate_articles

DAILY = '.github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml'
RECOVERY = '.github/workflows/recover-report-article-delivery.yml'
OCR = '.github/workflows/recover-ocr-cache-sources.yml'


def original_limit(github, daily, *, optional=False, source_count=None):
    jobs = attempt_jobs(github, daily['id'], 1)
    if optional and any((job['name'] == 'plan-portal-translated-reports' and job['conclusion'] != 'skipped')
                        or (job['name'] == 'validate-report-delivery' and job['conclusion'] == 'success')
                        for job in jobs):
        return None
    expected = {'plan-portal-translated-reports': 'skipped', 'translate-report-shard': 'skipped',
                'build-portal-translated-reports': 'skipped', 'validate-report-delivery': 'failure'}
    for name, conclusion in expected.items():
        matches = [job for job in jobs if job.get('name') == name]
        if (len(matches) != 1 or matches[0]['conclusion'] != conclusion or matches[0]['status'] != 'completed'
                or matches[0]['run_id'] != daily['id'] or matches[0]['head_sha'] != daily['head_sha']):
            raise ValueError('Daily PDF planning was not skipped before translation')
    if any(job['name'].startswith('translate-report-shard (') for job in jobs):
        raise ValueError('Daily already ran a translation matrix')
    job = next(job for job in jobs if job['name'] == 'validate-report-delivery')
    log = github.raw(f"actions/jobs/{job['id']}/logs", 1024 * 1024).decode()
    values = re.findall(r'^\S+Z   TRANSLATION_COUNT: (all|0|[1-9][0-9]*)\s*$', log, re.M)
    if optional and values == ['0']:
        return None
    if len(values) != 1 or values == ['0']:
        raise ValueError('Original Daily PDF translation count is unavailable')
    if source_count is not None:
        selected = re.findall(r'^\S+Z   SELECTED_COUNT: ([1-9][0-9]*)\s*$', log, re.M)
        if selected != [str(source_count)]:
            raise ValueError('Recovered inventory does not cover the original Daily selection')
    return values[0]


def delivery_receipt(github, recovery_id, daily_id, date):
    run = github.api(f'actions/runs/{recovery_id}')
    if (str(run.get('id')) != recovery_id or run.get('path') != RECOVERY
            or run.get('event') != 'workflow_dispatch' or run.get('head_branch') != 'main'
            or run.get('status') != 'completed' or run.get('conclusion') != 'success'
            or any((run.get(key) or {}).get('full_name') != github.repository for key in ('repository', 'head_repository'))
            or run.get('display_title') not in {f'Batch recovery {date} from {daily_id}',
                                                 f'Recover report articles {date} from Daily {daily_id}'}):
        raise ValueError('Article recovery is not a successful matching main run')
    name = f'recovered-wechat-delivery-{daily_id}-{recovery_id}'
    inventory = github.api(f'actions/runs/{recovery_id}/artifacts?name={name}&per_page=100')
    rows = inventory.get('artifacts') or []
    if (inventory.get('total_count') != 1 or len(rows) != 1 or rows[0]['name'] != name
            or rows[0]['expired'] or rows[0]['workflow_run']['id'] != run['id']):
        raise ValueError('Matching article delivery receipt is unavailable')
    receipt = github.artifact(rows[0]['id'], 'recovered-wechat-delivery.json')
    if (receipt.get('source_run_id') != daily_id or receipt.get('date_folder') != date
            or receipt.get('complete') is not True or receipt.get('delivery_complete') is not True
            or not re.fullmatch('[a-f0-9]{64}', str(receipt.get('article_receipt_sha256')))
            or type(receipt.get('source_report_count')) is not int or receipt['source_report_count'] < 1):
        raise ValueError('Article delivery receipt does not identify the Daily sources')
    return receipt


def original_daily(github, daily_id, *, daily=None):
    daily = daily or github.api(f'actions/runs/{daily_id}')
    if (str(daily.get('id')) != daily_id or daily.get('path') != DAILY or daily.get('run_attempt') != 1
            or daily.get('head_branch') != 'main' or daily.get('event') not in {'schedule', 'workflow_dispatch'}
            or daily.get('status') != 'completed' or daily.get('conclusion') != 'failure'
            or any((daily.get(key) or {}).get('full_name') != github.repository for key in ('repository', 'head_repository'))):
        raise ValueError('Expected a completed failed original Daily run')
    return daily


def plan_from_delivery(repository, daily_id, recovery_id, date):
    github = GitHub(repository)
    daily = original_daily(github, daily_id)
    recovery = github.api(f'actions/runs/{recovery_id}')
    evidence = generation_receipt(github, recovery)
    if evidence is None:
        # Older replays bind to the WeChat receipt and retain their five-report grouping.
        delivery = delivery_receipt(github, recovery_id, daily_id, date)
    else:
        if (str(recovery['id']), evidence['source_run_id'], evidence['date_folder']) != (recovery_id, daily_id, date):
            raise ValueError('PDF handoff does not match the requested recovery')
        delivery = evidence
    limit = original_limit(github, daily, source_count=delivery['source_report_count'] if evidence else None)
    root = f'_private-workflow-handoff/xhs-recovery/{daily_id}/{date}'
    candidates = [key for key in list_keys(root)
                  if re.fullmatch(re.escape(root) + r'/[a-f0-9]{64}/articles/shard_0\.tar\.gz', key)]
    if evidence is not None:
        expected = f"{root}/{evidence['manifest_sha256']}/articles/shard_0.tar.gz"
        candidates = [key for key in candidates if key == expected]
    if len(candidates) != 1:
        raise ValueError('Expected a unique recovered Daily article inventory')
    prefix = candidates[0].removesuffix('/shard_0.tar.gz')
    with tempfile.TemporaryDirectory() as temporary:
        date_root = Path(temporary) / date
        article_root = date_root / 'shard_0'
        download_directory(candidates[0], article_root)
        if shards.digest(article_root / RECEIPT) != delivery['article_receipt_sha256']:
            raise ValueError('Recovered article inventory differs from the delivered receipt')
        count = delivery['source_report_count']
        receipt = validate_articles(article_root, count, date)
        if receipt['source_run_id'] != daily_id or receipt['source_execution_sha'] != daily['head_sha']:
            raise ValueError('Recovered articles came from a different Daily execution')
        # Never change an existing replay's report indices, even after an article rerun.
        saved_key = f'_private-workflow-handoff/xhs/{daily_id}/{date}/article-recovery-{recovery_id}/translation-plan.tar.gz'
        saved = None
        if saved_key in list_keys(saved_key.rsplit('/', 1)[0]):
            previous = Path(temporary) / 'previous'
            download_directory(saved_key, previous)
            saved = shards.load_plan(previous / 'plan.json')
        size = saved['reports_per_shard'] if saved else (None if evidence else 5)
        plan = shards.create_plan(date_root, limit, reports_per_shard=size, source_prefix=prefix)
        if plan['source_count'] != count:
            raise ValueError('Recovered PDF plan does not cover the original source inventory')
        plan.pop('plan_sha256')
        plan['article_receipt_sha256'] = delivery['article_receipt_sha256']
        plan['plan_sha256'] = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        if saved is not None and saved != plan:
            raise ValueError('Refusing to replace an existing recovered PDF plan')
        return plan


def inventory(github, path, field):
    rows = []
    for page in range(1, 11):
        data = github.api(f'{path}per_page=100&page={page}')
        rows.extend(data[field])
        if len(rows) == data['total_count'] and len({row['id'] for row in rows}) == len(rows):
            return rows
        if not data[field]:
            break
    raise ValueError('Incomplete GitHub inventory')


def generation_receipt(github, run):
    """Accept a complete generation even if article delivery subsequently failed."""
    if (run.get('path') not in {DAILY, RECOVERY, OCR} or run.get('head_branch') != 'main'
            or run.get('status') != 'completed' or run.get('conclusion') not in {'success', 'failure'}
            or run.get('event') not in ({'schedule', 'workflow_dispatch'} if run['path'] == DAILY else {'workflow_dispatch'})
            or any((run.get(key) or {}).get('full_name') != github.repository for key in ('repository', 'head_repository'))):
        raise ValueError('Expected a trusted completed Daily or article recovery')
    matches = []
    for row in inventory(github, f"actions/runs/{run['id']}/artifacts?", 'artifacts'):
        match = re.fullmatch(r'recovered-pdf-source-([1-9][0-9]*)-([0-9]{6}|[0-9]{8})-([1-9][0-9]*)', row['name'])
        if match:
            matches.append((int(match[3]), match[1], match[2], row))
    if not matches:
        return None
    # Rerunning only failed delivery jobs preserves the earlier successful generation.
    attempt, daily_id, date, row = max(matches, key=lambda item: item[0])
    if (attempt > run['run_attempt'] or len({item[0] for item in matches}) != len(matches)
            or any(item[1:3] != (daily_id, date) for item in matches)
            or row['expired'] or row['workflow_run']['id'] != run['id']):
        raise ValueError('Ambiguous or unavailable recovered PDF source')
    if run['path'] == RECOVERY:
        titles = {f'Batch recovery {date} from {daily_id}', f'Recover report articles {date} from Daily {daily_id}'}
    else:
        titles = {title for mode in ('pages', 'synthesis') for title in (
            f'Cache recovery {mode} {date} from {daily_id}',
            f'Recover cached OCR {mode} sources {date} from Daily {daily_id}')}
    matches_origin = str(run['id']) == daily_id if run['path'] == DAILY else run['display_title'] in titles
    if not matches_origin:
        raise ValueError('Recovery does not match the original Daily')
    receipt = github.artifact(row['id'], 'pdf-source.json')
    if (receipt.get('schema_version') != 1 or receipt.get('source_run_id') != daily_id
            or receipt.get('date_folder') != date or type(receipt.get('source_report_count')) is not int
            or receipt['source_report_count'] < 1
            or any(not re.fullmatch('[a-f0-9]{64}', str(receipt.get(key)))
                   for key in ('manifest_sha256', 'article_receipt_sha256'))):
        raise ValueError('Invalid recovered PDF source identity')
    return receipt
