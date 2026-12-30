#!/usr/bin/env python3
"""Publish ready fixed groups from a source-bound Daily batch and resume by receipt."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import unicodedata

from wechat_generation_result import valid_wechat_skip
from wechat_jefferies import SKIP_REASON, draft_article_reason, report_reason
from market_views_partial_sources import read_selection
from private_workflow_handoff import build_r2_client, r2_bucket, download_directory, upload_directory
from run_pdf_to_xhs_in_batches import unique_batch_name, slug
from wechat_account_routing import read_routes, ROUTING_KEY, parse_source_date, route_start_date
from wechat_accounts import ACCOUNT_NAMES
from wechat_draft_grouping import (
    DEFAULT_ARTICLES_PER_DRAFT, MIN_DRAFTS_PER_ACCOUNT, exact_three_enabled, exact_three_group_sizes,
)


class ProgressiveError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise ProgressiveError(reason)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.pending')
    temporary.write_bytes(encoded(value))
    temporary.replace(path)


def read_json(path):
    return json.loads(Path(path).read_bytes())


def progressive_prefix(source_run_id, date_folder):
    require(re.fullmatch(r'[1-9][0-9]{0,19}', str(source_run_id)) and re.fullmatch(r'(?:[0-9]{6}|[0-9]{8})', date_folder), 'progressive_identity_invalid')
    parse_source_date(date_folder)
    return f'_private-workflow-handoff/daily-wechat-progressive/{source_run_id}/{date_folder}'


plan_prefix = progressive_prefix


def read_object(client, bucket, key):
    try:
        response = client.get_object(Bucket=bucket, Key=key)
    except Exception as error:
        if str(getattr(error, 'response', {}).get('Error', {}).get('Code', '')) in {'NoSuchKey', '404', 'NotFound'}:
            return None, None
        raise
    with response['Body'] as stream:
        body = stream.read(8 * 1024 * 1024 + 1)
    require(len(body) <= 8 * 1024 * 1024 and response.get('ETag'), 'progressive_object_invalid')
    return json.loads(body), response['ETag']


def validate_plan(plan):
    require(isinstance(plan, dict) and plan.get('schema_version') == 1, 'progressive_plan_invalid')
    progressive_prefix(plan.get('source_run_id'), plan.get('date_folder', ''))
    require(re.fullmatch(r'[a-f0-9]{40}', plan.get('source_execution_sha', '')), 'progressive_sha_invalid')
    require(plan.get('plan_sha256') == digest(encoded({key: value for key, value in plan.items() if key != 'plan_sha256'})), 'progressive_plan_digest_invalid')
    sources, groups = plan.get('sources'), plan.get('groups')
    require(isinstance(sources, list) and sources and isinstance(groups, list), 'progressive_plan_inventory_invalid')
    identities = [row.get('source_id') for row in sources]
    require(len(set(identities)) == len(identities), 'progressive_source_duplicate')
    for row in sources:
        require(row.get('source_id') == digest((row['source_pdf'] + '\0' + row['content_sha256']).encode())
                and re.fullmatch(r'[a-f0-9]{64}', row['content_sha256'])
                and row.get('account') in {*ACCOUNT_NAMES, None}, 'progressive_source_invalid')
    selected = [row['source_id'] for row in sources if row['selected']]
    grouped = [source for group in groups for source in group['source_ids']]
    require(len(grouped) == len(set(grouped)) and set(grouped) == set(selected), 'progressive_group_partition_invalid')
    by_id = {row['source_id']: row for row in sources}
    for group in groups:
        require(1 <= len(group['source_ids']) <= plan['articles_per_draft']
                and all(by_id[source]['account'] == group['account'] for source in group['source_ids'])
                and group['group_id'] == digest(encoded({'account': group['account'], 'source_ids': group['source_ids']})), 'progressive_group_invalid')
    return plan


def load_plan(client, bucket, source_run_id, date_folder, source_execution_sha, manifest_sha256=None):
    plan, _version = read_object(client, bucket, progressive_prefix(source_run_id, date_folder) + '/plan.json')
    if plan is None:
        return None
    validate_plan(plan)
    require(plan['source_run_id'] == str(source_run_id) and plan['date_folder'] == date_folder
            and plan['source_execution_sha'] == source_execution_sha, 'progressive_plan_owner_changed')
    if manifest_sha256 is not None:
        require(plan['manifest_sha256'] == manifest_sha256, 'progressive_manifest_changed')
    return plan


def progressive_group_sizes(article_count, capacity, minimum_groups=0, *, exact_three=False):
    if exact_three:
        return exact_three_group_sizes(article_count)
    if not article_count:
        return []
    leads = min(MIN_DRAFTS_PER_ACCOUNT, article_count)
    small_first = capacity == DEFAULT_ARTICLES_PER_DRAFT
    # The first three drafts can each use two of the usual three article slots.
    slots_needed = article_count + (leads if small_first else 0)
    groups = max(leads, minimum_groups, (slots_needed + capacity - 1) // capacity)
    size, extra = divmod(article_count, groups)
    small, large = [size] * (groups - extra), [size + 1] * extra
    return small + large if small_first else large + small


def balanced_route_reservation(client, bucket, route_ids, capacity, *, exact_three=False):
    """Reserve source routes and spread each account's articles across its drafts."""
    accounts = tuple(ACCOUNT_NAMES)
    for attempt in range(6):
        assigned, version = read_routes(client, bucket)
        before = dict(assigned)
        existing = {account: sum(assigned.get(source) == account for source in route_ids) for account in accounts}
        total = len(route_ids)
        count = max(min(len(accounts) * MIN_DRAFTS_PER_ACCOUNT, total), (total + capacity - 1) // capacity)
        # The normal Daily plan sizes drafts after balancing articles. Only the
        # explicit capacity mode reserves a fixed global number of draft slots.
        limits = dict.fromkeys(accounts, total)
        if capacity != DEFAULT_ARTICLES_PER_DRAFT:
            slots = {account: (existing[account] + capacity - 1) // capacity for account in accounts}
            for _ in range(count - sum(slots.values())):
                account = min(accounts, key=slots.get)
                slots[account] += 1
            limits = {account: max(MIN_DRAFTS_PER_ACCOUNT, slots[account] * capacity) for account in accounts}
        quotas = dict(existing)
        for _ in range(total - sum(quotas.values())):
            eligible = [account for account in accounts if quotas[account] < limits[account]]
            account = min(eligible, key=quotas.get)
            quotas[account] += 1
        # Derive group counts from the final quotas. A retry that reads the
        # reserved routes before the plan was saved must recreate the same groups.
        group_counts = {account: len(progressive_group_sizes(quotas[account], capacity, exact_three=exact_three))
                        for account in accounts}
        if capacity != DEFAULT_ARTICLES_PER_DRAFT:
            # Preserve the legacy global draft target for explicit group sizes.
            for _ in range(count - sum(group_counts.values())):
                eligible = [account for account in accounts if group_counts[account] < quotas[account]]
                account = min(eligible, key=group_counts.get)
                group_counts[account] += 1
        # Keep fresh fixed groups contiguous in source order, so the first group
        # need not wait for three accounts' interleaved reports to finish.
        unassigned = [source for source in route_ids if source not in assigned]
        remaining = {account: quotas[account] - existing[account] for account in accounts}
        batches = {account: progressive_group_sizes(quotas[account], capacity, group_counts[account], exact_three=exact_three)
                   for account in accounts}
        offset = 0
        for index in range(max(map(len, batches.values()), default=0)):
            for account in accounts:
                if index >= len(batches[account]):
                    continue
                size = min(batches[account][index], remaining[account])
                for source in unassigned[offset:offset + size]:
                    assigned[source] = account
                offset += size
                remaining[account] -= size
        require(offset == len(unassigned), 'progressive_route_partition_invalid')
        if assigned == before:
            return {source: assigned[source] for source in route_ids}, group_counts
        try:
            client.put_object(Bucket=bucket, Key=ROUTING_KEY,
                Body=encoded({'version': 1, 'assigned': assigned}), ContentType='application/json',
                CacheControl='private, no-store', **({'IfMatch': version} if version else {'IfNoneMatch': '*'}))
        except Exception as error:
            if getattr(error, 'response', {}).get('ResponseMetadata', {}).get('HTTPStatusCode') not in {409, 412}:
                # Read back an unknown conditional write before making another allocation.
                observed, _ = read_routes(client, bucket)
                require(all(observed.get(source) == assigned[source] for source in route_ids), 'progressive_route_write_unresolved')
                return {source: assigned[source] for source in route_ids}, group_counts
            time.sleep(min(.25 * 2 ** attempt, 2))
        else:
            return {source: assigned[source] for source in route_ids}, group_counts
    raise ProgressiveError('progressive_routes_busy')


def create_plan(manifest, source_run_id, date_folder, source_execution_sha, reports_per_shard, articles_per_draft, max_articles, client, bucket):
    raw, rows = read_selection(Path(manifest))
    existing = load_plan(client, bucket, source_run_id, date_folder, source_execution_sha, digest(raw))
    limit = len(rows) if str(max_articles).lower() == 'all' else min(len(rows), int(max_articles))
    require(0 <= limit <= len(rows) and reports_per_shard > 0 and 1 <= articles_per_draft <= 8, 'progressive_options_invalid')
    if existing is not None:
        requested = existing.get('requested_articles_per_draft', existing['articles_per_draft'])
        require(existing['reports_per_shard'] == reports_per_shard and requested == articles_per_draft
                and existing['selection_limit'] == limit, 'progressive_options_changed')
        return existing
    sources = []
    start = route_start_date()
    publication_date = parse_source_date(date_folder) + timedelta(days=1)
    routed = start and publication_date >= start
    exact_three = routed and articles_per_draft == DEFAULT_ARTICLES_PER_DRAFT and exact_three_enabled(publication_date)
    require(not routed or os.environ.get('WECHAT_ROUTING_SCOPE') == 'dropbox', 'progressive_routing_scope_invalid')
    route_ids = []
    for index, row in enumerate(rows):
        ordinal = index % reports_per_shard + 1
        staged = unique_batch_name(Path(row['process_local_path']), ordinal)
        # This is exactly the source_pdf basename used by the normal producer.
        source_name = unicodedata.normalize('NFC', staged)
        route_id = digest(f'dropbox\0{parse_source_date(date_folder)}\0{source_name}'.encode())
        route_ids.append(route_id)
        sources.append({'source_id': digest((row['source_pdf'] + '\0' + row['content_sha256']).encode()),
                        'source_pdf': row['source_pdf'], 'content_sha256': row['content_sha256'],
                        'report_relative': f'shard_{index // reports_per_shard}/{slug(staged)}',
                        'staged_name': staged, 'selected': index < limit, 'account': None})
    if routed:
        assignments, group_counts = balanced_route_reservation(client, bucket, route_ids[:limit], articles_per_draft,
                                                              exact_three=exact_three)
        for row, route_id in zip(sources[:limit], route_ids[:limit]):
            row['account'] = assignments[route_id]
    groups = []
    for account in dict.fromkeys(row['account'] for row in sources[:limit]):
        source_ids = [row['source_id'] for row in sources[:limit] if row['account'] == account]
        if account is not None:
            sizes = progressive_group_sizes(len(source_ids), articles_per_draft, group_counts[account], exact_three=exact_three)
        else:
            sizes = [min(articles_per_draft, len(source_ids) - index) for index in range(0, len(source_ids), articles_per_draft)]
        offset = 0
        for size in sizes:
            group = {'account': account, 'source_ids': source_ids[offset:offset + size]}
            groups.append({**group, 'group_id': digest(encoded(group))})
            offset += size
    # Round-robin accounts also lets their persisted cooldowns overlap.
    by_account = {account: [group for group in groups if group['account'] == account] for account in dict.fromkeys(group['account'] for group in groups)}
    groups = [items[index] for index in range(max(map(len, by_account.values()), default=0)) for items in by_account.values() if index < len(items)]
    plan = {'schema_version': 1, 'source_run_id': str(source_run_id), 'source_execution_sha': source_execution_sha,
            'date_folder': date_folder, 'manifest_sha256': digest(raw), 'reports_per_shard': reports_per_shard,
            'articles_per_draft': articles_per_draft, 'selection_limit': limit, 'sources': sources, 'groups': groups}
    if exact_three:
        # Keep the dispatch input for retries and pass the frozen plan's actual
        # group limit to the uploader, including groups of four to eight.
        plan.update(requested_articles_per_draft=articles_per_draft,
                    articles_per_draft=max((len(group['source_ids']) for group in groups), default=1))
    plan['plan_sha256'] = digest(encoded(plan))
    validate_plan(plan)
    key = progressive_prefix(source_run_id, date_folder) + '/plan.json'
    try:
        client.put_object(Bucket=bucket, Key=key, Body=encoded(plan), ContentType='application/json', IfNoneMatch='*')
    except Exception:
        accepted = load_plan(client, bucket, source_run_id, date_folder, source_execution_sha, digest(raw))
        require(accepted == plan, 'progressive_plan_write_unresolved')
    require(load_plan(client, bucket, source_run_id, date_folder, source_execution_sha, digest(raw)) == plan, 'progressive_plan_readback_mismatch')
    return plan


def source_directories(plan, source_root):
    result = {}
    for row in plan['sources']:
        report = Path(source_root) / row['report_relative']
        if not (report / 'status.json').is_file():
            continue
        require(not report.is_symlink(), 'progressive_source_symlink')
        status = read_json(report / 'status.json')
        excluded = valid_wechat_skip(report, status)
        if not excluded and not (report / 'wechat_article.md').is_file():
            continue
        require(status.get('original_pdf_sha256') == row['content_sha256']
                and Path(str(status.get('source_pdf', ''))).name == row['staged_name'], 'progressive_source_binding_mismatch')
        if status.get('error') or (not excluded and status.get('wechat_article') != 'wechat_article.md'):
            continue
        result[row['source_id']] = report
    return result


def restore_ready_sources(plan, source_root, client, bucket):
    """Admit independently completed reports only with the exact frozen source receipt."""
    existing = source_directories(plan, source_root)
    for source in plan['sources']:
        if source['source_id'] in existing:
            continue
        key = f"_private-workflow-handoff/xhs-ready/{plan['source_run_id']}/{plan['date_folder']}/source_{source['source_id']}.tar.gz"
        with tempfile.TemporaryDirectory(prefix='progressive-ready-') as temporary:
            directory = Path(temporary) / 'report'
            try:
                download_directory(key, directory, client=client, bucket=bucket)
            except Exception as error:
                if str(getattr(error, 'response', {}).get('Error', {}).get('Code', '')) in {'NoSuchKey', '404', 'NotFound'}:
                    continue
                raise
            receipt = read_json(directory / 'progressive_source.json')
            expected = {'schema_version': 1, 'source_run_id': plan['source_run_id'],
                'source_execution_sha': plan['source_execution_sha'], 'date_folder': plan['date_folder'],
                'source_pdf': source['source_pdf'], 'content_sha256': source['content_sha256'],
                'manifest_sha256': plan['manifest_sha256']}
            require(all(receipt.get(key) == value for key, value in expected.items()), 'progressive_ready_owner_changed')
            status = read_json(directory / 'status.json')
            require(status.get('original_pdf_sha256') == source['content_sha256']
                    and Path(str(status.get('source_pdf', ''))).name == source['staged_name']
                    and not status.get('error') and (valid_wechat_skip(directory, status)
                    or (status.get('wechat_article') == 'wechat_article.md' and (directory / 'wechat_article.md').is_file())), 'progressive_ready_source_invalid')
            target = Path(source_root) / source['report_relative']
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(directory, target)
    return source_directories(plan, source_root)


def recovery_source_dirs(plan, article_root):
    result = {}
    for status_path in Path(article_root).glob('*/status.json'):
        status = read_json(status_path)
        names = {Path(str(status.get(key, ''))).name for key in ('source_pdf', 'original_filename', 'source_report_original_name', 'original_report_name')}
        matches = [row for row in plan['sources'] if row['content_sha256'] == status.get('original_pdf_sha256')
                   and names.intersection({row['source_pdf'], row['staged_name']})]
        require(len(matches) == 1 and matches[0]['source_id'] not in result, 'progressive_recovery_source_ambiguous')
        directory = status_path.parent
        if 'paid_primary_flash' in status:
            from recovery_paid_wechat import checked_reading, retained_directory
            directory = retained_directory(directory)
            checked = checked_reading(directory, matches[0], screened=True)
            require({**checked, 'staged_name': matches[0]['staged_name']} == status['paid_primary_flash'],
                    'progressive_recovery_primary_changed')
        else:
            require((valid_wechat_skip(directory, status) or (directory / 'wechat_article.md').is_file())
                    and not status.get('error'), 'progressive_recovery_article_missing')
        result[matches[0]['source_id']] = directory
    require(set(result) == {row['source_id'] for row in plan['sources']}, 'progressive_recovery_source_incomplete')
    return result


def group_directory(workspace, plan, group):
    return Path(workspace) / '.progressive-wechat' / plan['source_run_id'] / plan['date_folder'] / group['group_id'] / plan['date_folder']


def restore_group(plan, group, directory, client, bucket):
    key = progressive_prefix(plan['source_run_id'], plan['date_folder']) + '/groups/' + group['group_id'] + '.tar.gz'
    try:
        download_directory(key, directory, client=client, bucket=bucket)
    except Exception as error:
        if str(getattr(error, 'response', {}).get('Error', {}).get('Code', '')) not in {'NoSuchKey', '404', 'NotFound'}:
            raise
    marker = directory / 'progressive_group.json'
    if marker.exists():
        saved = read_json(marker)
        require(saved['plan_sha256'] == plan['plan_sha256'] and saved['group_id'] == group['group_id'], 'progressive_group_owner_changed')
        return saved
    require(not (directory / 'wechat_draft_summary.json').exists(), 'progressive_unbound_receipt')
    return {'plan_sha256': plan['plan_sha256'], 'group_id': group['group_id'], 'complete': False}


def save_group(plan, group, directory, client, bucket, complete=False):
    write_json(directory / 'progressive_group.json', {'plan_sha256': plan['plan_sha256'], 'group_id': group['group_id'], 'complete': complete})
    key = progressive_prefix(plan['source_run_id'], plan['date_folder']) + '/groups/' + group['group_id'] + '.tar.gz'
    with tempfile.TemporaryDirectory(prefix='progressive-receipt-') as temporary:
        target = Path(temporary)
        for path in directory.glob('*.json'):
            shutil.copyfile(path, target / path.name)
        upload_directory(target, key, client=client, bucket=bucket)


def api_draft_delay(arguments):
    from push_portal_translated_to_wechat_drafts import DEFAULT_WECHAT_DRAFT_DELAY_SECONDS
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--draft-delay-seconds', type=float, default=DEFAULT_WECHAT_DRAFT_DELAY_SECONDS)
    options, _ = parser.parse_known_args(arguments)
    require(options.draft_delay_seconds >= 0, 'progressive_pacing_invalid')
    return options.draft_delay_seconds


def paced_submission(client, bucket, prefix, account, delay, submit, *, now=time.time, sleep=time.sleep):
    key = prefix + '/pacing/' + (account or 'kc') + '.json'
    previous, version = read_object(client, bucket, key)
    if previous is None and delay:
        # Other WeChat jobs do not yet write this batch ledger. Preserve the
        # configured first-submission interval once, then use elapsed time.
        sleep(delay)
    if previous is not None:
        require(isinstance(previous, dict) and isinstance(previous.get('last_attempt_at'), (int, float)), 'progressive_pacing_receipt_invalid')
        remaining = max(0, previous.get('accepted_at', previous['last_attempt_at']) + delay - now())
        if remaining:
            sleep(remaining)
    attempted = {'last_attempt_at': now()}
    condition = {'IfMatch': version} if version else {'IfNoneMatch': '*'}
    try:
        client.put_object(Bucket=bucket, Key=key, Body=encoded(attempted), ContentType='application/json', **condition)
    except Exception:
        observed, _ = read_object(client, bucket, key)
        require(observed == attempted, 'progressive_pacing_write_unresolved')
    observed, version = read_object(client, bucket, key)
    require(observed == attempted, 'progressive_pacing_write_unresolved')
    result = submit()
    client.put_object(Bucket=bucket, Key=key, Body=encoded({**attempted, 'accepted_at': now()}), ContentType='application/json', IfMatch=version)
    return result


def upload_group(plan, group, directories, directory, client, bucket, uploader_args):
    import push_xhs_notes_to_wechat_drafts as uploader
    from recovered_article_delivery import guarded_add_draft
    directory.mkdir(parents=True, exist_ok=True)
    selected = [directories[source] for source in group['source_ids']]
    routes = {path: group['account'] for path in selected}
    original_checkpoint = uploader.checkpoint_wechat_drafts
    original_build = uploader.build_article
    original_metadata = uploader.xhs_article_title_metadata
    prepared_path = directory / 'progressive_prepared.json'
    prepared = read_json(prepared_path) if prepared_path.exists() else {'articles': {}, 'metadata': {}, 'audits': {}}
    by_path = {str(directories[source]): source for source in group['source_ids']}
    records = {row['source_id']: row for row in plan['sources']}
    def persist_prepared():
        write_json(prepared_path, prepared)
        write_json(directory / 'progressive_figures.json', prepared['audits'])
        save_group(plan, group, directory, client, bucket)
    def metadata(report):
        source = by_path[str(report)]
        saved = prepared['metadata'].get(source)
        if saved:
            # Preserve the original accepted title/content on resume. An older,
            # unfinished checkpoint may predate today's editorial exclusion.
            value = saved['metadata']
            built = prepared['articles'].get(source, {})
            reason = (draft_article_reason(value) or draft_article_reason(built) or draft_article_reason(built.get('article', {}))
                      or report_reason(report, read_json(report / 'status.json')))
            if not reason or value.get('wechat_skip_reason') == SKIP_REASON:
                return value
            value = {**value, 'wechat_skip_reason': reason}
        else:
            value = original_metadata(report)
        if not saved or value != saved['metadata']:
            proof = {'source_id': source, 'content_sha256': records[source]['content_sha256'], 'metadata': value}
            prepared['metadata'][source] = {**proof, 'audit_sha256': digest(encoded(proof))}
            persist_prepared()
        return prepared['metadata'][source]['metadata']
    def build(report, *args, **kwargs):
        source = by_path[str(report)]
        if source not in prepared['articles']:
            article = original_build(report, *args, **kwargs)
            from wechat_image_quality import source_chart_images
            hashes = article.get('source_image_sha256')
            available = [digest(path.read_bytes()) for path in source_chart_images(report, require_verified=True)]
            matches = hashes == available[:len(hashes)] if isinstance(hashes, list) else False
            if (report / 'wechat_flash.json').exists():
                from wechat_flash_draft import source_selection_matches
                matches = source_selection_matches(report, hashes, available)
            require(isinstance(hashes, list) and article.get('source_image_count') == len(hashes)
                    and matches, 'progressive_initial_figure_invalid')
            audit = {'source_id': source, 'content_sha256': records[source]['content_sha256'], 'source_image_sha256': hashes}
            prepared['audits'][source] = {**audit, 'audit_sha256': digest(encoded(audit))}
            prepared['articles'][source] = article
            # This precedes draft/add, even when the subsequent ACK checkpoint crashes.
            persist_prepared()
        return dict(prepared['articles'][source])
    def checkpoint(*args, **kwargs):
        original_checkpoint(*args, **kwargs)
        save_group(plan, group, directory, client, bucket)
    delay = api_draft_delay(uploader_args)
    def submit(session, token, articles, timeout, *, account):
        prefix = progressive_prefix(plan['source_run_id'], plan['date_folder'])
        return paced_submission(client, bucket, prefix, account, delay,
            lambda: guarded_add_draft(client, bucket, prefix, session, token, articles, timeout, account=account))
    argv = sys.argv
    uploader.checkpoint_wechat_drafts = checkpoint
    uploader.build_article = build
    uploader.xhs_article_title_metadata = metadata
    sys.argv = ['push_xhs_notes_to_wechat_drafts.py', *uploader_args,
                '--date-folder', plan['date_folder'], '--output-root', str(directory.parent),
                '--max-articles', 'all', '--expected-source-count', str(len(selected)), '--articles-per-draft', str(plan['articles_per_draft']), '--draft-delay-seconds', '0']
    try:
        require(uploader.main(submit_draft=submit, selected_reports=selected, planned_routes=routes, fixed_group=True, preserve_verified=True) == 0, 'progressive_group_upload_failed')
        save_group(plan, group, directory, client, bucket, complete=True)
    finally:
        sys.argv = argv
        uploader.checkpoint_wechat_drafts = original_checkpoint
        uploader.build_article = original_build
        uploader.xhs_article_title_metadata = original_metadata


def verified_drafts_by_account(drafts):
    counts = dict.fromkeys(ACCOUNT_NAMES.values(), 0)
    for draft in drafts:
        account = draft.get('account')
        if account in ACCOUNT_NAMES and draft.get('media_id') and draft.get('status') == 'verified':
            counts[ACCOUNT_NAMES[account]] += 1
    return counts


def group_failure(group, stage, error):
    # Public diagnostics contain only fixed error labels, never provider response text.
    label = str(error)
    if not re.fullmatch(r"(?:progressive|frozen|wechat)_[a-z0-9_]{1,80}", label):
        label = type(error).__name__
    return {"group_id": group["group_id"], "account": group["account"], "stage": stage, "category": label}


def group_result(plan, group, directories, output_dir, workspace):
    drafts, articles, policies = [], {}, {}
    directory = group_directory(workspace, plan, group)
    marker = directory / 'progressive_group.json'
    summary_path = directory / 'wechat_draft_summary.json'
    if not marker.is_file() or not summary_path.is_file():
        return [], {}, {}, False
    state = read_json(marker)
    summary = read_json(summary_path)
    require(state['plan_sha256'] == plan['plan_sha256'] and state['group_id'] == group['group_id'], 'progressive_receipt_owner_changed')
    # Original runner paths can differ on a resumed/recovered worker.
    ordered = summary.get('articles', [])
    exclusions = summary.get('skipped_title_policy', [])
    old_names = {Path(str(row['report_dir'])).name for row in [*ordered, *exclusions]}
    source_by_name = {}
    for source in group['source_ids']:
        record = next(row for row in plan['sources'] if row['source_id'] == source)
        source_by_name[Path(record['report_relative']).name] = source
        if source in directories:
            source_by_name[directories[source].name] = source
    # Save each group's original identities before a recovery can rename dirs.
    binding_path = directory / 'progressive_sources.json'
    if binding_path.exists():
        source_by_name.update(read_json(binding_path))
    require(old_names.issubset(source_by_name), 'progressive_receipt_source_unbound')
    audits = read_json(directory / 'progressive_figures.json') if (directory / 'progressive_figures.json').exists() else {}
    frozen_metadata = read_json(directory / 'progressive_prepared.json').get('metadata', {}) if (directory / 'progressive_prepared.json').exists() else {}
    for row in ordered:
        source = source_by_name[Path(row['report_dir']).name]
        articles[source] = {**row, 'report_dir': str(directories[source]) if source in directories else row['report_dir'], 'progressive_source_id': source, 'progressive_initial_figure_audit': audits.get(source)}
    for row in exclusions:
        source = source_by_name[Path(row['report_dir']).name]
        report = directories.get(source, Path(row['report_dir']))
        policies[source] = {**row, 'report_dir': str(report), 'wechat_markdown': str(report / 'wechat_article.md'), 'progressive_source_id': source, 'progressive_policy_audit': frozen_metadata.get(source)}
    article_offset = 0
    for row in summary.get('drafts', []):
        report_dirs = row.get('report_dirs') or [item['report_dir'] for item in ordered[article_offset:article_offset + row['article_count']]]
        article_offset += row['article_count']
        sources = [source_by_name[Path(path).name] for path in report_dirs]
        payload_name = f"draft_payload_{group['group_id']}_{row['draft_index']:02d}.json"
        shutil.copyfile(directory / Path(row['payload']).name, output_dir / payload_name)
        drafts.append({**row, 'payload': str(output_dir / payload_name), 'progressive_source_ids': sources,
                       'progressive_group_id': group['group_id'], 'progressive_plan_sha256': plan['plan_sha256'],
                       'report_dirs': [str(directories[source]) if source in directories else path for source, path in zip(sources, report_dirs)]})
    return drafts, articles, policies, bool(state.get('complete'))


def aggregate(plan, directories, output_dir, workspace, *, failures=None, unreadable=()):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    write_json(output_dir / 'progressive_plan.json', plan)
    drafts, articles, policies, completed = [], {}, {}, set()
    for group in plan['groups']:
        group_id = group['group_id']
        if group_id in unreadable:
            continue
        try:
            rows, content, exclusions, complete = group_result(plan, group, directories, output_dir, workspace)
        except Exception as error:
            if failures is None:
                raise
            failures[group_id] = group_failure(group, "receipt", error)
            continue
        drafts.extend(rows)
        articles.update(content)
        policies.update(exclusions)
        if complete and not (failures and group_id in failures):
            completed.update(group['source_ids'])
    selected = [row['source_id'] for row in plan['sources'] if row['selected']]
    summary = {'date_folder': plan['date_folder'], 'source': 'xhs_notes/dropbox', 'dry_run': False, 'publish': False,
               'status': 'verified' if set(selected) == completed else 'in_progress',
               'progressive_plan_sha256': plan['plan_sha256'], 'input_selected_count': len(selected),
               'expected_source_count': len(plan['sources']), 'source_report_count': len(directories),
               'selected_count': len(articles), 'draft_count': len(drafts), 'drafts': drafts,
               'articles': [articles[source] for source in selected if source in articles],
               'skipped_title_policy_count': len(policies), 'skipped_title_policy': [policies[source] for source in selected if source in policies],
               'skipped_generation_failure_count': 0, 'skipped_generation_failures': []}
    if failures:
        summary["group_failures"] = list(failures.values())
    if any(group['account'] is not None for group in plan['groups']):
        summary['verified_drafts_by_account'] = verified_drafts_by_account(drafts)
    write_json(output_dir / 'wechat_draft_summary.json', summary)
    return summary


def upload_ready_groups(plan, source_dirs, output_dir, workspace, client, bucket, uploader_args, *, before_group=None, source_failures=None):
    validate_plan(plan)
    output_dir = Path(output_dir)
    old_summary = output_dir / 'wechat_draft_summary.json'
    if old_summary.exists() and not (output_dir / 'progressive_plan.json').exists():
        require(not any(row.get('media_id') for row in read_json(old_summary).get('drafts', [])), 'progressive_legacy_receipt_requires_legacy_resume')
    failures, unreadable = {}, set()
    for group in plan['groups']:
        group_id = group['group_id']
        directory = group_directory(workspace, plan, group)
        stage = "restore"
        try:
            saved = restore_group(plan, group, directory, client, bucket)
            if source_failures and set(group["source_ids"]).intersection(source_failures):
                stage = "source_review"
                raise ProgressiveError("progressive_source_review_pending")
            if not set(group['source_ids']).issubset(source_dirs):
                continue
            if before_group is not None:
                stage = "review"
                if before_group(group, directory):
                    saved = restore_group(plan, group, directory, client, bucket)
            if saved.get('complete'):
                continue
            stage = "prepare"
            directory.mkdir(parents=True, exist_ok=True)
            binding_path = directory / 'progressive_sources.json'
            bindings = read_json(binding_path) if binding_path.exists() else {}
            for source in group['source_ids']:
                name = source_dirs[source].name
                require(name not in bindings or bindings[name] == source, 'progressive_source_basename_collision')
                bindings[name] = source
            write_json(binding_path, bindings)
            stage = "upload"
            upload_group(plan, group, source_dirs, directory, client, bucket, uploader_args)
        except Exception as error:
            failures[group_id] = group_failure(group, stage, error)
            if stage == "restore":
                # A partial download may contain stale local files. Keep the original
                # durable receipt intact and retry its exact group on the next pass.
                unreadable.add(group_id)
    summary = aggregate(plan, source_dirs, output_dir, workspace, failures=failures, unreadable=unreadable)
    if failures:
        print(json.dumps({"state": "partial", "group_failures": list(failures.values()),
                          "accepted_draft_count": summary["draft_count"]}), flush=True)
    return summary


def observe_accepted_drafts(drafts):
    """Read original IDs and resolve invalid IDs against the owning account once."""
    import requests
    from wechat_accounts import draft_account, draft_tokens
    from push_portal_translated_to_wechat_drafts import (
        WeChatError, article_prose_text, draft_news_items, get_draft, get_stable_access_token,
        sleep_before_wechat_retry,
    )
    from wechat_relocated_articles import verify_relocated

    tokens, token_errors, observed = {}, {}, []
    with requests.Session() as session:
        for draft in drafts:
            account = draft_account(draft)
            expected = draft['articles']
            row = {'account': draft.get('account'), 'media_id': draft['media_id'],
                   'expected_article_count': len(expected), 'ok': False}
            observed.append(row)
            if account not in tokens and account not in token_errors:
                try:
                    tokens[account] = draft_tokens(session, [draft], 120, get_stable_access_token)[account]
                except (WeChatError, requests.RequestException, ValueError) as error:
                    token_errors[account] = {'readback_error': 'account_token_unavailable',
                                             'token_errcode': getattr(error, 'errcode', None)}
            if account in token_errors:
                row.update(token_errors[account])
                continue
            for attempt in range(1, 4):
                try:
                    current = draft_news_items(get_draft(session, tokens[account], draft['media_id'], 120))
                    break
                except (WeChatError, requests.RequestException) as error:
                    code = getattr(error, 'errcode', None)
                    if attempt < 3 and code in (None, -1, 45011):
                        sleep_before_wechat_retry('draft/get', attempt, 3, 'temporary read failure')
                        continue
                    row.update(errcode=code, readback_error='original_read_failed')
                    break
            if 'readback_error' in row:
                continue
            row.update(id_exists=True, article_count=len(current))
            if len(current) != len(expected) or not all(
                    isinstance(item.get('title'), str) and item['title'].strip()
                    and isinstance(item.get('content'), str) and item['content'].strip() for item in current):
                row['readback_error'] = 'current_group_changed_or_incomplete'
                continue
            changed = [index for index, (actual, original) in enumerate(zip(current, expected), 1)
                       if actual.get('title') != original.get('title')
                       or actual.get('author', '') != original.get('author', '')
                       or article_prose_text(actual.get('content')) != article_prose_text(original.get('content'))]
            row.update(ok=True, editorial_changes_preserved=bool(changed), changed_article_indices=changed)
        return verify_relocated(drafts, observed, session, tokens, 120)


def current_presence_counts(observed, rows, drafts):
    """Keep first acceptance independent of the later, possibly partial observation."""
    from wechat_accounts import draft_account
    from wechat_relocated_articles import delivery_counts
    proofs = observed.get('drafts')
    version = observed.get('schema_version', 1)
    require(version in (1, 2) and isinstance(proofs, list) and len(proofs) == len(rows),
            'progressive_presence_incomplete')
    current = []
    for index, (proof, row) in enumerate(zip(proofs, rows), 1):
        expected = row['article_count']
        require(proof.get('media_id') == row['media_id'] and proof.get('account') == row.get('account'),
                'progressive_presence_owner_changed')
        if version == 1:
            require(proof.get('id_exists') is True and proof.get('article_count') == expected,
                    'progressive_presence_incomplete')
            current.append({**proof, 'ok': True, 'current_group_indices': [index]})
            continue
        status = proof.get('original_id_status')
        count = proof.get('verified_article_count')
        relocated = proof.get('relocated_article_count')
        indices = proof.get('current_group_indices')
        require(proof.get('progressive_group_id') == row['progressive_group_id']
                and proof.get('progressive_source_ids') == row['progressive_source_ids'], 'progressive_presence_owner_changed')
        require(proof.get('expected_article_count') == expected and type(count) is int and 0 <= count <= expected
                and isinstance(indices, list) and all(type(i) is int and i > 0 for i in indices)
                and bool(indices) == bool(count) and len(set(indices)) == len(indices) <= count,
                'progressive_presence_incomplete')
        if status == 'verified':
            changed = proof.get('changed_article_indices')
            valid = (proof.get('id_exists') is True and proof.get('ok') is True and len(indices) == 1
                     and proof.get('article_count') == count == expected and relocated == 0
                     and isinstance(changed, list) and all(type(i) is int and 1 <= i <= expected for i in changed)
                     and len(set(changed)) == len(changed) and proof.get('editorial_changes_preserved') is bool(changed))
        elif status == 'invalid_media_id':
            relocation = proof.get('relocation_status')
            outcomes = proof.get('relocation_articles')
            valid = (proof.get('original_id_errcode') == 40007 and proof.get('id_exists') is None
                     and count == relocated and proof.get('ok') is (count == expected)
                     and ((relocation == 'catalog_unavailable' and count == 0)
                          or (relocation == ('verified' if count == expected else 'unresolved')
                              and isinstance(outcomes, list) and len(outcomes) == expected
                              and outcomes.count('verified') == count)))
        else:
            valid = (status == 'unverified' and proof.get('ok') is False and count == relocated == 0
                     and proof.get('readback_error') in
                     ('account_token_unavailable', 'original_read_failed', 'current_group_changed_or_incomplete'))
        require(valid, 'progressive_presence_incomplete')
        current.append(proof)
    counts = delivery_counts(drafts, current)
    edited_groups = dict.fromkeys(counts['verified_draft_counts_by_alias'], 0)
    edited_articles = dict.fromkeys(edited_groups, 0)
    for draft, proof in zip(drafts, current):
        if proof.get('editorial_changes_preserved'):
            account = draft_account(draft)
            edited_groups[account] += 1
            if version == 1:
                # Older receipts recorded a group-level change flag only.
                edited_articles[account] = None
            else:
                edited_articles[account] += len(proof['changed_article_indices'])
    return {
        'original_readable_edited_drafts_by_account': edited_groups,
        'original_readable_edited_draft_count': sum(edited_groups.values()),
        'original_readable_edited_articles_by_account': edited_articles,
        'original_readable_edited_article_count': (None if None in edited_articles.values() else sum(edited_articles.values())),
        'current_presence_complete': counts['unverified_article_count'] == 0,
        'current_located_article_count': counts['verified_article_count'],
        'current_located_draft_count': counts['verified_draft_count'],
        'current_unlocated_article_count': counts['unverified_article_count'],
        'original_readable_article_count': counts['original_id_verified_article_count'],
        'original_readable_draft_count': counts['original_id_verified_draft_count'],
        'invalid_original_id_count': counts['missing_original_id_count'],
        'relocated_article_count': counts['relocated_article_count'],
        'current_located_articles_by_account': counts['verified_article_counts_by_alias'],
        'current_located_drafts_by_account': counts['verified_draft_counts_by_alias'],
    }


def validate_progressive_delivery(output_dir, plan, source_dirs=None, *, live=False):
    """Validate source-bound first acceptance, then read existing IDs without edits."""
    validate_plan(plan)
    output_dir = Path(output_dir)
    summary = read_json(output_dir / 'wechat_draft_summary.json')
    require(read_json(output_dir / 'progressive_plan.json') == plan, 'progressive_saved_plan_changed')
    require(summary.get('status') == 'verified' and summary.get('dry_run') is False and summary.get('publish') is False
            and summary.get('progressive_plan_sha256') == plan['plan_sha256'], 'progressive_delivery_incomplete')
    require(summary.get('source_report_count') == len(plan['sources']), 'progressive_source_inventory_incomplete')
    if source_dirs is not None:
        require(set(source_dirs) == {row['source_id'] for row in plan['sources']}, 'progressive_source_inventory_incomplete')
    selected = {row['source_id']: row for row in plan['sources'] if row['selected']}
    articles = summary.get('articles', [])
    policies = summary.get('skipped_title_policy', [])
    article_ids = [row.get('progressive_source_id') for row in articles]
    policy_ids = [row.get('progressive_source_id') for row in policies]
    require(len(article_ids + policy_ids) == len(set(article_ids + policy_ids))
            and set(article_ids + policy_ids) == set(selected), 'progressive_coverage_incomplete')
    require(summary.get('input_selected_count') == len(selected) and summary.get('selected_count') == len(articles)
            and summary.get('skipped_title_policy_count') == len(policies), 'progressive_count_mismatch')
    from verify_existing_wechat_drafts import load_drafts
    from push_portal_translated_to_wechat_drafts import draft_group_key
    drafts = load_drafts(output_dir, with_acceptance=True) if articles else []
    rows = summary.get('drafts', [])
    require(len(drafts) == summary.get('draft_count') == len(rows), 'progressive_draft_count_mismatch')
    delivered, media_ids = [], set()
    articles_by_source = {row['progressive_source_id']: row for row in articles}
    groups = {row['group_id']: row for row in plan['groups']}
    for row, payload in zip(rows, drafts):
        sources = row.get('progressive_source_ids', [])
        group = groups.get(row.get('progressive_group_id'))
        require(group and row.get('progressive_plan_sha256') == plan['plan_sha256']
                and group['account'] == row.get('account')
                and 0 < len(sources) <= plan['articles_per_draft'] and set(sources).issubset(articles_by_source)
                and sources == [source for source in group['source_ids'] if source in sources]
                and all(selected[source]['account'] == row.get('account') for source in sources)
                and len(sources) == row.get('article_count') == len(payload['articles']), 'progressive_draft_source_mismatch')
        require(row.get('group_key') == draft_group_key(payload['articles'], account=row.get('account')),
                'progressive_payload_changed')
        if row.get('account') is not None or 'report_dirs' in row:
            require([str(articles_by_source[source]['report_dir']) for source in sources] == row.get('report_dirs'),
                    'progressive_payload_source_order_changed')
        require(all(articles_by_source[source].get('wechat_title', item.get('title')) == item.get('title')
                    for source, item in zip(sources, payload['articles'])), 'progressive_payload_source_order_changed')
        identity = (row.get('account'), row.get('media_id'))
        require(identity not in media_ids and identity[1], 'progressive_media_duplicate')
        media_ids.add(identity)
        acceptance = row.get('draft_get', {})
        require(row.get('status') == 'verified' and all(acceptance.get(key) is True for key in
                ('ok', 'matches_editorial_contract', 'matches_expected_article_count', 'matches_expected_titles', 'matches_media_contract')),
                'progressive_initial_acceptance_missing')
        require(payload.get('initially_verified') is True, 'progressive_initial_acceptance_missing')
        require(acceptance.get('article_count') == len(sources) and acceptance.get('expected_article_count') == len(sources), 'progressive_initial_count_changed')
        delivered.extend(sources)
    require(len(delivered) == len(set(delivered)) and set(delivered) == set(article_ids), 'progressive_payload_partition_mismatch')
    # The first strict acceptance remains immutable. Later edits are observed,
    # never replaced by the original generated payload or reported as unchanged.
    presence_path = output_dir / 'progressive_presence.json'
    if live:
        observed = {'schema_version': 2, 'plan_sha256': plan['plan_sha256'],
                    'checked_at': datetime.now(timezone.utc).isoformat(),
                    'drafts': observe_accepted_drafts(drafts) if drafts else []}
        for proof, row in zip(observed['drafts'], rows):
            proof.update(progressive_group_id=row['progressive_group_id'], progressive_source_ids=row['progressive_source_ids'])
    else:
        observed = read_json(presence_path)
    require(observed.get('plan_sha256') == plan['plan_sha256'], 'progressive_presence_owner_changed')
    current = current_presence_counts(observed, rows, drafts)
    if live:
        write_json(presence_path, observed)
    image_verified = True
    for row in articles:
        source = selected[row['progressive_source_id']]
        report = Path(source_dirs[row['progressive_source_id']]) if source_dirs is not None else Path(row['report_dir'])
        status = read_json(report / 'status.json')
        require(status.get('original_pdf_sha256') == source['content_sha256'], 'progressive_final_source_changed')
        hashes = row.get('source_image_sha256')
        audit = row.get('progressive_initial_figure_audit') or {}
        valid_images = (isinstance(hashes, list) and row.get('source_image_count') == len(hashes)
                        and audit.get('source_id') == row['progressive_source_id']
                        and audit.get('content_sha256') == source['content_sha256']
                        and audit.get('source_image_sha256') == hashes
                        and audit.get('audit_sha256') == digest(encoded({key: value for key, value in audit.items() if key != 'audit_sha256'})))
        require(valid_images, 'progressive_initial_figure_audit_missing')
        image_verified = image_verified and valid_images
    from push_xhs_notes_to_wechat_drafts import xhs_article_title_metadata, hard_blocked_xhs_title_record
    for policy in policies:
        source_id = policy['progressive_source_id']
        report = Path(source_dirs[source_id]) if source_dirs is not None else Path(policy['report_dir'])
        require(read_json(report / 'status.json').get('original_pdf_sha256') == selected[source_id]['content_sha256'], 'progressive_policy_source_changed')
        audit = policy.get('progressive_policy_audit') or {}
        require(audit.get('source_id') == source_id and audit.get('content_sha256') == selected[source_id]['content_sha256']
                and audit.get('audit_sha256') == digest(encoded({key: value for key, value in audit.items() if key != 'audit_sha256'})), 'progressive_policy_evidence_missing')
        actual = hard_blocked_xhs_title_record(audit.get('metadata', {}))
        require(actual and all(policy.get(key) == actual.get(key) for key in ('skip_reason', 'hard_block_reason', 'matched_title', 'matched_title_field')), 'progressive_policy_unproven')
    result = {'ok': True, 'complete': True, 'delivery_complete': True, 'wechat_verified': True,
              'status': 'verified', 'verification_scope': 'progressive_initial_acceptance_and_separate_current_presence',
              'article_count': len(articles), 'draft_count': len(rows), 'source_report_count': len(plan['sources']),
              'expected_count': len(plan['sources']), 'expected_article_count': len(articles),
              'verified_article_count': len(articles), 'verified_draft_count': len(rows),
              'policy_excluded_count': len(policies), 'institution_excluded_count': 0,
              'accounted_report_count': len(articles) + len(policies), 'figure_verification_complete': image_verified,
              'editorial_changes_preserved': any(row.get('editorial_changes_preserved') for row in observed['drafts']),
              'initially_accepted_article_count': len(articles), 'initially_accepted_draft_count': len(rows), **current,
              'progressive_plan_sha256': plan['plan_sha256']}
    if any(source['account'] is not None for source in selected.values()):
        result['verified_drafts_by_account'] = verified_drafts_by_account(rows)
        result['verified_articles_by_account'] = {name: sum(selected[source]['account'] == account for source in article_ids) for account, name in ACCOUNT_NAMES.items()}
    write_json(output_dir / 'delivery_verification.json', result)
    return result


def validate_recovery_delivery(plan, article_root, output_dir):
    return validate_progressive_delivery(output_dir, plan, recovery_source_dirs(plan, article_root))


def resume_from_recovery(plan, article_root, output_dir, workspace, client, bucket, uploader_args=None):
    directories = recovery_source_dirs(plan, article_root)
    args = uploader_args or ['--dropbox-output-root', str(Path(article_root).parent), '--max-body-chars', '1200', '--min-inline-images', '3', '--max-inline-images', '3']
    # main() still expects its date-root to exist; the selected_reports override
    # supplies the authenticated recovery directories directly.
    date_root = Path(workspace) / '.progressive-input' / plan['date_folder']
    date_root.mkdir(parents=True, exist_ok=True)
    args = [*args, '--dropbox-output-root', str(date_root.parent)]
    with publisher_lease(plan, client, bucket):
        upload_ready_groups(plan, directories, output_dir, workspace, client, bucket, args)
        result = validate_progressive_delivery(output_dir, plan, directories, live=True)
        save_complete(plan, output_dir, client, bucket, directories)
        return result


def github_json(path):
    import requests
    repository = os.environ.get('GITHUB_REPOSITORY', '')
    require(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository) and os.environ.get('GH_TOKEN'), 'progressive_lease_owner_unavailable')
    response = requests.get(f'https://api.github.com/repos/{repository}/{path}',
                            headers={'Authorization': 'Bearer ' + os.environ['GH_TOKEN'], 'Accept': 'application/vnd.github+json'},
                            timeout=30, allow_redirects=False)
    require(response.status_code == 200, 'progressive_lease_owner_unavailable')
    return response.json()


def owner_jobs(owner):
    result = []
    for page in range(1, 21):
        payload = github_json(f"actions/runs/{owner['run_id']}/attempts/{owner['run_attempt']}/jobs?per_page=100&page={page}")
        rows = payload.get('jobs')
        require(isinstance(rows, list) and all(str(row.get('run_id')) == owner['run_id'] for row in rows), 'progressive_owner_job_inventory_invalid')
        result.extend(rows)
        if len(result) == payload.get('total_count') and result:
            require(len({row['id'] for row in result}) == len(result), 'progressive_owner_job_inventory_invalid')
            return result
        require(len(rows) == 100 and len(result) < payload.get('total_count', 0), 'progressive_owner_job_inventory_invalid')
    raise ProgressiveError('progressive_owner_job_inventory_invalid')


def publisher_owner():
    owner = {'run_id': os.environ.get('GITHUB_RUN_ID', ''), 'run_attempt': int(os.environ.get('GITHUB_RUN_ATTEMPT', '1'))}
    require(re.fullmatch(r'[1-9][0-9]*', owner['run_id']), 'progressive_publisher_identity_missing')
    job = os.environ.get('GITHUB_JOB', '')
    require(job, 'progressive_publisher_job_missing')
    display = os.environ.get('PUBLISHER_JOB_DISPLAY_NAME', job)
    require(display and display.strip() == display, 'progressive_publisher_job_missing')
    matches = [row for row in owner_jobs(owner)
               if row.get('name') == display or str(row.get('name', '')).endswith(' / ' + display)]
    require(len(matches) == 1 and matches[0].get('status') == 'in_progress', 'progressive_publisher_job_ambiguous')
    return {**owner, 'job_id': matches[0]['id'], 'job_name': matches[0]['name']}


def github_run_completed(owner):
    run = github_json(f"actions/runs/{owner['run_id']}")
    require(str(run.get('id')) == owner['run_id'] and run.get('head_repository', {}).get('full_name') == os.environ['GITHUB_REPOSITORY'], 'progressive_lease_owner_invalid')
    if run.get('status') == 'completed' or int(run.get('run_attempt', 0)) > owner['run_attempt']:
        return True
    if not owner.get('job_id'):
        return False
    matches = [row for row in owner_jobs(owner) if row.get('id') == owner['job_id'] and row.get('name') == owner['job_name']]
    require(len(matches) == 1, 'progressive_owner_job_missing')
    return matches[0].get('status') == 'completed'


@contextmanager
def publisher_lease(plan, client, bucket):
    key = progressive_prefix(plan['source_run_id'], plan['date_folder']) + '/publisher.json'
    previous, version = read_object(client, bucket, key)
    owner = publisher_owner()
    if previous and previous.get('state') == 'held':
        require(github_run_completed(previous['owner']), 'progressive_publisher_busy')
    lease = {'state': 'held', 'owner': owner, 'plan_sha256': plan['plan_sha256']}
    condition = {'IfMatch': version} if version else {'IfNoneMatch': '*'}
    client.put_object(Bucket=bucket, Key=key, Body=encoded(lease), ContentType='application/json', **condition)
    saved, lease_version = read_object(client, bucket, key)
    require(saved == lease, 'progressive_publisher_claim_unresolved')
    try:
        yield
    finally:
        client.put_object(Bucket=bucket, Key=key, Body=encoded({**lease, 'state': 'released'}),
                          ContentType='application/json', IfMatch=lease_version)


def save_complete(plan, output_dir, client, bucket, source_dirs):
    prefix = progressive_prefix(plan['source_run_id'], plan['date_folder'])
    require(set(source_dirs) == {row['source_id'] for row in plan['sources']}, 'progressive_completion_source_incomplete')
    # A later final retry must still support the normal source verifier/blog archive
    # after the producer's transient shard objects have been cleaned up.
    with tempfile.TemporaryDirectory(prefix='progressive-complete-') as temporary:
        source_root = Path(temporary)
        for source in plan['sources']:
            target = source_root / source['report_relative']
            shutil.copytree(source_dirs[source['source_id']], target)
            # source_pdf is part of the editorial/provenance binding. Preserve
            # producer bytes, including absolute staged paths and recovery names.
        upload_directory(source_root, prefix + '/sources.tar.gz', client=client, bucket=bucket)
    upload_directory(Path(output_dir), prefix + '/complete.tar.gz', client=client, bucket=bucket)
    marker = {'plan_sha256': plan['plan_sha256'], 'complete': True}
    client.put_object(Bucket=bucket, Key=prefix + '/complete.json', Body=encoded(marker), ContentType='application/json')


def completed_source_directories(plan, source_root, complete):
    """Read only a source snapshot authenticated by this plan's complete marker.

    Ordinary ready admission remains staged-name-only. A durable completion may
    originate from recovery, whose original filename and provenance must survive.
    """
    require(complete == {'plan_sha256': plan['plan_sha256'], 'complete': True}, 'progressive_complete_owner_changed')
    from wechat_editorial_binding import read_bound_article
    from report_extraction_source import resolve_extraction_source
    result = {}
    root = Path(source_root)
    for source in plan['sources']:
        relative = Path(source['report_relative'])
        require(re.fullmatch(r'shard_[0-9]+/[^/\\]+', str(relative))
                and relative.name not in {'.', '..'}, 'progressive_complete_source_path_invalid')
        report = root / relative
        require(not root.is_symlink() and not report.parent.is_symlink() and not report.is_symlink(), 'progressive_source_symlink')
        status = read_json(report / 'status.json')
        require(not (report / 'status.json').is_symlink() and not status.get('error')
                and (status.get('wechat_article') == 'wechat_article.md' or valid_wechat_skip(report, status))
                and status.get('original_pdf_sha256') == source['content_sha256']
                and Path(str(status.get('source_pdf', ''))).name in {source['source_pdf'], source['staged_name']},
                'progressive_complete_source_binding_mismatch')
        provenance = status.get('wechat_source_provenance')
        require(provenance is None or provenance.get('content_sha256') == source['content_sha256'], 'progressive_complete_provenance_mismatch')
        bound = valid_wechat_skip(report, status) or read_bound_article(report) is not None
        if not bound and (report / "wechat_flash.json").is_file():
            # A completed group can legitimately exclude a byte-bound Flash reading.
            # Match the receipt and the recorded policy decision before reusing it.
            from wechat_flash_receipt import load_receipt
            receipt = load_receipt(report, source_id=source["content_sha256"])
            proof = status.get("wechat_flash_guard") or {}
            from sensitive_content_guard import FLASH_GUARD_VERSION
            bound = (proof.get("state") == "blocked" and proof.get("policy_version") == FLASH_GUARD_VERSION
                     and bool(proof.get("reason")) and proof.get("markdown_sha256") == receipt["markdown_sha256"]
                     and digest((report / "wechat_article.md").read_bytes()) == receipt["markdown_sha256"])
        require(bound, 'progressive_complete_editorial_binding_invalid')
        resolve_extraction_source(report)
        result[source['source_id']] = report
    return result


def validate_source_root(source_root, workspace):
    """Only replace a contained input directory, never a symlinked runner path."""
    root = Path(os.path.abspath(source_root))
    base = Path(os.path.abspath(workspace))
    require(root != base and root.is_relative_to(base), 'progressive_source_root_outside_workspace')
    current = base
    require(not current.is_symlink(), 'progressive_source_root_symlink')
    for part in root.relative_to(base).parts:
        current /= part
        require(not current.is_symlink(), 'progressive_source_root_symlink')
    require(not root.exists() or root.is_dir(), 'progressive_source_root_not_directory')
    return root


def reset_source_root(source_root, workspace):
    root = validate_source_root(source_root, workspace)
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    return root


def report_draft_checkpoint(summary, github_output):
    if github_output and summary['draft_count']:
        with open(github_output, 'a', encoding='utf-8') as stream:
            stream.write('checkpoint_required=true\n')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--date-folder', required=True)
    parser.add_argument('--source-run-id', required=True)
    parser.add_argument('--source-sha', required=True)
    parser.add_argument('--shard-count', type=int, required=True)
    parser.add_argument('--reports-per-shard', type=int, required=True)
    parser.add_argument('--handoff-prefix', required=True)
    parser.add_argument('--workspace', type=Path, default=Path('.'))
    parser.add_argument('--dropbox-output-root', type=Path, default=Path('xhs_notes/dropbox'))
    parser.add_argument('--output-root', type=Path, default=Path('wechat_drafts/xhs_notes'))
    parser.add_argument('--expected-source-count', type=int, required=True)
    parser.add_argument('--articles-per-draft', type=int, default=3)
    parser.add_argument('--max-articles', default='all')
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--plan-only', action='store_true')
    parser.add_argument('--complete-final', action='store_true')
    args, upload_args = parser.parse_known_args(argv)
    require('--publish' not in upload_args, 'progressive_freepublish_requires_legacy_mode')
    client, bucket = build_r2_client(), r2_bucket()
    plan = create_plan(args.manifest, args.source_run_id, args.date_folder, args.source_sha,
                       args.reports_per_shard, args.articles_per_draft, args.max_articles, client, bucket)
    require(len(plan['sources']) == args.expected_source_count, 'progressive_expected_count_changed')
    if args.plan_only:
        print(json.dumps({'state': 'plan_ready', 'plan_sha256': plan['plan_sha256']}))
        return 0
    output_dir = args.output_root / args.date_folder
    github_output = os.environ.get('GITHUB_OUTPUT') if args.once else None
    source_root = validate_source_root(args.dropbox_output_root / args.date_folder, args.workspace)
    prefix = progressive_prefix(args.source_run_id, args.date_folder)
    with publisher_lease(plan, client, bucket):
        complete, _version = read_object(client, bucket, prefix + '/complete.json')
        if complete is not None:
            require(complete == {'plan_sha256': plan['plan_sha256'], 'complete': True}, 'progressive_complete_owner_changed')
            download_directory(prefix + '/complete.tar.gz', output_dir, client=client, bucket=bucket)
            if github_output:
                report_draft_checkpoint(read_json(output_dir / 'wechat_draft_summary.json'), github_output)
            if args.complete_final:
                reset_source_root(source_root, args.workspace)
                download_directory(prefix + '/sources.tar.gz', source_root, client=client, bucket=bucket)
                directories = completed_source_directories(plan, source_root, complete)
                # Remap runner-absolute paths from durable per-group receipts.
                for group in plan['groups']:
                    restore_group(plan, group, group_directory(args.workspace, plan, group), client, bucket)
                aggregate(plan, directories, output_dir, args.workspace)
                validate_progressive_delivery(output_dir, plan, directories, live=True)
            print(json.dumps({'state': 'already_complete', 'source_run_id': args.source_run_id}))
            return 0
        expected_prefix = f"_private-workflow-handoff/xhs/{args.source_run_id}/{args.date_folder}"
        require(args.handoff_prefix.rstrip('/') == expected_prefix, 'progressive_handoff_owner_invalid')
        # checkout clean:false can leave another producer's same-day articles.
        # Hash identity alone cannot attest that force_reprocess has completed.
        # Only this producer's private handoffs may populate the current inputs;
        # durable accepted groups live separately under .progressive-wechat.
        reset_source_root(source_root, args.workspace)
        for index in range(args.shard_count):
            key = args.handoff_prefix.rstrip('/') + f'/shard_{index}.tar.gz'
            try:
                download_directory(key, source_root / f'shard_{index}', client=client, bucket=bucket)
            except Exception as error:
                if str(getattr(error, 'response', {}).get('Error', {}).get('Code', '')) in {'NoSuchKey', '404', 'NotFound'}:
                    continue
                raise
        directories = restore_ready_sources(plan, source_root, client, bucket)
        uploader_args = ['--dropbox-output-root', str(args.dropbox_output_root), *upload_args]
        summary = upload_ready_groups(plan, directories, output_dir, args.workspace, client, bucket, uploader_args)
        report_draft_checkpoint(summary, github_output)
        if summary['status'] == 'verified' and len(directories) == len(plan['sources']):
            result = validate_progressive_delivery(output_dir, plan, directories, live=True)
            if args.complete_final:
                save_complete(plan, output_dir, client, bucket, directories)
            print(json.dumps({'state': 'complete', 'article_count': result['article_count'], 'draft_count': result['draft_count']}))
            return 0
        progress = {'state': 'partial', 'ready_source_count': len(directories),
                    'article_count': summary['selected_count'], 'draft_count': summary['draft_count']}
        if 'verified_drafts_by_account' in summary:
            progress['verified_drafts_by_account'] = summary['verified_drafts_by_account']
        print(json.dumps(progress, ensure_ascii=False))
        return 2 if args.complete_final or summary.get('group_failures') else 0


if __name__ == '__main__':
    raise SystemExit(main())
