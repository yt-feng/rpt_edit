"""Evidence and output checks for an interrupted Institution intake with partial overlap."""
from base64 import b64encode
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

import restore_failed_institution_sources_difference as recover
from restore_failed_institution_sources import short_hash


def report(number, date):
    url = f"https://www.adb.org/report/{number}"
    name = f"ADB_note{number}_{short_hash('adb:' + url)}.pdf"
    return dict(institution="adb", local_filename=name, date=date, source_page_url=url, pdf_url=url + ".pdf",
                published="2026-12-01", bytes=100, sha256=sha256(url.encode()).hexdigest())


class DifferenceTests(unittest.TestCase):
    def setUp(self):
        self.repo = "owner/repo"
        self.queue = {"workflow_runs": [{"id": value} for value in (30, 20, 10)]}
        self.api = {"actions/workflows/institution-latest-pdf-to-wechat.yml/runs?branch=main&per_page=3": self.queue}
        self.manifests = {}
        selectors = []
        for run, date, numbers in ((10, "261211", [1, 2, 3]), (20, "261212", [3, 4])):
            rows = [report(i, date) for i in numbers]
            raw = json.dumps(dict(downloaded=rows, date=date, downloaded_count=len(rows))).encode()
            self.manifests[str(run)] = raw
            selectors.append(f"{run}:{date}:{sha256(raw).hexdigest()}")
            base = f"actions/runs/{run}"
            self.api[base] = dict(id=run, path=recover.WORKFLOW, head_branch="main", event="schedule",
                                  repository=dict(full_name=self.repo), head_repository=dict(full_name=self.repo),
                                  status="completed", conclusion="failure" if run == 10 else "success", run_attempt=1)
            step = "Extract MinerU source and original images without paid copy"
            done = "skipped" if run == 10 else "success"
            jobs = [dict(name="prepare-institution", conclusion="success", steps=[dict(name=step, conclusion="success")]),
                    dict(name="fetch-and-build", conclusion=done),
                    dict(name="upload-wechat-drafts", conclusion=done,
                         steps=[dict(name="Verify complete current WeChat delivery", conclusion=done)])]
            jobs += [dict(name=f"translate-institution-report ({i})",
                          conclusion="failure" if run == 10 and i == 0 else "success")
                     for i in range(len(numbers))]
            self.api[base + "/attempts/1/jobs?per_page=100"] = dict(total_count=len(jobs), jobs=jobs)
            name = f"institution-pdf-run-{date}-{run}"
            self.api[base + "/artifacts?name=" + name] = dict(total_count=1, artifacts=[
                dict(name=name, size_in_bytes=1000, expired=False)])
        self.request = ":after:".join(selectors)
        self.receipt = dict(delivery_complete=True, wechat_verified=True, ok=True, dry_run=False,
                            status="verified", verified_draft_count=2, expected_count=2,
                            expected_article_count=2, verified_article_count=2)

    def read(self):
        def artifact(api, repo, run, name, path):
            if name == "institution-wechat-drafts-261212-20-attempt-1":
                self.assertEqual(path, "wechat_drafts/institutions/261212/delivery_verification.json")
                return json.dumps(self.receipt).encode()
            self.assertEqual(path, "_institution_latest_pdfs/institution_run_manifest.json")
            return self.manifests[run]
        with patch.object(recover, "artifact_file", artifact):
            return recover.reconcile(self.repo, self.api.__getitem__, self.request, "30")

    def test_exact_difference_keeps_reconciled_source_hashes_and_seen_keys(self):
        data, keys = self.read()
        originals = json.loads(self.manifests["10"])["downloaded"]
        self.assertEqual(data["downloaded"], originals[:2])
        self.assertEqual(set(keys.values()), {r["local_filename"] for r in originals[:2]})
        proof = data["recovery_difference"]
        self.assertEqual(proof["delivered_sha256"], [originals[2]["sha256"]])
        self.assertEqual(proof["recovered_sha256"], [r["sha256"] for r in originals[:2]])
        self.assertEqual(proof["completed_indices"], [1, 2])
        self.assertEqual(proof["request"], self.request)

    def test_queue_change_or_newer_schedule_stops_recovery(self):
        self.queue["workflow_runs"].insert(0, {"id": 40})
        with self.assertRaisesRegex(ValueError, "queue changed"):
            self.read()

    def test_handoff_retires_only_proven_adb_guids_on_the_next_regular_intake(self):
        with tempfile.TemporaryDirectory() as temp:
            feeds = Path(temp)
            queue = feeds / "pending_intake/adb.json"
            state = feeds / "seen_state.json"
            page = "https://www.adb.org/publications/rail"
            item = dict(source_url=page, title="Rail", published="2026-12-08", since_days=7, run_id="42",
                        observed_at="2026-12-11T00:00:00Z")
            payload = dict(schema=1, institution="adb", retry_at="", items={
                "123": item, "456": dict(item, source_url=page + "-other")})
            recover.write_json(queue, payload)
            name = f"ADB_Rail_{short_hash('adb:123')}.pdf"
            rows = [dict(report(1, "261211"), source_page_url=page, title="Rail", published=item["published"],
                         local_filename=name)]
            keys = {"recovered-publication:opaque": name}
            for old in ("pending", "duplicate_pdf", "downloaded"):
                recover.write_json(state, {"items": {"adb:123": {"status": old}}})
                with self.assertRaisesRegex(ValueError, "existing receipt"):
                    recover.handoff_keys(feeds, rows, keys)
            recover.write_json(state, {"items": {}})
            for change in (dict(title="Changed"), dict(published="2026-12-09"), dict(source_page_url=page + "-new"),
                           dict(local_filename="ADB_Rail_00000000.pdf")):
                with patch.dict(rows[0], change), self.assertRaisesRegex(ValueError, "queued ADB publication changed"):
                    recover.handoff_keys(feeds, rows, keys)
            selected = recover.handoff_keys(feeds, rows, keys)
            self.assertEqual(selected, {**keys, "adb:123": name})
            self.assertEqual(json.loads(state.read_bytes()), {"items": {}})
            recover.record_handoff(feeds, "261211", rows, selected)
            seen = json.loads(state.read_bytes())["items"]
            self.assertEqual({k: v["status"] for k, v in seen.items()}, {k: "downloaded" for k in selected})
            pending = recover.AdbIntake(queue, seen, datetime.now(timezone.utc))
            self.assertEqual(list(pending.items), ["456"])
            self.assertEqual(json.loads(queue.read_bytes()), payload)
            with self.assertRaisesRegex(ValueError, "existing receipt"):
                recover.handoff_keys(feeds, rows, keys)

    def test_fork_or_prior_delivery_stops_recovery(self):
        later = self.api["actions/runs/20"]
        for field in ("head_repository", "repository"):
            with patch.dict(later, {field: {"full_name": "fork/other"}}), self.assertRaisesRegex(ValueError, "untrusted"):
                self.read()
        old = self.api["actions/runs/10/attempts/1/jobs?per_page=100"]["jobs"]
        old[2]["conclusion"] = "success"
        with self.assertRaisesRegex(ValueError, "before"):
            self.read()

    def test_requires_live_complete_coverage_and_checkout_manifests(self):
        for change in (dict(verified_article_count=1), dict(expected_count=1), dict(dry_run=True),
                       dict(wechat_verified=False), dict(status="pending"), dict(verified_draft_count=0)):
            with patch.dict(self.receipt, change), self.assertRaisesRegex(ValueError, "incomplete"):
                self.read()
        for run, content in self.manifests.items():
            with patch.dict(self.manifests, {run: content + b" "}), self.assertRaisesRegex(ValueError, "checksum"):
                self.read()
        upload = self.api["actions/runs/20/attempts/1/jobs?per_page=100"]["jobs"][2]
        upload["steps"][0]["conclusion"] = "skipped"
        with self.assertRaisesRegex(ValueError, "not checked"):
            self.read()

    def test_rejects_renamed_or_changed_reports_and_ambiguous_overlap(self):
        prior = json.loads(self.manifests["10"])["downloaded"]
        same = prior[2]
        for later in ([same, same], prior, [report(4, "261212")], [dict(same, sha256="0" * 64)],
                      [dict(same, local_filename="renamed.pdf")], [dict(same, source_page_url="https://other.org")]):
            with self.assertRaises(ValueError):
                recover.difference(prior, later)

    def test_verified_artifact_bytes_must_match_digest_and_run_id(self):
        memory = BytesIO()
        with ZipFile(memory, "w") as z:
            z.writestr("manifest", b"actual")
        raw = memory.getvalue()
        artifact = dict(id=50, name="evidence", workflow_run={"id": 20}, size_in_bytes=len(raw),
                        expired=False, digest="sha256:" + sha256(raw).hexdigest())
        api = Mock(return_value=dict(total_count=1, artifacts=[artifact]))
        with patch.object(recover, "archive_bytes", return_value=raw):
            def read():
                return recover.artifact_file(api, self.repo, "20", "evidence", "manifest")
            self.assertEqual(read(), b"actual")
            for change in (dict(expired=True), dict(workflow_run={"id": 10}), dict(digest="sha256:" + "f" * 64)):
                with patch.dict(artifact, change), self.assertRaises(ValueError):
                    read()

    def test_bounded_reads_never_retry_identity_errors(self):
        with patch.object(recover.time, "sleep"):
            reader = Mock(side_effect=[recover.ReceiptSourceError("github_http_502"), OSError(), "ok"])
            self.assertEqual(recover.retry_read(reader), "ok")
            reader = Mock(side_effect=OSError("signed URL"))
            with self.assertRaisesRegex(ValueError, "unavailable"):
                recover.retry_read(reader)
            self.assertEqual(reader.call_count, 3)
            reader = Mock(side_effect=recover.ReceiptSourceError("github_http_403"))
            with self.assertRaisesRegex(ValueError, "403"):
                recover.retry_read(reader)
            self.assertEqual(reader.call_count, 1)

    def test_only_the_unfinished_worker_runs_and_prior_output_is_copied_to_new_prefix(self):
        data, _ = self.read()
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            recover.write_json(state / recover.MANIFEST, data)
            old = {"reports": ["a", "b", "c"]}
            selected = {"reports": ["a", "b"]}
            with patch.dict(os.environ, {"FAILED_INSTITUTION_REPLAY": self.request, "RUNNER_TEMP": temp}), \
                    patch.object(recover, "load_plan", side_effect=[old, selected]), \
                    patch.object(recover, "download_directory") as download, \
                    patch.object(recover, "rebind_shard") as rebind, \
                    patch.object(recover, "upload_directory") as upload:
                self.assertEqual(recover.reuse(state, "new"), [0])
                self.assertEqual(download.call_args.args[0],
                                 "_private-workflow-handoff/institutions/10/261211/translated_1.tar.gz")
                self.assertEqual(rebind.call_args.args[1:], (old, selected, 1))
                upload.assert_called_once_with(download.call_args.args[1], "new/translated_1.tar.gz",
                                               include_translated_pdfs=True)

    def test_rejects_unbound_original_before_reusing_or_sending_anything(self):
        data, _ = self.read()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / recover.MANIFEST).write_bytes(self.manifests["10"])
            name = "0001-" + data["downloaded"][0]["local_filename"][:-4]
            plan = dict(date_folder="261211", reports_per_shard=1, selected_count=3,
                        reports=[dict(global_index=1, relative_dir=name)])
            recover.write_json(root / name / "status.json", dict(original_pdf_sha256="0" * 64, source_pdf=name + ".pdf"))
            with patch.object(recover, "download_directory"), patch.object(recover, "load_plan", return_value=plan), \
                    patch.object(recover, "selected_report"), self.assertRaisesRegex(ValueError, "original changed"):
                recover.restore_sources(data, root, root)

    def test_rebind_private_shard_preserves_original_pdf_and_article_and_checks_ledger(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root / "portal_translated_reports/261211"
            output = directory / "01-note"
            output.mkdir(parents=True)
            hashes = {}
            for name in ("source_clean.md", "translated.md", "wechat_article.md", "portal_translated_report_01.pdf"):
                (output / name).write_bytes(name.encode())
                hashes[name] = recover.digest(output / name)
            pdf = hashes.pop("portal_translated_report_01.pdf")
            identity = dict(global_index=1, source_method="mineru", source_markdown="source_mineru.md",
                            source_sha256="a" * 64, source_provenance_sha256="b" * 64)
            receipt = dict(identity, source_report_dir="source/0001-report", translated_pdf_sha256=pdf,
                           wechat_edition_files=hashes)
            recover.write_json(output / "translation_status.json", receipt)
            summary = dict(plan_sha256="old", translation_shard_index=0, successful_count=1, failures=[],
                           reports=[dict(receipt, output_dir=str(output))])
            path = directory / "translation_shard_0.json"
            recover.write_json(path, summary)
            old = dict(plan_sha256="old", date_folder="261211", reports=[dict(identity, relative_dir="0001-report")])
            new = dict(old, plan_sha256="new")
            with self.assertRaisesRegex(ValueError, "changed report slot"):
                recover.rebind_shard(root, old, dict(new, reports=[dict(identity, source_sha256="c" * 64)]), 0)
            recover.rebind_shard(root, old, new, 0)
            self.assertEqual(json.loads(path.read_bytes()), dict(summary, original_plan_sha256="old", plan_sha256="new"))
            recover.write_json(directory / "translation_summary.json", summary)
            ledger = dict(request=self.request)
            data = dict(downloaded=[dict(local_filename="report.pdf")], recovery_difference=ledger)
            api = Mock(return_value=dict(encoding="base64", content=b64encode(json.dumps(ledger).encode())))
            recover.verify_staged(api, "30", data, directory)
            with self.assertRaisesRegex(ValueError, "committed difference"):
                recover.verify_staged(api, "30", dict(data, recovery_difference={}), directory)
            for filename in ("wechat_article.md", "portal_translated_report_01.pdf"):
                file = output / filename
                file.write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "translation or article changed"):
                    recover.verify_staged(api, "30", data, directory)
                file.write_bytes(filename.encode())


if __name__ == "__main__":
    unittest.main()
