"""Real recovered-source contracts, durable article progress and zero reparsing."""
from contextlib import ExitStack
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import recover_report_articles as articles
import pdf_to_xhs_batch as producer
import test_recover_durable_mineru_sources as mineru_fixture
import test_mineru_segmented_delivery as segment_fixture
import test_build_market_views_ocr_fallback as ocr_fixture
from wechat_editorial_binding import read_bound_article

TITLE = "国际清算银行：企业交付数量出现变化"
BODY = f"# {TITLE}\n\n本次样本记录了企业交付数量变化。\n\n## 企业样本提供交付证据\n\n企业产出保持稳定。\n"


class ArticleRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.args = producer.build_arg_parser().parse_args([])
        self.args.wechat_prompt_template = str(Path(__file__).resolve().parents[1] / self.args.wechat_prompt_template)
        self.calls = []

    def fixtures(self, cls):
        value = cls()
        value.setUp()
        self.addCleanup(value.doCleanups)
        return value

    def mineru(self, *, figures=False):
        fixture = self.fixtures(mineru_fixture.RecoveryTests)
        if figures:
            fixture.test_real_chart_wrapper_receipt_validates_fractional_page_status_map_and_proof()
        else:
            fixture.recover(recovery_execution_sha="b" * 40)
        return fixture

    def paid(self, *, fail_at=None):
        stack = ExitStack()
        def body(prompt, args, label, **kwargs):
            self.calls.append(prompt)
            if fail_at == len(self.calls):
                raise RuntimeError("PRIVATE model response must stay out of CLI")
            return BODY
        stack.enter_context(patch.object(producer, "safe_generate_text", side_effect=body))
        stack.enter_context(patch.object(producer, "wechat_title_from_filename", return_value=(TITLE, {
            "needs_model_repair": False, "selected_quality_issues": []})))
        for name in ("download_and_unzip", "run_source_batch", "download_cached_result", "mineru_tokens_from_env"):
            stack.enter_context(patch.object(producer, name, side_effect=AssertionError("MinerU must not run")))
        stack.enter_context(patch("requests.Session.request", side_effect=AssertionError("No external calls")))
        return stack

    def recover(self, fixture, *, expected=7, date="261003", kind="mineru-recovery", output=None, **kwargs):
        source = fixture.output if kind == "mineru-recovery" else fixture.root / "summaries" / "261005"
        return articles.recover_articles(source, kind, output or self.root / "articles", expected, date, self.args, **kwargs)

    def test_schema1_distinct_original_and_handoff_identity_and_zero_call_replay(self):
        fixture = self.mineru()
        source_before = articles.inventory(fixture.output)
        with self.paid():
            receipt = self.recover(fixture, source_run_id="123", source_execution_sha="a" * 40,
                source_handoff_run_id="456", source_handoff_execution_sha="b" * 40)
            self.assertEqual(len(self.calls), 7)
            before = articles.inventory(self.root / "articles")
            repeated = self.recover(fixture)
        self.assertEqual(receipt, repeated)
        self.assertEqual(len(self.calls), 7)
        self.assertEqual(articles.inventory(self.root / "articles"), before)
        self.assertEqual(articles.inventory(fixture.output), source_before)
        self.assertEqual((receipt["source_run_id"], receipt["source_handoff_run_id"]), ("123", "456"))
        self.assertEqual((receipt["source_execution_sha"], receipt["source_handoff_execution_sha"]), ("a" * 40, "b" * 40))
        self.assertEqual((receipt["complete"], receipt["report_count"]), (True, 7))
        self.assertTrue(all(row["editorial_binding"]["version"] == 2 for row in receipt["reports"]))
        self.assertEqual(fixture.provider.posts, [])

    def test_authenticated_primary_editions_keep_their_text_figures_and_guard_without_rebuying(self):
        from recovery_paid_wechat import retained_directory
        from wechat_flash_receipt import FORMAT, MODEL
        from wechat_flash_producer import reading, title_metadata
        from wechat_editorial_binding import bind_generated_article
        from wechat_image_quality import source_chart_images
        from test_wechat_flash_reading import EXAMPLE
        import progressive_wechat_delivery as progressive
        import shutil

        fixture = self.mineru(figures=True)
        _, plans = articles.load_sources(fixture.output, 'mineru-recovery', 7, '261003')
        primary_inputs, rows = {}, []
        for n, entry in enumerate(plans):
            identity = articles.digest((entry['source_pdf'] + '\0' + entry['content_sha256']).encode())
            row = dict(source_id=identity, content_sha256=entry['content_sha256'],
                       staged_name=entry['original_filename'], source_pdf=entry['source_pdf'])
            rows.append(row)
            if n > 1:
                continue
            native = self.root / 'primary' / str(n)
            shutil.copytree(entry['copy_root'], native)
            figures = source_chart_images(native, require_verified=True)
            self.assertTrue(figures)
            data = figures[0].read_bytes()
            digest = articles.digest(data)
            rel = f'assets/flash_{digest}.png'
            (native / rel).write_bytes(data)
            markdown = EXAMPLE + '\n\n[[FIG1]]\n'
            if n == 1:
                markdown = markdown.replace('高盛：库存见底', '高盛：北京库存见底', 1)
            source_digest = articles.digest((native / 'source_mineru.md').read_bytes())
            receipt = dict(format=FORMAT, model=MODEL, source_id=row['content_sha256'], source_text_sha256=source_digest,
                           markdown=markdown, markdown_sha256=articles.digest(markdown.encode()), title=markdown.splitlines()[0][2:],
                           figures=[dict(token='[[FIG1]]', path=rel, source_sha256=digest)])
            articles.write_json(native / 'wechat_flash.json', receipt)
            (native / 'wechat_article.md').write_text(markdown)
            status = articles.read_json(native / 'status.json')
            status.update(title_metadata(receipt), source_pdf=row['staged_name'], original_pdf_sha256=row['content_sha256'],
                          wechat_article='wechat_article.md', source_markdown='source_mineru.md')
            self.assertTrue(bind_generated_article(native, status))
            articles.write_json(native / 'status.json', status)
            primary_inputs[identity] = (row, native)
        results = [dict(hit=False, hits=[], errors=[])]
        with self.paid(), patch('sensitive_content_guard.free_api_check', side_effect=results) as screen:
            receipt = self.recover(fixture, primary_editions=primary_inputs)
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(screen.call_count, 1)  # The second piece matches the explicit title policy.
        root = self.root / 'articles'
        unpacked = progressive.recovery_source_dirs(dict(sources=rows), root)
        for n, (identity, (row, native)) in enumerate(primary_inputs.items()):
            directory = retained_directory(root / receipt['reports'][n]['directory'])
            self.assertEqual(unpacked[identity], directory)
            self.assertEqual((directory / 'wechat_article.md').read_bytes(), (native / 'wechat_article.md').read_bytes())
            before = articles.read_json(native / 'wechat_flash.json')
            self.assertEqual((directory / before['figures'][0]['path']).read_bytes(), (native / before['figures'][0]['path']).read_bytes())
            status = articles.read_json(directory / 'status.json')
            self.assertEqual(status['wechat_flash_guard']['state'], ('passed', 'blocked')[n])
            wrapper = directory.parent.parent
            upstream = articles.read_json(wrapper / 'status.json')
            with patch('wechat_flash_reading.generate_reading', side_effect=AssertionError('unexpected second generation')):
                if n == 0:
                    output = reading(wrapper, self.root / 'portal-approved', 'different OCR extraction', '', '', upstream, offline=True)
                    self.assertEqual(output['markdown_sha256'], before['markdown_sha256'])
                else:
                    with self.assertRaisesRegex(ValueError, 'screening'):
                        reading(wrapper, self.root / 'portal-blocked', '', '', '', upstream, offline=True)
            self.assertEqual((wrapper / 'wechat_article.md').is_file(), n == 0)
        with self.paid(), patch('sensitive_content_guard.free_api_check', side_effect=AssertionError('unnecessary guard')):
            self.assertEqual(self.recover(fixture, primary_editions=primary_inputs), receipt)
        self.assertEqual(len(self.calls), 5)
        (directory / 'wechat_article.md').write_text('modified')
        with self.assertRaises((ValueError, articles.ArticleRecoveryError)):
            progressive.recovery_source_dirs(dict(sources=rows), root)

    def test_recovery_counts_generated_only_exclusions_without_creating_or_requiring_an_article(self):
        fixture = self.mineru()
        with self.paid(), patch.object(producer, "safe_generate_text", side_effect=[BODY + "\nJefferies Research", *([BODY] * 6)]):
            receipt = self.recover(fixture)
        self.assertEqual(7, receipt["report_count"])
        skipped = [r for r in receipt["reports"] if r.get("wechat_skip_reason") == "jefferies_report"]
        self.assertEqual(1, len(skipped))
        directory = self.root / "articles" / skipped[0]["directory"]
        self.assertFalse((directory / "wechat_article.md").exists())
        self.assertNotIn("editorial_binding", skipped[0])
        with self.paid():
            self.assertEqual(self.recover(fixture), receipt)
        # The same package cannot hide a missing eligible article behind an exclusion marker.
        skipped[0]["wechat_skip_evidence"]["source_sha256"] = "f" * 64
        articles.write_json(self.root / "articles" / articles.RECEIPT, receipt)
        with self.assertRaisesRegex(articles.ArticleRecoveryError, "article_skip_evidence_invalid"):
            articles.validate_articles(self.root / "articles", 7, "261003")

    def test_real_fractional_pdf_figures_survive_generation_and_strict_validation(self):
        fixture = self.mineru(figures=True)
        with self.paid():
            receipt = self.recover(fixture)
        root = self.root / "articles"
        self.assertEqual(articles.validate_articles(root, 7, "261003"), receipt)
        for row in receipt["reports"]:
            directory = root / row["directory"]
            status = articles.read_json(directory / "status.json")
            self.assertEqual(status["images"], ["assets/source_image_01.png"])
            self.assertEqual((directory / status["images"][0]).read_bytes(),
                             (fixture.output / row["directory"] / status["images"][0]).read_bytes())
            self.assertIn(status["images"][0], read_bound_article(directory).article)

    def test_schema2_40_real_pdfs_include_202_page_segmented_source_without_provider_calls(self):
        fixture = self.fixtures(segment_fixture.SegmentedDeliveryTests)
        source_receipt = fixture.recover(recovery_execution_sha="b" * 40)
        self.assertEqual(source_receipt["schema_version"], 2)
        self.assertEqual(source_receipt["reports"][36]["delivery"]["kind"], "page_segments")
        posts = copy.deepcopy(fixture.provider.posts)
        with self.paid(), patch.object(fixture.provider, "poll", side_effect=AssertionError("No provider GET required")):
            receipt = self.recover(fixture, expected=40, date="261009", source_run_id="123",
                source_handoff_run_id="456", source_execution_sha="a" * 40, source_handoff_execution_sha="b" * 40)
        self.assertEqual((receipt["report_count"], len(self.calls)), (40, 40))
        self.assertEqual(fixture.provider.posts, posts)
        directory = self.root / "articles" / receipt["reports"][36]["directory"]
        self.assertEqual(articles.read_json(directory / "status.json")["mineru_state"], "segmented_complete")

    def test_failure_checkpoints_completed_articles_and_resumes_only_missing_items(self):
        fixture = self.mineru()
        with self.paid(fail_at=3), self.assertRaises(articles.ArticleRecoveryError) as failure:
            self.recover(fixture)
        self.assertEqual(failure.exception.source_ordinal, 3)
        output = self.root / "articles"
        self.assertFalse((output / articles.RECEIPT).exists())
        self.assertEqual(sum(read_bound_article(path) is not None for path in output.glob("report_*")), 2)
        before = len(self.calls)
        with self.paid():
            receipt = self.recover(fixture)
        self.assertEqual(len(self.calls) - before, 5)
        self.assertEqual(receipt["report_count"], 7)

    def test_unknown_identity_missing_source_and_zero_count_fail_before_paid_call(self):
        fixture = self.mineru()
        for change in ({"source_run_id": "456"}, {"source_handoff_run_id": "123"},
                       {"source_execution_sha": "b" * 40}, {"source_handoff_execution_sha": "a" * 40},
                       {"expected": 0}, {"expected": 6}):
            with self.subTest(change=change), self.paid(), self.assertRaises(Exception):
                self.recover(fixture, **change)
            self.assertEqual(self.calls, [])
        report = next(fixture.output.glob("report_*"))
        (report / "source_mineru.md").write_text("unexpected extraction")
        with self.paid(), self.assertRaises(Exception):
            self.recover(fixture)
        self.assertEqual(self.calls, [])

    def test_changed_output_text_or_receipt_cannot_pass_even_with_fresh_inventory_hashes(self):
        fixture = self.mineru()
        with self.paid():
            receipt = self.recover(fixture)
        output = self.root / "articles"
        article = output / receipt["reports"][0]["directory"] / "wechat_article.md"
        article.write_text(BODY + "untracked content")
        receipt["files"] = articles.inventory(output, exclude=(articles.RECEIPT,))
        articles.write_json(output / articles.RECEIPT, receipt)
        with self.assertRaises(articles.ArticleRecoveryError):
            articles.validate_articles(output, 7, "261003")

    def test_new_recovery_bookkeeping_reuses_original_complete_package_byte_for_byte(self):
        fixture = self.mineru()
        with self.paid():
            receipt = self.recover(fixture)
        before = articles.inventory(self.root / "articles")
        source = articles.read_json(fixture.output / mineru_fixture.r.RECEIPT)
        source.update(recovery_run_id="999", recovery_execution_sha="d" * 40, provider_posts=0)
        articles.write_json(fixture.output / mineru_fixture.r.RECEIPT, source)
        with self.paid():
            second = self.recover(fixture, source_handoff_run_id="999", source_handoff_execution_sha="d" * 40)
        self.assertEqual(second, receipt)
        self.assertEqual(second["source_handoff_run_id"], "456")
        self.assertEqual(articles.inventory(self.root / "articles"), before)
        self.assertEqual(len(self.calls), 7)

    def ocr(self, *, partial=False, cache_recovery=False):
        fixture = self.fixtures(ocr_fixture.OCRSynthesisTests)
        manifest = fixture.originals_fixture(count=2, pages=2)
        if cache_recovery:
            rows = articles.read_json(manifest)
            for row in rows:
                row['dropbox_path'] = '/reports/261005/' + Path(row['process_local_path']).name
            articles.write_json(manifest, rows)
        if partial:
            def extract(path, **kwargs):
                if path.name.startswith("02"):
                    raise ValueError("No source")
                return fixture.extract_fixture(path, **kwargs)
            fixture.build(manifest, count=2, extractor=extract)
        else:
            fixture.build(manifest, count=2)
        if cache_recovery:
            from market_views_publication import RECEIPT_NAME, OCR_CACHE_RECOVERY_WORKFLOW
            from private_market_ocr_checkpoint import checkpoint_key
            root = fixture.root / 'summaries/261005'
            receipt = articles.read_json(root / RECEIPT_NAME)
            receipt['cache_recovery'] = {
                'schema_version': 1, 'workflow': OCR_CACHE_RECOVERY_WORKFLOW,
                'recovery_run_id': '456', 'recovery_execution_sha': 'b' * 40,
                'source_run_id': receipt['source_run_id'], 'source_execution_sha': receipt['execution_sha'],
                'manifest_sha256': receipt['selected_manifest_sha256'],
                'checkpoint_identity': Path(checkpoint_key(manifest, '261005', 2)).name[:-7],
                'archive_sha256': 'c' * 64, 'archive_size_bytes': 2397894,
                'cache_only': True, 'ocr_calls': 0, 'provider_posts': 0}
            articles.write_json(root / RECEIPT_NAME, receipt)
        return fixture

    def test_cache_recovered_ocr_generates_and_replays_with_distinct_original_and_handoff_identity(self):
        fixture = self.ocr(cache_recovery=True)
        source = fixture.root / 'summaries/261005'
        before = articles.inventory(source)
        identity = dict(source_run_id='37388263555', source_execution_sha='a' * 40,
                        source_handoff_run_id='456', source_handoff_execution_sha='b' * 40)
        with self.paid():
            receipt = self.recover(fixture, expected=2, date='261005', kind='ocr-synthesis', **identity)
            completed = articles.inventory(self.root / 'articles')
            repeated = self.recover(fixture, expected=2, date='261005', kind='ocr-synthesis', **identity)
        self.assertEqual(receipt, repeated)
        self.assertEqual(articles.inventory(self.root / 'articles'), completed)
        self.assertEqual(articles.inventory(source), before)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all('LAST_PAGE_FACT' in prompt for prompt in self.calls))
        self.assertEqual((receipt['source_run_id'], receipt['source_handoff_run_id']), ('37388263555', '456'))
        self.assertEqual((receipt['source_execution_sha'], receipt['source_handoff_execution_sha']), ('a' * 40, 'b' * 40))
        self.assertEqual(articles.validate_articles(self.root / 'articles', 2, '261005'), receipt)

    def test_cache_recovery_rejects_wrong_or_self_asserted_lineage_before_article_calls(self):
        fixture = self.ocr(cache_recovery=True)
        from market_views_publication import RECEIPT_NAME
        root = fixture.root / 'summaries/261005'
        baseline = articles.read_json(root / RECEIPT_NAME)
        identities = ({}, {'source_handoff_run_id': '456'},
                      {'source_handoff_run_id': '456', 'source_handoff_execution_sha': 'c' * 40},
                      {'source_handoff_run_id': '37388263555', 'source_handoff_execution_sha': 'a' * 40})
        for identity in identities:
            with self.subTest(identity=identity), self.paid(), self.assertRaises(ValueError):
                self.recover(fixture, expected=2, date='261005', kind='ocr-synthesis', **identity)
        mutations = [('workflow', '.github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml'),
                     ('source_run_id', '777'), ('source_execution_sha', 'c' * 40),
                     ('recovery_run_id', '777'), ('recovery_execution_sha', 'c' * 40),
                     ('manifest_sha256', 'c' * 64), ('checkpoint_identity', 'd' * 64),
                     ('archive_sha256', 'invalid'), ('archive_size_bytes', True),
                     ('cache_only', False), ('ocr_calls', 1), ('provider_posts', True),
                     ('extra_unchecked_identity', 'other')]
        for field, value in mutations:
            changed = copy.deepcopy(baseline)
            changed['cache_recovery'][field] = value
            articles.write_json(root / RECEIPT_NAME, changed)
            with self.subTest(field=field), self.paid(), self.assertRaises(ValueError):
                self.recover(fixture, expected=2, date='261005', kind='ocr-synthesis',
                    source_handoff_run_id='456', source_handoff_execution_sha='b' * 40)
        self.assertEqual(self.calls, [])
        baseline.pop('cache_recovery')
        articles.write_json(root / RECEIPT_NAME, baseline)
        with self.paid(), self.assertRaises(ValueError):
            self.recover(fixture, expected=2, date='261005', kind='ocr-synthesis',
                source_handoff_run_id='456', source_handoff_execution_sha='b' * 40)

    def test_completed_ocr_articles_recheck_recovery_lineage_even_after_file_inventory_rehash(self):
        fixture = self.ocr(cache_recovery=True)
        with self.paid():
            self.recover(fixture, expected=2, date='261005', kind='ocr-synthesis',
                source_handoff_run_id='456', source_handoff_execution_sha='b' * 40)
        output = self.root / 'articles'
        source = articles.read_json(output / articles.PROVENANCE)
        source['manifest_sha256'] = 'f' * 64
        articles.write_json(output / articles.PROVENANCE, source)
        receipt = articles.read_json(output / articles.RECEIPT)
        receipt['files'] = articles.inventory(output, exclude=(articles.RECEIPT,))
        articles.write_json(output / articles.RECEIPT, receipt)
        with self.assertRaisesRegex(articles.ArticleRecoveryError, 'source_receipt_identity'):
            articles.validate_articles(output, 2, '261005')

    def test_real_ocr_receipt_uses_raw_page_text_not_summaries_and_distinct_binding(self):
        fixture = self.ocr()
        with self.paid():
            receipt = self.recover(fixture, expected=2, date="261005", kind="ocr-synthesis")
        self.assertEqual(receipt["report_count"], 2)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all("cl0ud,7x 99 ocr?" in prompt and "LAST_PAGE_FACT" in prompt for prompt in self.calls))
        self.assertTrue(all("逐页完整整理报告观点" not in prompt for prompt in self.calls))
        for row in receipt["reports"]:
            directory = self.root / "articles" / row["directory"]
            self.assertFalse((directory / "source_mineru.md").exists())
            self.assertTrue((directory / "source_ocr_pages.json").is_file())
            status = articles.read_json(directory / "status.json")
            self.assertEqual((status["source_method"], status["image_source_kind"]), ("ocr", "ocr_original_figures"))
            self.assertEqual(read_bound_article(directory).binding["source_kind"], "ocr-synthesis")
        self.assertEqual(articles.validate_articles(self.root / "articles", 2, "261005"), receipt)

    def test_ocr_partial_and_rehashed_wrong_page_identity_reject_before_generation(self):
        fixture = self.ocr(partial=True)
        with self.paid(), self.assertRaisesRegex(articles.ArticleRecoveryError, "ocr_article_sources_incomplete"):
            self.recover(fixture, expected=2, date="261005", kind="ocr-synthesis")
        self.assertEqual(self.calls, [])
        full = self.ocr()
        root = full.root / "summaries" / "261005"
        path = root / "ocr_sources/R001/pages.json"
        pages = articles.read_json(path)
        pages[0]["page"] = 2
        articles.write_json(path, pages)
        source = articles.read_json(root / "ocr_synthesis_receipt.json")
        for item in source["files"]:
            if item["path"] == "ocr_sources/R001/pages.json":
                item.update(bytes=path.stat().st_size, sha256=articles.digest(path.read_bytes()))
        articles.write_json(root / "ocr_synthesis_receipt.json", source)
        with self.paid(), self.assertRaisesRegex(ValueError, "OCR page order|ocr_page_evidence"):
            self.recover(full, expected=2, date="261005", kind="ocr-synthesis")
        self.assertEqual(self.calls, [])

    def test_real_cli_uses_all_four_producer_identity_arguments(self):
        fixture = self.mineru()
        command = ["recover", "--source-dir", str(fixture.output), "--source-kind", "mineru-recovery",
            "--output-dir", str(self.root / "cli"), "--expected-reports", "7", "--date-folder", "261003",
            "--source-run-id", "123", "--source-execution-sha", "a" * 40,
            "--source-handoff-run-id", "456", "--source-handoff-execution-sha", "b" * 40]
        with patch("sys.argv", command), self.paid():
            self.assertEqual(articles.main(), 0)
        articles.validate_articles(self.root / "cli", 7, "261003")
        with patch("sys.argv", command), self.paid(), patch.object(articles, "load_sources", side_effect=ValueError("PRIVATE")), \
                patch("sys.stderr", new_callable=io.StringIO) as errors:
            self.assertEqual(articles.main(), 2)
        self.assertNotIn("PRIVATE", errors.getvalue())

    def test_empty_model_body_never_becomes_a_complete_article_receipt(self):
        fixture = self.mineru()
        with self.paid(), patch.object(producer, "safe_generate_text", return_value=""), \
                self.assertRaisesRegex(articles.ArticleRecoveryError, "generated_article_unbound"):
            self.recover(fixture)
        self.assertFalse((self.root / "articles" / articles.RECEIPT).exists())

    def test_cli_generation_exception_details_require_private_diagnostics_opt_in(self):
        fixture = self.mineru()
        for private in (False, True):
            with self.subTest(private=private):
                self.calls.clear()
                output = self.root / ("private-cli" if private else "public-cli")
                command = ["recover", "--source-dir", str(fixture.output), "--source-kind", "mineru-recovery",
                    "--output-dir", str(output), "--expected-reports", "7", "--date-folder", "261003"]
                if private:
                    command.append("--private-diagnostics")
                with patch("sys.argv", command), self.paid(fail_at=1), \
                        patch("sys.stderr", new_callable=io.StringIO) as errors, \
                        patch("sys.stdout", new_callable=io.StringIO) as output_log:
                    self.assertEqual(articles.main(), 2)
                diagnostic = errors.getvalue()
                self.assertIn("article_generation_failed source_ordinal=1", diagnostic)
                self.assertNotIn("PRIVATE model response", output_log.getvalue())
                if private:
                    self.assertIn("RuntimeError: PRIVATE model response must stay out of CLI", diagnostic)
                    self.assertIn("Traceback (most recent call last)", diagnostic)
                else:
                    self.assertNotIn("PRIVATE", diagnostic)
                    self.assertNotIn("Traceback", diagnostic)
                self.assertFalse((output / articles.RECEIPT).exists())

    def test_source_symlink_and_ocr_provenance_traversal_do_not_reach_generation(self):
        fixture = self.mineru()
        source = next(fixture.output.glob("report_*/source_mineru.md"))
        raw = source.read_bytes()
        saved = fixture.root / "external.md"
        saved.write_bytes(raw)
        source.unlink()
        source.symlink_to(saved)
        with self.paid(), self.assertRaisesRegex(articles.ArticleRecoveryError, "tree_symlink"):
            self.recover(fixture)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
