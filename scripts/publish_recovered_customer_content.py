"""Publish one complete, receipt-bound standalone Daily recovery to private storage."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import tempfile

import portal_translation_shards as shards
import publish_customer_content as publisher
import recovered_daily_translation_plan as recovery
from build_portal_translated_reports import report_title
from portal_suite_catalog import DEFAULT_R2_PREFIX, clean_title, r2_key_for_id
from private_workflow_handoff import build_r2_client, r2_bucket
from replay_report_translation_shards import validate_result
from sensitive_content_guard import is_nomura_fixing_translation
from wechat_editorial_output import translated_wechat_markdown
from wechat_jefferies import SKIP_REASON


def restore_inputs(client, bucket, github, run_id, recovery_id, folder, source_sha, root):
    if not all(re.fullmatch(r'[1-9][0-9]{0,19}', value) for value in (run_id, recovery_id)):
        raise ValueError('invalid_source_run')
    daily = recovery.original_daily(github, run_id)
    if daily['head_sha'] != source_sha:
        raise ValueError('daily_execution_changed')
    receipt = recovery.delivery_receipt(github, recovery_id, run_id, folder)
    evidence = recovery.generation_receipt(github, github.api(f'actions/runs/{recovery_id}'))
    if not evidence or any(evidence[key] != receipt[key] for key in (
            'source_run_id', 'date_folder', 'source_report_count', 'article_receipt_sha256')):
        raise ValueError('recovery_receipts_disagree')
    count = receipt['source_report_count']
    limit = recovery.original_limit(github, daily, source_count=count)
    base = f'_private-workflow-handoff/xhs/{run_id}/{folder}/article-recovery-{recovery_id}'
    prefix = f"_private-workflow-handoff/xhs-recovery/{run_id}/{folder}/{evidence['manifest_sha256']}/articles"
    publisher.download_bounded(client, bucket, base + '/translation-plan.tar.gz', root / 'plan')
    plan = shards.load_plan(root / 'plan/plan.json')
    articles = root / folder / 'shard_0'
    publisher.download_bounded(client, bucket, prefix + '/shard_0.tar.gz', articles)
    if shards.digest(articles / recovery.RECEIPT) != receipt['article_receipt_sha256']:
        raise ValueError('article_receipt_changed')
    original = recovery.validate_articles(articles, count, folder)
    if original['source_run_id'] != run_id or original['source_execution_sha'] != source_sha:
        raise ValueError('article_source_changed')
    # Reconstruct the exact ordered plan using the producer's saved grouping.
    rebuilt = shards.create_plan(articles.parent, limit, plan['reports_per_shard'], source_prefix=prefix)
    rebuilt.pop('plan_sha256')
    rebuilt['article_receipt_sha256'] = receipt['article_receipt_sha256']
    if rebuilt['source_count'] != count or rebuilt != {k: v for k, v in plan.items() if k != 'plan_sha256'}:
        raise ValueError('recovered_plan_mismatch')
    return base, plan, {articles / row['directory']: row for row in original['reports']}


def restore_slot(client, bucket, base, plan, index, root, number=None):
    suffix = '' if number is None else f'/by-report/{number}'
    key = f'{base}{suffix}/translated_{index}.tar.gz'
    directory = root / f'slot-{index}-{number}'
    try:
        publisher.download_bounded(client, bucket, key, directory)
    except Exception as error:
        code = str(getattr(error, 'response', {}).get('Error', {}).get('Code', ''))
        if number is not None or code not in {'404', 'NoSuchKey', 'NotFound'}:
            raise
        for row in shards.shard_records(plan, index):
            yield from restore_slot(client, bucket, base, plan, index, root, row['global_index'])
        return
    validate_result(plan, index, directory, number)
    outputs = directory / 'portal_translated_reports' / plan['date_folder']
    summary = publisher.read_local(outputs / f'translation_shard_{index}.json')
    for report in summary['reports']:
        yield report['global_index'], outputs / Path(report['output_dir']).name


def bind_original(client, bucket, directory, row, catalog, date):
    status = publisher.read_local(directory / 'status.json')
    name = row['source_pdf']
    if not name or status.get('source_pdf') != name or publisher.translation_statuses(directory):
        raise ValueError('article_binding_changed')
    # Recover the catalog spelling from a ranked Daily filename. Never authorize
    # an association based only on normalization, a title or a storage key.
    title = clean_title(re.sub(r'^[0-9]{2,4}-', '', name))
    status['source_pdf'] = title + '.pdf'
    shards.write_json(directory / 'status.json', status)
    report, _ = publisher.report_binding(directory, catalog, date)
    if report.get('source') == 'processed':
        raise ValueError('ambiguous_or_missing_catalog_report')
    key = r2_key_for_id(report['id'], os.environ.get('R2_OBJECT_PREFIX') or DEFAULT_R2_PREFIX)
    response = client.get_object(Bucket=bucket, Key=key)
    body = response['Body']
    try:
        size = response.get('ContentLength')
        if type(size) is not int or not 0 < size <= publisher.MAX_FILE:
            raise ValueError('invalid_catalog_pdf_size')
        raw = body.read(size + 1)
        if len(raw) != size or not raw.startswith(b'%PDF-') or publisher.digest(raw) != row['content_sha256']:
            raise ValueError('catalog_pdf_changed')
    finally:
        body.close()
    return report['id'], status['source_pdf']


def publish(client, bucket, github, run_id, recovery_id, date, source_sha, catalog):
    iso = publisher.date_iso(date)
    folder = iso.replace('-', '')[2:]
    with tempfile.TemporaryDirectory(prefix='customer-recovery-') as temp:
        root = Path(temp).resolve()
        base, plan, articles = restore_inputs(client, bucket, github, run_id, recovery_id, folder, source_sha, root)
        selected = root / 'selected'
        catalog = [item for item in catalog if iso in publisher.catalog_dates(item)]
        titles = {source: report_title(source) for source in articles}
        bindings = {source: bind_original(client, bucket, source, row, catalog, iso)
                    for source, row in articles.items()}
        if len(set(item[0] for item in bindings.values())) != len(articles):
            raise ValueError('ambiguous_recovered_report')

        seen = set()
        for index in range(plan['shard_count']):
            for number, directory in restore_slot(client, bucket, base, plan, index, root):
                source = root / folder / plan['reports'][number - 1]['relative_dir']
                status = publisher.read_local(directory / 'translation_status.json')
                if number in seen or source not in articles or status.get('source_title') != titles[source]:
                    raise ValueError('translation_source_changed')
                if status.get('wechat_skip_reason') == SKIP_REASON or is_nomura_fixing_translation(status):
                    if ((directory / 'wechat_article.md').exists() or
                            shards.digest(directory / 'translated.md') != status.get('translated_markdown_sha256')):
                        raise ValueError('recovered_markdown_mismatch')
                else:
                    translated_wechat_markdown(directory, status)
                seen.add(number)
                # The renderer truncates source_title. Bind the full original filename,
                # and never import render-time article copies or additional directories.
                target = selected / f'translation-{number}'
                target.mkdir(parents=True)
                shards.write_json(target / 'status.json', {'source_pdf': bindings[source][1]})
                for name in ('translation_status.json', 'translated.md', status['pdf'], 'source_clean.md',
                             'assets', 'images', 'figure_manifest.json'):
                    if (directory / name).exists():
                        (directory / name).rename(target / name)
                pdfs = [publisher.digest(raw) for _, kind, lang, raw in publisher.content_files(target)
                        if (kind, lang) == ('pdf', 'zh')]
                if len(pdfs) != 1 or status.get('translated_pdf_sha256') != pdfs[0]:
                    raise ValueError('recovered_pdf_mismatch')
        if seen != set(range(1, plan['selected_count'] + 1)):
            raise ValueError('incomplete_recovered_pdfs')
        for directory in articles:
            directory.rename(selected / directory.name)
        dirs = publisher.report_directories(selected)
        if any(path.parent != selected for path in dirs):
            raise ValueError('unexpected_nested_content')
        # No storage writes until the entire original selection passes validation.
        for directory in dirs:
            if not directory.name.startswith('translation-'):
                publisher.content_files(directory)
        result = publisher.publish_directory(client, bucket, selected, catalog, iso)
        return {**result, 'verified_originals': len(bindings), 'verified_pdfs': len(seen), 'plan_sha256': plan['plan_sha256']}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-run-id', required=True)
    parser.add_argument('--date', required=True)
    parser.add_argument('--catalog', required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(publish(build_r2_client(), r2_bucket(), recovery.GitHub(os.environ['GITHUB_REPOSITORY']),
                             args.source_run_id, os.environ['ARTICLE_RECOVERY_RUN_ID'], args.date,
                             os.environ['SOURCE_EXECUTION_SHA'], publisher.load_catalog(args.catalog)), sort_keys=True))
