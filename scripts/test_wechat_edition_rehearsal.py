"""Rehearse a Daily edition and two late PDF deliveries with local service doubles."""
import copy
from datetime import date
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import regroup_wechat_drafts as regroup
import wechat_daily_edition as edition
from push_portal_translated_to_wechat_drafts import draft_group_key
from test_progressive_wechat_delivery import Store
from test_regroup_wechat_drafts import FakeWeChat, article
from wechat_accounts import ACCOUNT_NAMES


class EditionRehearsal(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.api = FakeWeChat()
        self.store = Store()
        self.receipts = []
        self.expected = {account: [] for account in ACCOUNT_NAMES}
        self.day = date(2026, 12, 2)
        for name in ('get', 'add', 'delete'):
            self.enterContext(patch.object(regroup, name + '_draft', getattr(self.api, name)))
        self.enterContext(patch.object(regroup, 'read_complete_draft_catalog', self.api.catalog))
        self.enterContext(patch.object(regroup, 'account_credentials', side_effect=lambda account: (account, 'fixture')))
        for account in ACCOUNT_NAMES:
            self.api.drafts[account, 'previous-day'] = [article('older-' + account)]

    def add_receipt_archive(self, run_id, prefix, counts):
        daily = prefix == 'xhs-notes'
        folder = '261201' if daily else '261202'
        directory = 'wechat_drafts/' + folder + '/'
        summary = dict(date_folder=folder, source='xhs_notes/dropbox' if daily else prefix,
                       dry_run=False, publish=False, status='verified', drafts=[])
        data = io.BytesIO()
        with ZipFile(data, 'w') as archive:
            for index, (account, count) in enumerate(counts.items(), 1):
                media = run_id + '-' + account
                rows = []
                for offset in range(count):
                    slug = f'{media}-{offset}'
                    row = article(slug)
                    row['content'] += f'<img alt="figure" src="https://mmbiz.qpic.cn/chart/{slug}/0">'
                    row.update(content_source_url='https://example.org/' + slug, pic_crop_1_1='0_0.1_1_0.9')
                    rows.append(row)
                self.api.drafts[account, media] = copy.deepcopy(rows)
                self.expected[account].extend(rows)
                group = hashlib.sha256(media.encode()).hexdigest()
                name = f'draft_payload_{group}_01.json' if daily else f'draft_payload_{index:02d}.json'
                proof = dict.fromkeys(('ok', 'matches_expected_titles', 'matches_expected_article_count',
                                       'matches_editorial_contract', 'matches_media_contract'), True)
                proof.update(article_count=count, expected_article_count=count)
                summary['drafts'].append(dict(
                    media_id=media, account=account, article_count=count, status='verified', draft_get=proof,
                    group_key=draft_group_key(rows, account=account), payload='/old/runner/' + name,
                    report_dirs=[f'/old/runner/{media}/{i}' for i in range(count)]))
                archive.writestr(directory + name, json.dumps(dict(account=account, articles=rows)))
            archive.writestr(directory + 'wechat_draft_summary.json', json.dumps(summary))
        receipt = dict(run_id=run_id, artifact_id=int(run_id), day_offset=int(daily))
        with patch.object(edition, 'github_api', side_effect=lambda repo, endpoint, stdout: stdout.write(data.getvalue())):
            edition.receipt_files('fixture/fixture', receipt, self.root / run_id)
        self.receipts.append(receipt)

    def reconcile(self, apply):
        drafts = regroup.bundled_source_drafts(self.root, self.receipts, self.day, '101', daily_edition=True)
        return regroup.reconcile_daily_edition(
            drafts, {account: account for account in ACCOUNT_NAMES}, None, self.day, apply, 1,
            lambda key: regroup.PrivateCheckpoint(self.store, 'fixture', key))

    def check_live_edition(self, report, expected_sizes):
        self.assertTrue(report['complete'], report)
        by_account = {row['account']: row for row in report['accounts']}
        for account, sizes in expected_sizes.items():
            self.assertEqual(sorted(by_account[ACCOUNT_NAMES[account]]['group_sizes']), sizes)
            self.assertEqual(self.api.drafts[account, 'previous-day'], [article('older-' + account)])
            groups = [rows for (owner, media), rows in self.api.drafts.items()
                      if owner == account and media != 'previous-day']
            self.assertEqual(sorted(map(len, groups)), sizes)
            self.assertCountEqual([row for group in groups for row in group], self.expected[account])

    def test_late_consulting_and_think_tank_reports_leave_ready_groups_intact(self):
        self.add_receipt_archive('101', 'xhs-notes', {'kc': 7, 'tt': 6, 'pankou': 5})
        preview = self.reconcile(False)
        self.assertEqual([sorted(row['group_sizes']) for row in preview['accounts']], [[2, 2, 3], [2, 2, 2], [1, 2, 2]])
        self.assertEqual((self.api.adds, self.api.deletes, self.store.rows), ([], [], {}))
        self.check_live_edition(self.reconcile(True), {'kc': [2, 2, 3], 'tt': [2, 2, 2], 'pankou': [1, 2, 2]})

        self.add_receipt_archive('102', 'consulting', {'kc': 2, 'tt': 1, 'pankou': 3})
        self.add_receipt_archive('103', 'institution', {'kc': 1, 'tt': 2, 'pankou': 3})
        sizes = {'kc': [1, 2, 2, 2, 3], 'tt': [1, 2, 2, 2, 2], 'pankou': [1, 2, 2, 3, 3]}
        before_retry = (len(self.api.adds), len(self.api.deletes), self.store.counter)
        final = self.reconcile(True)
        self.check_live_edition(final, sizes)
        self.check_live_edition(self.reconcile(True), sizes)
        self.assertEqual((len(self.api.adds), len(self.api.deletes), self.store.counter), before_retry)
        for row in final['accounts']:
            print(f"Fixture {row['account']} — {row['remaining_articles']} articles in {row['group_sizes']}")


if __name__ == '__main__':
    unittest.main()
