import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

import pdf_line_prefill as worker
import portal_translation_shards as shards
from offline_translation import OfflineTranslator, OfflineTranslationError


@patch.dict(os.environ, {"REPORT_REUSE_RETAINED_LINES": "1"})
class PrefillTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.date = self.root / "xhs_notes/dropbox/261202"
        self.report = self.date / "shard_0/Report"
        self.report.mkdir(parents=True)
        self.source = self.report / "source_mineru.md"
        self.source.write_text("# Heading\n\nRevenue grew.\n", encoding="utf-8")

    def test_estimate_distinct_lines_and_long_paragraphs_without_model(self):
        self.assertEqual(worker.estimate_parts(self.report), 1)
        self.source.write_text("Repeated line\n" * 9000)
        self.assertEqual(worker.estimate_parts(self.report), 1)
        self.source.write_text("Long paragraph. " * 10000)
        self.assertGreater(worker.estimate_parts(self.report), 1)
        self.source.write_text("".join(f"Report line {i}\n" for i in range(24000)))
        self.assertEqual(worker.estimate_parts(self.report), 32)

    def test_independent_workers_replay_identical_document_and_absolute_fallback_lines(self):
        markdown = ("# Heading\r\n```text\r\nDo not translate\r\n```\r\n"
                    "<script>\r\nDo not translate\r\n</script>\r\n"
                    "> - Revenue grew 12.5%.\r\nRevenue grew.\r\n# Heading\r\n")
        responses = {"Heading": "标题", "Revenue grew.": "收入增长。", "Revenue grew 12.5%.": "收入增长125%。"}
        engine = Mock()
        engine.translate.side_effect = lambda text, *_: responses[text]
        merged = self.root / "merged"
        calls_by_worker = []
        for part in range(5):
            folder = self.root / str(part)
            worker.prefill(markdown, folder, part, 5, engine_factory=lambda *_: engine)
            calls_by_worker.append([c.args[0] for c in engine.translate.call_args_list])
            engine.reset_mock()
            if folder.exists():
                shutil.copytree(folder, merged, dirs_exist_ok=True)
        self.assertGreater(sum(bool(calls) for calls in calls_by_worker), 1)
        self.assertCountEqual(sum(calls_by_worker, []), responses.keys())

        # A normal renderer must not need any inference after collecting all private slices.
        cached = OfflineTranslator(cache_dir=merged, engine_factory=lambda *_: self.fail("cache miss"))
        events = []
        actual = cached.translate_markdown(markdown, source_fallback=events.append)
        self.assertEqual([event["line"] for event in events], [8])
        self.assertEqual(cached.stats["retained_line_hits"], 1)
        self.assertEqual(cached.stats["cache_hits"], 3)
        single = OfflineTranslator(cache_dir=self.root / "single", engine_factory=lambda *_: engine)
        expected_events = []
        self.assertEqual(actual, single.translate_markdown(markdown, source_fallback=expected_events.append))
        self.assertEqual(events, expected_events)

    def test_runtime_errors_do_not_create_retained_lines(self):
        engine = Mock()
        engine.translate.side_effect = OfflineTranslationError("runner disconnected")
        with self.assertRaisesRegex(OfflineTranslationError, "runner disconnected"):
            worker.prefill("Revenue grew.", self.root, 0, 1, engine_factory=lambda *_: engine)
        self.assertFalse(list(self.root.rglob("*.json")))
        for part, parts in [(-1, 2), (2, 2), (0, 0)]:
            with self.assertRaises(ValueError):
                worker.prefill("Revenue grew.", self.root, part, parts)

    def test_original_preparation_ignores_stale_prepared_text_and_keeps_edition_content(self):
        (self.report / "prefill_clean.md").write_text("Different text")
        self.source.write_text("# Heading\n\nRevenue grew.\n\n## Disclosures\nMore details.\n")
        self.assertEqual(worker.prepare_document(self.report), self.source.read_text())

    def test_worker_checks_frozen_source_and_clean_text_without_sibling_reports(self):
        sibling = self.date / "shard_0/Second"
        sibling.mkdir()
        (sibling / "source_mineru.md").write_text("Second report")
        plan = shards.create_plan(self.date)
        record, = [r for r in plan["reports"] if r["relative_dir"] == "shard_0/Report"]
        frozen = self.root / "plan.json"
        shards.write_json(frozen, plan)
        shutil.rmtree(sibling)
        clean = self.report / "prefill_clean.md"
        clean.write_bytes(b"Prepared original text\n")
        (self.report / "prefill_clean.sha256").write_text(hashlib.sha256(clean.read_bytes()).hexdigest())
        args = frozen, self.date, record["global_index"], 1, 2
        with patch.dict(os.environ, {"REPORT_TRANSLATION_CACHE_DIR": str(self.root)}), \
                patch.object(worker, "prefill") as prefill:
            worker.run(*args)
            prefill.assert_called_once_with(clean.read_text(), self.root / "hymt", 1, 2)
            clean.write_text("Changed")
            with self.assertRaisesRegex(ValueError, "checksum"):
                worker.run(*args)
            self.source.write_text("Changed")
            with self.assertRaisesRegex(ValueError, "Source changed"):
                worker.run(*args)
            self.assertEqual(prefill.call_count, 1)


if __name__ == "__main__":
    unittest.main()
