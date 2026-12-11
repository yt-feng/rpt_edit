"""Use exact per-group acceptance receipts; only candidate counts may reach workflow logs."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import requests
import audit_frozen_wechat_candidates as frozen
import audit_wechat_article_presence as audit
from push_portal_translated_to_wechat_drafts import draft_group_key
from test_audit_wechat_article_presence import group, page


class FrozenCandidatesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.context = {'date_folder': '261211', 'source_run_id': '1234', 'progressive_plan_sha256': 'f' * 64,
                        'manifest_sha256': 'd' * 64}
        sha = self.context['progressive_plan_sha256']
        self.env = {'FROZEN_ARTICLE_RECEIPT_SHA256': frozen.digest(b'bytes'), 'SOURCE_RUN_ID': '1234',
                    'DELIVERY_CONTEXT_SHA256': frozen.digest(frozen.encode(self.context)), 'DATE_FOLDER': '261211',
                    'DELIVERY_MANIFEST_SHA256': self.context['manifest_sha256']}
        self.root = frozen.receipt_root(self.ws, self.context)
        self.write(self.ws / 'context.json', self.context)
        bundle = self.ws / 'checkpoint' / 'articles' / frozen.ARTICLE_RECEIPT
        bundle.parent.mkdir(parents=True)
        bundle.write_bytes(b'bytes')
        self.rows, observations = [], []
        for i in range(9):
            account = ('kc', 'tt', 'pankou')[i % 3]
            sources = [f'{i}a', f'{i}b']
            articles = [{'title': 'PRIVATE_TITLE_' + src, 'content': '<p>PRIVATE_BODY_' + src + '</p>'} for src in sources]
            payload = f'draft_payload_{i:02}.json'
            self.write(self.root / payload, {'account': account, 'articles': articles})
            accepted = {key: True for key in ('ok', 'matches_expected_titles', 'matches_editorial_contract',
                                              'matches_media_contract', 'matches_expected_article_count')}
            self.rows.append({'account': account, 'media_id': f'PRIVATE_ID_{i}', 'article_count': 2, 'report_dirs': sources,
                              'progressive_group_id': f'group{i}', 'progressive_source_ids': sources, 'payload': payload,
                              'group_key': draft_group_key(articles, account=account), 'status': 'verified',
                              'draft_get': dict(accepted, article_count=2, expected_article_count=2)})
            obs = {k: self.rows[-1][k] for k in ('account', 'media_id', 'progressive_group_id', 'progressive_source_ids')}
            obs.update(expected_article_count=2, ok=True, verified_article_count=2, relocated_article_count=0,
                       current_group_indices=[i + 1], original_id_status='verified', id_exists=True, article_count=2,
                       changed_article_indices=[], editorial_changes_preserved=False)
            if i == 2:
                obs.update(ok=False, verified_article_count=1, relocated_article_count=1, id_exists=None,
                           original_id_status='invalid_media_id', original_id_errcode=40007,
                           relocation_status='unresolved', relocation_articles=['verified', 'not_found'])
            observations.append(obs)
        self.write(self.root / 'wechat_draft_summary.json', dict(dry_run=False, publish=False, status='verified',
                   progressive_plan_sha256=sha, drafts=self.rows))
        proof = dict(schema_version=2, plan_sha256=sha, checked_at='2026-12-11', drafts=observations)
        self.write(self.root / 'progressive_presence.json', proof)
        counts = frozen.current_presence_counts(proof, self.rows, frozen.load_drafts(self.root, with_acceptance=True))
        self.delivery = dict(ok=True, delivery_complete=True, date_folder='261211', source_run_id='1234',
                             progressive_plan_sha256=sha, article_receipt_sha256=self.env['FROZEN_ARTICLE_RECEIPT_SHA256'],
                             initially_accepted_draft_count=9, draft_count=9, initially_accepted_article_count=18,
                             article_count=18, **counts)
        self.write(self.ws / 'wechat_delivery_receipt.json', self.delivery)

    @staticmethod
    def write(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def test_all_accounts_only_unlocated_distinct_candidates_and_endpoint_completeness(self):
        renamed = group('PRIVATE_NEW_ID', ['PRIVATE_NEW_TITLE'])
        renamed['content']['news_item'][0]['content'] = 'PRIVATE_BODY_2b'
        other = group('PRIVATE_PUBLISHED_ID', ['PRIVATE_TITLE_2b', 'PRIVATE_TITLE_2a'], published=True)
        buf = io.StringIO()
        with (patch.dict(os.environ, self.env), patch.object(audit, 'account_credentials', side_effect=lambda a: (a, 's')),
              patch.object(audit, 'get_stable_access_token', side_effect=lambda s, a, k, t: a) as auth,
              patch.object(audit, 'post_wechat_json', side_effect=[page([renamed]), page([other]), page([]),
                  requests.Timeout('PRIVATE_TOKEN'), page([]), page([other])]) as post,
              contextlib.redirect_stdout(buf)):
            self.assertEqual(frozen.main(['--workspace', str(self.ws)]), 0)
        self.assertEqual([c.args[1] for c in auth.call_args_list], ['kc', 'tt', 'pankou'])
        self.assertEqual(6, post.call_count)
        counts = json.loads(buf.getvalue())
        self.assertTrue(all(type(v) is int for v in counts.values()))
        self.assertNotIn('PRIVATE', buf.getvalue())
        self.assertEqual(counts['confirmed_by_diagnostic_count'], 0)
        self.assertEqual(counts['unlocated_articles_checked'], 1)
        self.assertEqual(counts['published_title_candidate_articles'], 1)
        self.assertEqual(counts['draft_changed_title_candidate_articles'], 1)
        self.assertEqual(counts['draft_title_candidate_articles'], 0)
        self.assertEqual(counts['published_complete_account_indexes'], 2)
        self.assertEqual(counts['draft_complete_account_indexes'], 3)
        private = (self.root / 'private-diagnostics' / 'frozen_presence_candidates.json').read_text()
        self.assertIn('PRIVATE_NEW_TITLE', private)
        self.assertIn('PRIVATE_TITLE_2b', private)
        self.assertNotIn('PRIVATE_TITLE_2a', private)
        self.assertNotIn('PRIVATE_BODY_', private)
        self.assertNotIn('PRIVATE_TOKEN', private)
        self.assertEqual(json.loads(private)['accounts']['kc']['articles'][0]['archived_article_index'], 1)

    def test_no_api_for_empty_unlocated_incomplete_acceptance_or_wrong_frozen_edition(self):
        with patch.object(frozen, 'authenticated_audit') as scan:
            self.assertEqual(frozen.run(self.ws, {}), {'candidate_diagnostic_run_count': 0})
            self.write(self.ws / 'wechat_delivery_receipt.json', {**self.delivery, 'current_unlocated_article_count': 0})
            self.assertEqual(frozen.run(self.ws, self.env), {'candidate_diagnostic_run_count': 0})
            self.write(self.ws / 'wechat_delivery_receipt.json', self.delivery)
            with self.assertRaisesRegex(ValueError, 'audit_delivery_changed'):
                frozen.run(self.ws, {**self.env, 'FROZEN_ARTICLE_RECEIPT_SHA256': '1' * 64})
            self.rows[8]['draft_get']['ok'] = False
            summary = frozen.read_json(self.root / 'wechat_draft_summary.json')
            summary['drafts'] = self.rows
            self.write(self.root / 'wechat_draft_summary.json', summary)
            with self.assertRaisesRegex(ValueError, 'audit_initial_acceptance_missing'):
                frozen.run(self.ws, self.env)
            scan.assert_not_called()

    def test_workflow_stores_private_details_after_advisory_step(self):
        yml = (Path(__file__).resolve().parents[1] / '.github/workflows/recover-report-article-delivery.yml').read_text()
        before, check = yml.split('      - name: Count unconfirmed', 1)
        step, after = check.split('      - name: Save accepted draft receipts', 1)
        self.assertIn('upload-wechat --workspace', before)
        self.assertIn("if: inputs.frozen_generation_attempt != ''", step)
        self.assertIn('continue-on-error: true', step)
        self.assertIn('audit_frozen_wechat_candidates.py', step)
        self.assertIn('save-receipts --workspace', after)
        self.assertNotIn('frozen_presence_candidates.json', after)
        for suffix in ('', '_TT', '_PANKOU'):
            self.assertIn('secrets.WECHAT_MP_APPSECRET' + suffix + ' }}', step)


if __name__ == '__main__':
    unittest.main()
