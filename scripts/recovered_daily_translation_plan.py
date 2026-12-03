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


def original_limit(github, daily):
    jobs = attempt_jobs(github, daily['id'], 1)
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
    values = re.findall(r'^\S+Z   TRANSLATION_COUNT: (all|[1-9][0-9]*)\s*$', log, re.M)
    if len(values) != 1:
        raise ValueError('Original Daily PDF translation count is unavailable')
    return values[0]


def delivery_receipt(github, recovery_id, daily_id, date):
    run = github.api(f'actions/runs/{recovery_id}')
    if (str(run.get('id')) != recovery_id or run.get('path') != RECOVERY
            or run.get('event') != 'workflow_dispatch' or run.get('head_branch') != 'main'
            or run.get('status') != 'completed' or run.get('conclusion') != 'success'
            or any((run.get(key) or {}).get('full_name') != github.repository for key in ('repository', 'head_repository'))
            or run.get('display_title') != f'Recover report articles {date} from Daily {daily_id}'):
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


def plan_from_delivery(repository, daily_id, recovery_id, date):
    github = GitHub(repository)
    daily = github.api(f'actions/runs/{daily_id}')
    if (str(daily.get('id')) != daily_id or daily.get('path') != DAILY or daily.get('run_attempt') != 1
            or daily.get('head_branch') != 'main' or daily.get('event') not in {'schedule', 'workflow_dispatch'}
            or daily.get('status') != 'completed' or daily.get('conclusion') != 'failure'
            or any((daily.get(key) or {}).get('full_name') != repository for key in ('repository', 'head_repository'))):
        raise ValueError('Expected a completed failed original Daily run')
    limit = original_limit(github, daily)
    delivery = delivery_receipt(github, recovery_id, daily_id, date)
    root = f'_private-workflow-handoff/xhs-recovery/{daily_id}/{date}'
    candidates = [key for key in list_keys(root)
                  if re.fullmatch(re.escape(root) + r'/[a-f0-9]{64}/articles/shard_0\.tar\.gz', key)]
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
        plan = shards.create_plan(date_root, limit, source_prefix=prefix)
        if plan['source_count'] != count:
            raise ValueError('Recovered PDF plan does not cover the original source inventory')
        plan.pop('plan_sha256')
        plan['article_receipt_sha256'] = delivery['article_receipt_sha256']
        plan['plan_sha256'] = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        return plan
