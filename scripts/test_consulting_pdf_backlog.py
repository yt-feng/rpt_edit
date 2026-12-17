#!/usr/bin/env python3

import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import consulting_pdf_backlog as backlog


class PendingOriginals(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.queue = self.root / "pending.json"
        self.archive = self.root / "archive.jsonl"
        self.manifest = self.root / backlog.MANIFEST
        self.seen = self.root / "seen.json"
        self.bytes = b"%PDF-1.6\noriginal"
        self.item = {
            "institution": "mckinsey", "source_page_url": "https://pages.mckinsey.com/original.pdf",
            "pdf_url": "https://pages.mckinsey.com/original.pdf", "title": "Report",
            "bytes": len(self.bytes), "sha256": hashlib.sha256(self.bytes).hexdigest(),
            "date": "261129",
        }
        self.item["local_filename"] = f"McKinsey_Report_{backlog.short_hash(backlog.source_key(self.item))}.pdf"
        backlog.save(self.queue, [])
        self.archive.touch()
        backlog.save(self.seen, {"version": 1, "items": {}})
        self.discovery([self.item])

    def discovery(self, rows):
        backlog.save(self.manifest, {"date": "261130", "institutions": ["mckinsey"],
                                     "downloaded": rows, "downloaded_count": len(rows)})

    def handoff(self, rows):
        reports = []
        for index, row in enumerate(rows, 1):
            source = self.root / f"extracted-{index}"
            source.mkdir(exist_ok=True)
            backlog.save(source / "status.json", {
                "source_pdf": f"{index:04d}-" + row["local_filename"],
                "original_pdf_sha256": row["sha256"],
            })
            reports.append({"source_report_dir": str(source)})
        backlog.save(self.root / "translation_summary.json", {
            "reports": reports, "successful_count": len(reports), "failures": [],
        })
        backlog.acknowledge(self.root, self.queue, self.root)

    def fetch(self, session, urls, dest, timeout, size, **options):
        self.assertEqual(urls, [self.item["pdf_url"]])
        dest.write_bytes(self.bytes)
        return urls[0], "ok"

    def restore(self, fetch=None, discovery_exit=0):
        backlog.restore(self.root, self.queue, self.archive, self.seen,
                        fetch=fetch or self.fetch, discovery_exit=discovery_exit)

    def test_failed_build_survives_rotated_feed_and_acknowledges_once(self):
        backlog.stage(self.root, self.queue)
        backlog.stage(self.root, self.queue)
        self.assertEqual(backlog.read_json(self.queue), [self.item])
        self.discovery([])
        self.restore(discovery_exit=2)
        self.assertEqual((self.root / self.item["local_filename"]).read_bytes(), self.bytes)
        self.assertEqual(backlog.read_json(self.manifest)["downloaded"], [self.item])
        self.assertEqual(backlog.read_json(self.queue), [self.item])
        self.assertEqual(backlog.read_json(self.seen)["items"][backlog.source_key(self.item)]["status"], "downloaded")
        self.handoff([self.item])
        self.assertEqual(backlog.read_json(self.queue), [])

    def test_live_or_already_handed_off_original_never_redownloaded(self):
        backlog.stage(self.root, self.queue)
        self.restore(lambda *a, **kw: self.fail("live input redownloaded"))
        self.assertEqual(backlog.read_json(self.manifest)["downloaded_count"], 1)
        backlog.append_archive(self.archive, self.item)
        self.handoff([self.item])
        self.discovery([])
        self.restore(lambda *a, **kw: self.fail("archived input redownloaded"))
        self.assertEqual(backlog.read_json(self.manifest)["downloaded_count"], 0)
        self.assertEqual(backlog.read_json(self.queue), [])

    def test_changed_pdf_is_retained_for_retry_without_consuming_new_input(self):
        backlog.stage(self.root, self.queue)
        self.bytes = self.bytes[:-1] + b"X"
        self.discovery([])
        with self.assertRaisesRegex(RuntimeError, "remain unprocessed"):
            self.restore()
        self.assertFalse((self.root / self.item["local_filename"]).exists())
        self.assertEqual(backlog.read_json(self.seen)["items"], {})
        self.assertEqual(self.archive.read_text(), "")
        self.assertEqual(backlog.read_json(self.queue), [self.item])
        live = dict(self.item, title="New", source_page_url="https://pages.mckinsey.com/new.pdf")
        live["local_filename"] = f"McKinsey_New_{backlog.short_hash(backlog.source_key(live))}.pdf"
        self.discovery([live])
        backlog.stage(self.root, self.queue)
        self.restore()
        self.handoff([live])
        self.assertEqual(backlog.read_json(self.queue), [self.item])
        self.assertEqual(backlog.read_json(self.manifest)["downloaded"], [live])

    def test_partial_translation_acknowledges_only_handed_off_originals(self):
        second = dict(self.item, title="Second", source_page_url="https://pages.mckinsey.com/second.pdf")
        second["local_filename"] = f"McKinsey_Second_{backlog.short_hash(backlog.source_key(second))}.pdf"
        self.discovery([self.item, second])
        backlog.stage(self.root, self.queue)
        for row in [self.item, second]:
            backlog.append_archive(self.archive, row)
        self.handoff([second])
        self.assertEqual(backlog.read_json(self.queue), [self.item])
        self.discovery([])
        self.restore()
        self.assertEqual(backlog.read_json(self.manifest)["downloaded"], [self.item])
        self.assertEqual(len(self.archive.read_text().splitlines()), 2)
        self.handoff([self.item])
        self.assertEqual(backlog.read_json(self.queue), [])

    def test_replay_restores_only_exact_pending_batch_before_cross_day_recovery(self):
        backlog.stage(self.root, self.queue)
        raw = self.manifest.read_bytes()
        checksum = hashlib.sha256(raw).hexdigest()
        extra = dict(self.item, title="Other", source_page_url="https://pages.mckinsey.com/other.pdf")
        extra["local_filename"] = f"McKinsey_Other_{backlog.short_hash(backlog.source_key(extra))}.pdf"
        backlog.save(self.queue, [extra, self.item])
        dst = self.root / "replay"
        backlog.replay_manifest(dst, raw, "261130", checksum, self.queue, self.archive, self.seen, self.fetch)
        self.assertEqual(backlog.read_json(dst / backlog.MANIFEST)["downloaded"], [self.item])
        self.assertFalse((dst / extra["local_filename"]).exists())
        backlog.save(self.queue, [extra])
        with self.assertRaisesRegex(ValueError, "no longer pending"):
            backlog.replay_manifest(self.root / "again", raw, "261130", checksum,
                                    self.queue, self.archive, self.seen, self.fetch)
        with self.assertRaisesRegex(ValueError, "checksum"):
            backlog.replay_manifest(dst, raw, "261130", "a" * 64, self.queue, self.archive, self.seen, self.fetch)

    def test_replay_rejects_delivery_or_missing_checkpoint_in_an_earlier_attempt(self):
        gh = Mock(repository="example/reports")
        steps = [{"name": "Build Portal translated report PDFs", "conclusion": "failure"},
                 {"name": "Save completed private report translations even on failure", "conclusion": "success"},
                 {"name": "Upload translated reports to private R2 handoff", "conclusion": "skipped"}]
        jobs = {"jobs": [{"name": "fetch-and-build", "steps": steps},
                         {"name": "upload-wechat-drafts", "conclusion": "skipped"}], "total_count": 2}
        prior = {"jobs": [dict(jobs["jobs"][0]), dict(jobs["jobs"][1])], "total_count": 2}
        run = dict(id=42, path=".github/workflows/consulting-latest-pdf-to-wechat.yml",
                   head_branch="main", status="completed", conclusion="failure", run_attempt=2,
                   head_repository={"full_name": gh.repository})
        gh.api.side_effect = [run, prior, jobs]
        self.assertEqual(backlog.failed_artifact(gh, "42", "261211"), "consulting-pdf-run-261211-42-attempt-2")
        with patch.dict(prior["jobs"][1], conclusion="success"), self.assertRaisesRegex(ValueError, "delivery"):
            gh.api.side_effect = [run, prior]
            backlog.failed_artifact(gh, "42", "261211")
        run.update(event="schedule", conclusion="success")
        for page in (prior, jobs):
            page["jobs"][0]["conclusion"] = "failure"
        steps.append({"name": "Record incomplete scheduled work", "conclusion": "success"})
        gh.api.side_effect = [run, prior, jobs]
        self.assertEqual(backlog.failed_artifact(gh, "42", "261211"), "consulting-pdf-run-261211-42-attempt-2")
        for obj, change in ((run, dict(event="workflow_dispatch")), (steps[-1], dict(conclusion="skipped")),
                            (steps[0], dict(conclusion="success")), (prior["jobs"][0], dict(conclusion="success"))):
            with patch.dict(obj, change), self.assertRaises(ValueError):
                gh.api.side_effect = [run, prior, jobs]
                backlog.failed_artifact(gh, "42", "261211")
        prior["jobs"][1]["conclusion"] = "success"
        gh.api.side_effect = [run, prior]
        with self.assertRaisesRegex(ValueError, "delivery"):
            backlog.failed_artifact(gh, "42", "261211")

    def test_clean_zero_remains_distinct_from_failed_discovery(self):
        self.discovery([])
        with self.assertRaisesRegex(RuntimeError, "discovery"):
            self.restore(discovery_exit=2)
        self.restore()


if __name__ == "__main__":
    unittest.main()
