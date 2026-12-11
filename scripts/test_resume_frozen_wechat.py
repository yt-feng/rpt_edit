import hashlib
import json
import shutil
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import resume_frozen_wechat as frozen
from recovered_article_delivery import DeliveryError


class FrozenWechatTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.plan = {"plan_sha256": "a" * 64}
        self.group = {"source_ids": ["s1"], "group_id": "g1"}
        self.archive = {"metadata": {"s1": {"metadata": {"wechat_flash_guard_reason": "wechat_flash_guard_blocked"}}}, "articles": {}}
        self.put("progressive_prepared.json", self.archive)
        self.put("wechat_draft_summary.json", {"status": "skipped_title_policy", "articles": [], "drafts": [], "skipped_title_policy": [{"skip_reason": "wechat_flash_guard_blocked"}]})
        self.restore = patch.object(frozen.progressive, "restore_group", return_value={"complete": True}).start()
        self.save = patch.object(frozen.progressive, "save_group").start()
        self.addCleanup(patch.stopall)

    def put(self, name, obj):
        (self.root / name).write_text(json.dumps(obj))

    def reopen(self):
        frozen.reopen_exclusions(self.plan, self.group, self.root, {"s1"}, None, None)

    def test_rechecks_only_a_bound_legacy_verdict(self):
        self.assertTrue(frozen.stale_guard({"state": "blocked", "reason": "sensitive_api_hit"}))
        self.assertFalse(frozen.stale_guard({"state": "blocked", "reason": "sensitive_api_hit", "policy_version": frozen.FLASH_GUARD_VERSION}))
        self.assertFalse(frozen.stale_guard({"state": "blocked", "reason": "hard_title"}))

    def test_completed_exclusion_can_reopen_once_without_persisting_its_old_decision(self):
        self.reopen()
        self.assertFalse((self.root / "wechat_draft_summary.json").is_file())
        self.assertEqual(json.loads((self.root / "progressive_prepared.json").read_bytes())["metadata"], {})
        self.save.assert_called_once()
        self.put("draft_submission_group.json", {"media_id": "accepted-after-review"})
        self.reopen()
        self.save.assert_called_once()

    def test_pending_submission_prevents_reopening(self):
        self.put("draft_submission_pending.json", {"status": "submitting"})
        with self.assertRaisesRegex(DeliveryError, "mixed_submission"):
            self.reopen()
        self.save.assert_not_called()
        self.assertTrue((self.root / "wechat_draft_summary.json").is_file())

    def test_primary_and_recovered_source_merge_rechecks_working_copies(self):
        from wechat_flash_receipt import FORMAT, MODEL
        source_root = self.root / "original"
        plan = {"source_run_id": "123", "date_folder": "261210", "sources": []}
        for n in (1, 2):
            source_id = str(n)
            sha = source_id * 64
            row = {"source_id": source_id, "source_pdf": source_id + ".pdf", "content_sha256": sha,
                   "staged_name": source_id + ".pdf", "report_relative": f"shard_{n}/report{n}"}
            plan["sources"].append(row)
            item = source_root / row["report_relative"]
            item.mkdir(parents=True)
            md = f"# Report {n}\n\nBody"
            checksum = hashlib.sha256(md.encode()).hexdigest()
            progressive = frozen.progressive
            progressive.write_json(item / "wechat_flash.json", {
                "format": FORMAT, "model": MODEL, "source_id": sha, "source_text_sha256": "a"*64, "title": f"Report {n}",
                "markdown": md, "markdown_sha256": checksum, "figures": [],
            })
            progressive.write_json(item / "status.json", {"source_pdf": row["source_pdf"], "original_pdf_sha256": sha,
                "wechat_article": "wechat_article.md", **({"wechat_flash_guard": {"state": "blocked",
                "reason": "sensitive_api_hit", "markdown_sha256": checksum}} if n == 1 else {})})
            (item / "wechat_article.md").write_text(md)
        def fetch(key, dest, client, bucket):
            if key.endswith("shard_1.tar.gz"):
                shutil.copytree(source_root / "shard_1", dest)
        recovered = {"1": self.root / "unused", "2": source_root / "shard_2/report2"}
        with patch.object(frozen, "optional_download", side_effect=fetch), \
             patch.object(frozen.progressive, "recovery_source_dirs", return_value=recovered), \
             patch.object(frozen.progressive, "restore_ready_sources", side_effect=lambda plan, root, *_:
                          frozen.progressive.source_directories(plan, root)), \
             patch("sensitive_content_guard.guard_flash_article", return_value={"flash_guard": "passed"}) as check:
            dirs, stale, primary = frozen.prepare_sources(plan, self.root / "recovery", self.root, None, None)
        self.assertEqual((primary, stale), (1, {"1"}))
        self.assertEqual(set(dirs), {"1", "2"})
        self.assertEqual(check.call_count, 2)
        self.assertNotEqual(dirs["2"], recovered["2"])
        with patch.object(frozen, "optional_download", side_effect=fetch), \
             patch.object(frozen.progressive, "recovery_source_dirs", return_value=recovered), \
             patch.object(frozen.progressive, "restore_ready_sources", side_effect=lambda plan, root, *_:
                          frozen.progressive.source_directories(plan, root)), \
             patch("sensitive_content_guard.guard_flash_article") as guard, \
             patch("sensitive_content_guard.free_api_check") as external:
            copies, rechecked, primary = frozen.prepare_sources(plan, self.root / "recovery",
                self.root / "accepted", None, None, receipts_only=True)
            self.assertEqual((set(copies), rechecked, primary), ({"1", "2"}, set(), 1))
            guard.assert_not_called()
            external.assert_not_called()
            (recovered["2"] / "wechat_article.md").write_text("altered after acceptance")
            with self.assertRaisesRegex(DeliveryError, "frozen_article_changed"):
                frozen.prepare_sources(plan, self.root / "recovery", self.root / "changed", None, None,
                                       receipts_only=True)

    def test_completed_frozen_group_is_only_read_back_on_retry(self):
        from contextlib import nullcontext
        p = frozen.progressive
        plan = self.plan | {"date_folder": "261210", "source_run_id": "123", "groups": []}
        output = self.root / "out"
        output.mkdir()
        counts = {"primary_article_sources": 1, "legacy_guards_rechecked": 1}
        identity = {"frozen": True}
        def download(key, directory, **unused):
            directory.mkdir(parents=True)
            if key.endswith("/complete.tar.gz"):
                p.write_json(directory / "frozen_source_inventory.json", identity)
                p.write_json(directory / "frozen_review_counts.json", counts)
        with patch.object(p, "publisher_lease", return_value=nullcontext()), \
             patch.object(p, "read_object", return_value=({"plan_sha256": plan["plan_sha256"], "complete": True}, None)), \
             patch.object(p, "download_directory", side_effect=download), \
             patch.object(frozen, "source_inventory", return_value=({}, identity)), \
             patch.object(p, "aggregate"), patch.object(p, "upload_ready_groups") as upload, \
             patch.object(frozen, "prepare_sources") as recheck, \
             patch.object(p, "validate_progressive_delivery", return_value={"ok": True}) as live:
            result = frozen.resume(plan, self.root / "sealed", output, self.root, None, "bucket")
        self.assertTrue(result["ok"])
        self.assertEqual(result["legacy_guards_rechecked"], 0)
        self.assertTrue(live.call_args.kwargs["live"])
        upload.assert_not_called()
        recheck.assert_not_called()

    def test_all_group_acks_resume_without_submission_when_edition_marker_is_missing(self):
        from contextlib import nullcontext
        p = frozen.progressive
        groups = [{"group_id": "g1", "account": "kc"}, {"group_id": "g2", "account": "tt"}]
        plan = self.plan | {"date_folder": "261210", "source_run_id": "123", "groups": groups}
        output = self.root / "out"
        output.mkdir()
        drafts = [{"progressive_group_id": g["group_id"], "account": g["account"], "media_id": "id-" + g["group_id"],
                   "status": "verified", "draft_get": {"ok": True}} for g in groups]
        p.write_json(output / "wechat_draft_summary.json", {"progressive_plan_sha256": plan["plan_sha256"],
                     "status": "verified", "drafts": drafts})
        def restore(plan, group, directory, client, bucket):
            directory.mkdir(parents=True)
            p.write_json(directory / "wechat_draft_summary.json",
                         {"drafts": [d for d in drafts if d["progressive_group_id"] == group["group_id"]]})
            return {"complete": True}
        self.restore.side_effect = restore
        identity = {"plan_sha256": plan["plan_sha256"]}
        counts = {"ok": True}
        def verify(directory, plan, sources, *, live=False):
            presence = directory / "progressive_presence.json"
            if live:
                p.write_json(presence, {"checked": ["g1", "g2"]})
            self.assertEqual(p.read_json(presence), {"checked": ["g1", "g2"]})
            return counts
        with patch.object(p, "publisher_lease", return_value=nullcontext()), \
             patch.object(p, "read_object", return_value=(None, None)), \
             patch.object(frozen, "prepare_sources", return_value=({}, set(), 0)) as prepare, \
             patch.object(frozen, "source_inventory", return_value=({}, identity)), \
             patch.object(p, "aggregate", return_value={"status": "verified"}), \
             patch.object(p, "validate_progressive_delivery", side_effect=verify) as validator, \
             patch.object(p, "upload_ready_groups") as upload, \
             patch.object(p, "save_complete"):
            result = frozen.resume(plan, self.root / "sealed", output, self.root, None, "bucket")
            self.assertTrue(result["ok"])
            self.assertTrue(prepare.call_args.kwargs["receipts_only"])
            self.assertEqual(result["legacy_guards_rechecked"], 0)
            self.assertEqual(frozen.verify_frozen_delivery(plan, self.root, output), counts)
        self.assertEqual(self.restore.call_count, 2)
        self.assertEqual([call.kwargs.get("live", False) for call in validator.call_args_list], [True, False])
        upload.assert_not_called()

    def test_missing_previously_acknowledged_group_never_falls_back_to_upload(self):
        plan = self.plan | {"date_folder": "261210", "source_run_id": "123", "groups": [self.group]}
        self.put("wechat_draft_summary.json", {"status": "verified", "progressive_plan_sha256": plan["plan_sha256"],
                 "drafts": [{"progressive_group_id": "g1", "media_id": "old", "account": "tt"}]})
        self.restore.return_value = {"complete": False}
        with self.assertRaisesRegex(DeliveryError, "frozen_accepted_group_missing"):
            frozen.restore_accepted_groups(plan, self.root, self.root, None, None)

    def test_temporary_probe_failure_preserves_ordinary_group_isolation(self):
        plan = self.plan | {"date_folder": "261210", "source_run_id": "123", "groups": [self.group]}
        self.restore.side_effect = OSError("temporary read failure")
        self.assertFalse(frozen.restore_accepted_groups(plan, self.root, self.root, None, None))

    def test_verified_receipt_is_bound_to_original_source_date_and_count(self):
        config = dict(SOURCE_RUN_ID="48588432025", SOURCE_HANDOFF_RUN_ID="48588432025", SOURCE_KIND="mineru-recovery",
                      DATE_FOLDER="261210", EXPECTED_ARTICLES="54")
        data = dict(schema_version=1, source_run_id=config["SOURCE_RUN_ID"], date_folder="261210", source_report_count=54,
                    manifest_sha256="a"*64, context_sha256="b"*64, article_receipt_sha256="c"*64)
        self.put("pdf-source.json", data)
        result = frozen.frozen_outputs(self.root / "pdf-source.json", config)
        self.assertEqual(result["article_receipt_sha256"], data["article_receipt_sha256"])
        with self.assertRaisesRegex(DeliveryError, "identity"):
            frozen.frozen_outputs(self.root / "pdf-source.json", config | {"EXPECTED_ARTICLES": "55"})


if __name__ == "__main__":
    unittest.main()
