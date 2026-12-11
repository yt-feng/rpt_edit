"""Advisory lookup for initially accepted frozen articles missing from the latest readback."""
import argparse
import json
import os
from pathlib import Path
from time import monotonic

import requests

from audit_wechat_article_presence import authenticated_audit
from progressive_wechat_delivery import current_presence_counts
from recovered_article_delivery import (
    ARTICLE_RECEIPT, digest, encode, read_json, receipt_root, require, state,
)
from push_portal_translated_to_wechat_drafts import materialize_private_article_payload
from verify_existing_wechat_drafts import load_drafts
from wechat_accounts import ACCOUNT_NAMES


def unlocated(workspace, env):
    frozen = env.get('FROZEN_ARTICLE_RECEIPT_SHA256')
    if not frozen:
        return None
    context = state(workspace)
    require(digest(encode(context)) == env.get('DELIVERY_CONTEXT_SHA256')
            and context['date_folder'] == env.get('DATE_FOLDER')
            and context['source_run_id'] == env.get('SOURCE_RUN_ID')
            and context['manifest_sha256'] == env.get('DELIVERY_MANIFEST_SHA256'), 'audit_context_changed')
    root = receipt_root(workspace, context)
    delivery = read_json(workspace / 'wechat_delivery_receipt.json')
    plan_sha = context['progressive_plan_sha256']
    require(delivery.get('ok') is True and delivery.get('delivery_complete') is True
            and delivery.get('date_folder') == context['date_folder']
            and delivery.get('source_run_id') == context['source_run_id']
            and delivery.get('progressive_plan_sha256') == plan_sha
            and delivery.get('article_receipt_sha256') == frozen
            and frozen == digest((workspace / 'checkpoint' / 'articles' / ARTICLE_RECEIPT).read_bytes()),
            'audit_delivery_changed')
    if delivery['current_unlocated_article_count'] == 0:
        return None
    summary = read_json(root / 'wechat_draft_summary.json')
    proof = read_json(root / 'progressive_presence.json')
    require(proof.get('schema_version') == 2 and proof.get('plan_sha256') == plan_sha
            and summary.get('progressive_plan_sha256') == plan_sha and summary.get('status') == 'verified',
            'audit_presence_changed')
    rows = summary['drafts']
    drafts = load_drafts(root, with_acceptance=True)
    require(len(rows) == len(drafts) == delivery['initially_accepted_draft_count'] == delivery['draft_count']
            and sum(len(d['articles']) for d in drafts) == delivery['initially_accepted_article_count'] == delivery['article_count']
            and all(d['initially_verified'] for d in drafts), 'audit_initial_acceptance_missing')
    counts = current_presence_counts(proof, rows, drafts)
    require(all(delivery.get(key) == value for key, value in counts.items()), 'audit_observation_changed')
    wanted = []
    for row, draft, observation in zip(rows, drafts, proof['drafts']):
        require((draft.get('account'), draft['media_id']) == (row.get('account'), row['media_id'])
                and len(row['progressive_source_ids']) == len(draft['articles']), 'audit_owner_changed')
        if observation['ok']:
            continue
        outcomes = observation.get('relocation_articles')
        for pos, source in enumerate(row['progressive_source_ids']):
            if outcomes and outcomes[pos] == 'verified':
                continue
            article = materialize_private_article_payload([draft['articles'][pos]], '')[0]
            wanted.append(dict(media_id=row['media_id'], articles=[article], article_index=pos,
                               source_id=source, account=row['account']))
    require(len(wanted) == counts['current_unlocated_article_count']
            and len({r['source_id'] for r in wanted}) == len(wanted), 'audit_unlocated_set_changed')
    return root, {'source_run_id': context['source_run_id'], 'date_folder': context['date_folder'],
                  'plan_sha256': plan_sha, 'article_receipt_sha256': frozen, 'checked_at': proof['checked_at']}, wanted


def run(workspace, env):
    target = unlocated(workspace, env)
    if target is None:
        return {'candidate_diagnostic_run_count': 0}
    root, identity, wanted = target
    output = {'identity': identity, 'accounts': {}}
    counts = {'candidate_diagnostic_run_count': 1, 'unlocated_articles_checked': len(wanted),
              'endpoint_account_count': len(ACCOUNT_NAMES), 'confirmed_by_diagnostic_count': 0}
    found = {}
    for kind in ('draft', 'published'):
        counts[f'{kind}_complete_account_indexes'] = 0
        for label in ('title', 'changed_title'):
            found[f'{kind}_{label}_candidate_articles'] = set()
    deadline = monotonic() + 140
    with requests.Session() as session:
        for account in ACCOUNT_NAMES:
            result = authenticated_audit(wanted, session, 6, 10, 20, account=account,
                                         compare_prose=True, deadline=deadline)
            for kind, inventory in result['inventories'].items():
                counts[f'{kind}_complete_account_indexes'] += int(inventory['complete'])
            for row, article in zip(wanted, result['articles'], strict=True):
                article.update(source_id=row['source_id'], archived_account=row['account'],
                               archived_article_index=row['article_index'])
                for kind in ('draft', 'published'):
                    for match in article[kind]['candidates']:
                        label = 'title' if match['match_basis'] == 'normalized_title_only' else 'changed_title'
                        found[f'{kind}_{label}_candidate_articles'].add(row['source_id'])
                        if row['account'] != account:
                            match['same_archived_media_id'] = False
            output['accounts'][account] = result
    counts.update({key: len(sources) for key, sources in found.items()})
    output['counts'] = counts
    folder = root / 'private-diagnostics'
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / 'frozen_presence_candidates.json'
    with open(path, 'w', encoding='utf-8', opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        json.dump(output, stream, ensure_ascii=False)
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        counts = run(args.workspace, os.environ)
    except Exception:
        # Third-party errors and malformed private receipts may contain article text or credentials.
        counts = {'candidate_diagnostic_error_count': 1}
    print(json.dumps(counts))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
