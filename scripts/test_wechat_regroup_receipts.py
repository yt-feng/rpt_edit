"""Test origin, original readback and full live coverage for combined production receipts."""
import copy
from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import regroup_wechat_drafts as regroup
import wechat_regroup_receipts as binding
from push_portal_translated_to_wechat_drafts import draft_group_key
from test_regroup_wechat_drafts import article, FakeWeChat
from wechat_attempt_history import HistoryError


DAY = date(2026, 11, 30)
REPO = "org/project"
WORKFLOW = ".github/workflows/institution-latest-pdf-to-wechat.yml"


class ReceiptBundleTests(unittest.TestCase):
    def test_only_exact_archive_after_successful_submission_is_accepted_for_failed_run(self):
        run = dict(id=101, status="completed", conclusion="failure", repository={"full_name": REPO},
                   head_repository={"full_name": REPO}, head_branch="main", event="workflow_dispatch",
                   run_attempt=1, head_sha="b" * 40, path=WORKFLOW)
        steps = [dict(name=n, status="completed", conclusion="success")
                 for n in ("Build and upload drafts", "Archive draft diagnostics")]
        job = dict(name="upload-wechat-drafts", run_id=101, run_attempt=1, status="completed",
                   conclusion="failure", steps=steps)
        artifact = dict(name="institution-wechat-drafts-261130-101-attempt-1", id=503, expired=False,
                        workflow_run={"id":101, "head_sha":"b" * 40})
        history = Mock()
        history.get.return_value, history.jobs.return_value, history.artifacts.return_value = run, [job], [artifact]
        self.assertEqual(binding.bind_upload(REPO, "101", DAY, history)["artifact_id"], 503)
        job["name"] = "Upload drafts"
        self.assertEqual(binding.bind_upload(REPO, "101", DAY, history)["artifact_id"], 503)
        job["name"] = "upload-wechat-drafts"
        for target, field, change in ((run,"head_repository",{"full_name":"another/repo"}), (run,"head_branch","topic"),
                                      (run,"path",".github/workflows/wechat-draft-readback.yml"),
                                      (run,"status","in_progress"), (run,"conclusion","cancelled"),
                                      (job,"run_attempt",2), (steps[0],"conclusion","failure"),
                                      (steps[1],"conclusion","skipped"), (artifact,"expired",True),
                                      (artifact,"name","institution-wechat-drafts-261129-101-attempt-1"),
                                      (artifact["workflow_run"],"head_sha","c" * 40)):
            with self.subTest(field=field), patch.dict(target, {field:change}), self.assertRaises(HistoryError):
                binding.bind_upload(REPO, "101", DAY, history)
        for extras in ("101", "", "../102", "102,102", "102,103,104,105"):
            with self.subTest(extras=extras), self.assertRaises(HistoryError):
                binding.run_ids("101", extras)

    def save_receipt(self, root, run, articles):
        dest = root / run
        dest.mkdir()
        payload = "draft_payload_01.json"
        (dest/payload).write_text(json.dumps({"articles":articles, "account":"tt"}))
        proof = dict.fromkeys(("ok","matches_expected_titles","matches_expected_article_count",
                                "matches_editorial_contract","matches_media_contract"), True)
        proof.update(article_count=len(articles), expected_article_count=len(articles))
        row = dict(media_id="old-" + run, account="tt", status="verified", article_count=len(articles),
                   group_key=draft_group_key(articles, account="tt"), draft_get=proof, payload=payload,
                   report_dirs=[f"source/{i}" for i in range(len(articles))])
        summary = dict(date_folder="261130", dry_run=False, publish=False, status="verified", drafts=[row])
        (dest/"wechat_draft_summary.json").write_text(json.dumps(summary))
        return dest/"wechat_draft_summary.json"

    def test_complete_live_members_bound_across_producers_and_preserved_in_current_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            articles = [article(i) for i in range(9)]
            records = [{"run_id":n,"artifact_id":i+1} for i,n in enumerate(("101","102","103"))]
            self.save_receipt(root,"101",articles[:6])
            self.save_receipt(root,"102",articles[6:8])
            source = self.save_receipt(root,"103",articles[8:])
            rows = regroup.bundled_source_drafts(root,records,DAY,101)
            api = FakeWeChat()
            mixed = [articles[i] for i in (1,2,8,3,7,0,4,6,5)]
            api.drafts["tt","current-1"] = mixed[:5]
            api.drafts["tt","current-2"] = mixed[5:]
            with (patch.object(regroup,"account_credentials",return_value=("appid","secret")),
                  patch.object(regroup,"read_complete_draft_catalog",side_effect=api.catalog),
                  patch.object(regroup,"get_draft",side_effect=api.get)):
                target = regroup.snapshot(rows,{"tt":"tt"},None,1,match_current=True)["tt"]
                self.assertEqual([g["articles"] for g in target["groups"]], [mixed[:3],mixed[3:6],mixed[6:]])
                self.assertEqual((api.adds, api.deletes), ([], []))
                with self.assertRaises(regroup.CohortMismatch):
                    regroup.snapshot(rows[:-1],{"tt":"tt"},None,1,match_current=True)
            pristine = json.loads(source.read_text())
            for corruption in ("date", "draft_get", "group_key"):
                data = copy.deepcopy(pristine)
                if corruption == "date":
                    data["date_folder"]="261129"
                elif corruption == "draft_get":
                    data["drafts"][0]["draft_get"]["matches_media_contract"]=False
                else:
                    data["drafts"][0]["group_key"]="wrong"
                source.write_text(json.dumps(data))
                with self.subTest(corruption=corruption), self.assertRaises(ValueError):
                    regroup.bundled_source_drafts(root,records,DAY,101)


if __name__ == "__main__":
    unittest.main()
