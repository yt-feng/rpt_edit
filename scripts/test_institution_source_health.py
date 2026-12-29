#!/usr/bin/env python3
"""Completed source failures must not starve independently accepted originals."""
from contextlib import redirect_stdout, redirect_stderr
import copy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from textwrap import dedent
import unittest
from unittest.mock import Mock, patch

import fetch_institution_latest_pdfs as fetcher
import institution_source_health as health


DATE = "261011"


def source_check(key="imf", status="error", new=0):
    return dict(institution=key, institution_en=fetcher.INSTITUTIONS[key]["name_en"],
                status=status, item_count=2, new_pdf_count=new, eligible_item_count=2,
                resolution_failure_count=2 if status == "error" else 1 if status == "degraded" else 0,
                deferred_retry_count=0, discovery_error=False,
                required_for_clean_zero=bool(fetcher.INSTITUTIONS[key].get("required_for_clean_zero")),
                error="private diagnostic material must not enter continuation outputs")


def manifest():
    return dict(date=DATE, generated_at="2026-10-11T02:00:00+00:00", since_days=7,
                institutions=["imf"], downloaded_count=0, dependency_held_count=0,
                skipped_count=0, source_checks=[source_check()], force_reprocess=False,
                downloaded=[], skipped=[])


def live_manifest():
    """Full synthetic browser receipt and the matching actual producer row."""
    title, guid = "Synthetic report: Analysis", "synthetic-imf-1"
    source = "https://www.imf.org/en/publications/selected-issues-papers/issues/2026/10/11/synthetic-report"
    landing = "https://www.elibrary.imf.org/view/journals/019/2026/082/019.2026.issue-082-en.xml"
    pdf_url = "https://www.elibrary.imf.org/downloadpdf/view/journals/019/2026/082/019.2026.issue-082-en.pdf"
    proof = dict(schema=1, source_guid=guid, source_url=source, landing_url=landing,
                 pdf_url=pdf_url, doi="10.5089/9780000000002.019", title="Synthetic report — Analysis",
                 identity_sha256="1" * 64, crossref_sha256="2" * 64, sha256="3" * 64,
                 bytes=365715, pages=14, landing_status=200, pdf_status=200,
                 source_identity_verified=True, transport="existing_subscription_vless_browser")
    data = manifest()
    data["source_checks"] = [source_check(status="ok", new=1)]
    data["downloaded"] = [dict(institution="imf", title=title, source_page_url=source,
                               pdf_url=pdf_url, sha256=proof["sha256"], bytes=proof["bytes"],
                               local_filename=f"IMF_{fetcher.slug(title)}_{fetcher.short_hash('imf:' + guid)}.pdf",
                               imf_live_download=proof)]
    data["downloaded_count"] = 1
    return data


class SourceHealthTests(unittest.TestCase):
    def classify(self, data=None, **kwargs):
        params = dict(producer_exit_code=2, log_exit_code=0, date_folder=DATE, institutions="imf")
        params.update(kwargs)
        return health.classify(data if data is not None else manifest(), **params)

    def test_exact_completed_source_failure_can_resume_but_stays_degraded(self):
        with patch.object(fetcher.requests, "Session", side_effect=AssertionError("no source HTTP")):
            result = self.classify()
        self.assertEqual(result, dict(source_health="degraded", source_health_required_failure_count="1",
                                     source_health_failed_institutions="imf", source_health_backlog_only="true"))
        self.assertNotIn("private", json.dumps(result))

    def test_healthy_zero_and_optional_source_failure_keep_producer_contract(self):
        data = manifest(); data["source_checks"] = [source_check(status="ok")]
        self.assertEqual(self.classify(data, producer_exit_code=0)["source_health"], "healthy")
        data["institutions"] = ["wto"]; data["source_checks"] = [source_check("wto")]
        self.assertEqual(self.classify(data, producer_exit_code=0, institutions="wto")["source_health"], "healthy")

    def test_required_empty_feed_can_resume_without_claiming_clean_zero(self):
        data = manifest(); check = data["source_checks"][0]
        check.update(status="empty", item_count=0, eligible_item_count=0, resolution_failure_count=0)
        self.assertEqual(self.classify(data)["source_health"], "degraded")

    def test_partial_downloads_keep_source_health_visible(self):
        data = manifest(); data["source_checks"] = [source_check(status="degraded", new=1)]
        data["downloaded"] = [dict(institution="imf")]; data["downloaded_count"] = 1
        result = self.classify(data, producer_exit_code=0)
        self.assertEqual((result["source_health"], result["source_health_backlog_only"]), ("degraded", "false"))

    def test_verified_live_download_is_healthy_without_cache_recovery_fields(self):
        for book in (False, True):
            with self.subTest(book=book):
                data = live_manifest(); row = data["downloaded"][0]; proof = row["imf_live_download"]
                if book:
                    proof["landing_url"] = "https://elibrary.imf.org/display/book/9780000000002/9780000000002.xml"
                    proof["pdf_url"] = row["pdf_url"] = "https://www.elibrary.imf.org/downloadpdf/display/book/9780000000002/9780000000002.pdf"
                with patch.object(fetcher.requests, "Session", side_effect=AssertionError("Health is read-only")):
                    result = self.classify(data, producer_exit_code=0)
                self.assertEqual(result, dict(source_health="healthy", source_health_required_failure_count="0",
                                             source_health_failed_institutions="", source_health_backlog_only="false"))
                self.assertNotIn("verified_original_recovery_count", data["source_checks"][0])

    def test_official_preview_provenance_is_distinct_and_strict(self):
        def preview_manifest():
            data = live_manifest()
            proof = data["downloaded"][0]["imf_live_download"]
            del proof["crossref_sha256"]
            proof.update(schema=2, metadata={"method": "official_source_preview", "preview_sha256": "c" * 64})
            return data
        self.assertEqual(self.classify(preview_manifest(), producer_exit_code=0)["source_health"], "healthy")
        changes = [
            lambda proof: proof.update(crossref_sha256="a" * 64),
            lambda proof: proof.update(schema=1),
            lambda proof: proof.update(metadata={}),
            lambda proof: proof["metadata"].update(method="unreviewed_link"),
            lambda proof: proof["metadata"].update(preview_sha256="invalid"),
            lambda proof: proof["metadata"].update(unexpected=True),
            lambda proof: proof.update(landing_url=proof["landing_url"].replace("-en.xml", "-es.xml"),
                                       pdf_url=proof["pdf_url"].replace("-en.pdf", "-es.pdf")),
        ]
        for index, change in enumerate(changes):
            data = preview_manifest(); row = data["downloaded"][0]; change(row["imf_live_download"])
            row["pdf_url"] = row["imf_live_download"]["pdf_url"]
            with self.subTest(case=index), self.assertRaises(health.InvalidSourceHealth):
                self.classify(data, producer_exit_code=0)

    def test_live_receipt_requires_every_field_and_rejects_unknown_or_mixed_proofs(self):
        for missing in live_manifest()["downloaded"][0]["imf_live_download"]:
            data = live_manifest(); del data["downloaded"][0]["imf_live_download"][missing]
            with self.subTest(missing=missing), self.assertRaises(health.InvalidSourceHealth):
                self.classify(data, producer_exit_code=0)
        changes = [
            lambda row: row.update(imf_live_download=None),
            lambda row: row.update(imf_live_download=[]),
            lambda row: row["imf_live_download"].update(unverified_extra=True),
            lambda row: row.update(imf_live_download_unknown=True),
            lambda row: row.update(acquisition_method="verified_original_cache"),
        ] + [lambda row, field=field: row.update({field: "unrecognized"})
             for field in health.RECOVERY_FIELDS]
        for index, change in enumerate(changes):
            data = live_manifest(); change(data["downloaded"][0])
            with self.subTest(case=index), self.assertRaises(health.InvalidSourceHealth):
                self.classify(data, producer_exit_code=0)

    def test_live_receipt_requires_strict_types_statuses_bounds_and_checksums(self):
        cases = [("schema", True), ("schema", 2), ("pages", True), ("pages", 0), ("pages", 5001),
                 ("bytes", True), ("bytes", 0), ("bytes", 128 * 1024 * 1024 + 1),
                 ("landing_status", 200.0), ("landing_status", 302), ("pdf_status", "200"), ("pdf_status", 403),
                 ("source_identity_verified", 1), ("source_identity_verified", False),
                 ("transport", "direct"), ("source_guid", ""), ("source_guid", "bad\nidentity"),
                 ("title", ""), ("title", []), ("identity_sha256", "A" * 64),
                 ("crossref_sha256", "broken"), ("sha256", True)]
        for field, value in cases:
            data = live_manifest(); data["downloaded"][0]["imf_live_download"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(health.InvalidSourceHealth):
                self.classify(data, producer_exit_code=0)

    def test_live_receipt_binds_source_guid_title_and_downloaded_bytes_to_record(self):
        changes = [lambda row: row.update(institution="wto"), lambda row: row.update(title="Other report"),
                   lambda row: row.update(bytes=True), lambda row: row.update(bytes=row["bytes"] + 1),
                   lambda row: row.update(sha256="4" * 64), lambda row: row.update(local_filename="other.pdf"),
                   lambda row: row.update(source_page_url=row["source_page_url"] + "-other"),
                   lambda row: row.update(pdf_url=row["pdf_url"].replace("082", "083")),
                   lambda row: row["imf_live_download"].update(source_guid="different-guid")]
        for index, change in enumerate(changes):
            data = live_manifest(); change(data["downloaded"][0])
            with self.subTest(case=index), self.assertRaises(health.InvalidSourceHealth):
                self.classify(data, producer_exit_code=0)

    def test_live_official_urls_require_same_issue_language_doi_and_safe_authority(self):
        changes = [lambda proof: proof.update(landing_url=proof["landing_url"].replace("082", "083")),
                   lambda proof: proof.update(landing_url=proof["landing_url"].replace("-en.xml", "-es.xml")),
                   lambda proof: proof.update(doi="10.5089/9780000000002.001"),
                   lambda proof: proof.update(doi="10.5089/9780000000003.019"),
                   lambda proof: proof.update(pdf_url=proof["pdf_url"].replace("https:", "http:")),
                   lambda proof: proof.update(pdf_url=proof["pdf_url"].replace("www.elibrary.imf.org", "elibrary.imf.org.invalid")),
                   lambda proof: proof.update(pdf_url=proof["pdf_url"].replace("https://", "https://@")),
                   lambda proof: proof.update(pdf_url=proof["pdf_url"] + "?download=true"),
                   lambda proof: proof.update(pdf_url=proof["pdf_url"].replace("/view/", "/%76iew/")),
                   lambda proof: proof.update(source_url="https://example.invalid/en/publications/synthetic")]
        for index, change in enumerate(changes):
            data = live_manifest(); row = data["downloaded"][0]; proof = row["imf_live_download"]
            change(proof); row["pdf_url"] = proof["pdf_url"]; row["source_page_url"] = proof["source_url"]
            with self.subTest(case=index), self.assertRaises(health.InvalidSourceHealth):
                self.classify(data, producer_exit_code=0)

    def test_live_proof_cannot_hide_source_failures_or_invent_cache_counts(self):
        data = live_manifest(); data["source_checks"] = [source_check(status="degraded", new=1)]
        self.assertEqual(self.classify(data, producer_exit_code=0)["source_health"], "degraded")
        data = live_manifest(); data["source_checks"][0].update(discovery_error=True, status="degraded")
        self.assertEqual(self.classify(data, producer_exit_code=0)["source_health"], "degraded")
        for change in (lambda check: check.update(discovery_error=True),
                       lambda check: check.update(verified_original_recovery_count=1, verified_original_manifest_sha256="a" * 64),
                       lambda check: check.update(imf_live_download_count=1)):
            data = live_manifest(); change(data["source_checks"][0])
            with self.assertRaises(health.InvalidSourceHealth): self.classify(data, producer_exit_code=0)

    def test_max_total_can_limit_successful_coverage_but_never_zero_coverage(self):
        data = manifest(); data["institutions"] = ["imf", "bis"]
        with self.assertRaises(health.InvalidSourceHealth):
            self.classify(data, institutions="imf,bis")
        data["source_checks"] = [source_check(status="ok", new=1)]
        data["downloaded"] = [dict(institution="imf")]; data["downloaded_count"] = 1
        self.assertEqual(self.classify(data, producer_exit_code=0, institutions="imf,bis")["source_health"], "healthy")

    def test_unknown_exit_or_failed_log_stops_even_with_known_manifest(self):
        for code in (1, 3, 75, 124, 130, 137, -1):
            with self.subTest(code=code), self.assertRaises(health.InvalidSourceHealth):
                self.classify(producer_exit_code=code)
        with self.assertRaises(health.InvalidSourceHealth):
            self.classify(log_exit_code=1)

    def test_exit_two_cannot_hide_success_or_wrong_failure_class(self):
        for status in ("ok", "empty"):
            data = manifest(); data["source_checks"] = [source_check("wto", status)]
            data["institutions"] = ["wto"]
            if status == "empty":
                data["source_checks"][0].update(item_count=0, eligible_item_count=0, resolution_failure_count=0)
            with self.subTest(status=status), self.assertRaises(health.InvalidSourceHealth):
                self.classify(data, institutions="wto")
        with self.assertRaises(health.InvalidSourceHealth):
            self.classify(producer_exit_code=0)

    def test_incomplete_inconsistent_or_modified_contract_stops(self):
        changes = (
            lambda x: x.pop("generated_at"),
            lambda x: x.update(date="261010"),
            lambda x: x.update(downloaded_count=1),
            lambda x: x.update(skipped_count=1),
            lambda x: x.update(dependency_held_count=1),
            lambda x: x.update(source_checks=[]),
            lambda x: x["source_checks"].append(copy.deepcopy(x["source_checks"][0])),
            lambda x: x["source_checks"][0].update(required_for_clean_zero=False),
            lambda x: x["source_checks"][0].update(required_for_clean_zero=1),
            lambda x: x["source_checks"][0].update(status="unknown"),
            lambda x: x["source_checks"][0].update(resolution_failure_count=3),
            lambda x: x["source_checks"][0].update(new_pdf_count=1),
            lambda x: x.update(generated_at="2026-10-11T02:00:00"),
            lambda x: x.update(institutions=["bis"]),
        )
        for i, change in enumerate(changes):
            data = manifest(); change(data)
            with self.subTest(case=i), self.assertRaises(health.InvalidSourceHealth):
                self.classify(data)

    def test_real_fetcher_released_pdf_403_manifest_has_known_health_exit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = ["fetch", "--output-dir", str(root / "pdfs"), "--date", DATE,
                    "--institutions", "imf", "--seen-state-path", str(root / "seen.json"),
                    "--archive-path", str(root / "archive.jsonl")]
            item = dict(title="Released report", guid="released", source_url="https://example.org/released",
                        date=datetime.now(timezone.utc).isoformat(), pdf_candidates=["https://example.org/released.pdf"])
            with (patch.object(sys, "argv", args), patch.dict("os.environ", {"PROXY_SUBSCRIPTION_URL": "", "GITHUB_OUTPUT": "", "GITHUB_STEP_SUMMARY": ""}),
                  patch.object(fetcher, "collect_coveo_items", return_value=[item]),
                  patch.object(fetcher, "download_pdf", return_value=(None, "http_403")) as download,
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                code = fetcher.main()
            self.assertEqual((code, download.call_count), (2, 1))
            data = json.loads((root / "pdfs/institution_run_manifest.json").read_text())
            with patch.object(fetcher, "download_pdf", side_effect=AssertionError("must not retry source")):
                self.assertEqual(self.classify(data, producer_exit_code=code)["source_health_backlog_only"], "true")
            self.assertNotIn("imf:released", json.loads((root / "seen.json").read_text())["items"])

    def test_expired_subscription_keeps_direct_fetch_and_imf_health_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = ["fetch", "--output-dir", str(root / "pdfs"), "--date", DATE,
                    "--institutions", "imf", "--seen-state-path", str(root / "seen.json"),
                    "--archive-path", str(root / "archive.jsonl")]
            item = dict(title="Released report", guid="released", source_url="https://example.org/released",
                        date=datetime.now(timezone.utc).isoformat(), pdf_candidates=["https://example.org/released.pdf"])
            subscription = Mock(text="socks5://private:secret@private.example:1080", status_code=200,
                                headers={"Subscription-Userinfo": "expire=1"})
            with (patch.object(sys, "argv", args),
                  patch.dict("os.environ", {"PROXY_SUBSCRIPTION_URL": "https://private.example/secret", "GITHUB_OUTPUT": "",
                                            "GITHUB_STEP_SUMMARY": str(root / "summary.md")}),
                  patch.object(fetcher.requests, "get", return_value=subscription),
                  patch.object(fetcher, "cffi_requests") as client,
                  patch.object(fetcher, "collect_coveo_items", return_value=[item]),
                  patch.object(fetcher, "download_pdf", return_value=(None, "http_403")) as download,
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                code = fetcher.main()
            client.get.assert_not_called()
            self.assertEqual((code, download.call_count), (2, 1))
            self.assertIsNone(download.call_args.kwargs["proxy"])
            data = json.loads((root / "pdfs/institution_run_manifest.json").read_text())
            self.assertEqual(self.classify(data, producer_exit_code=code)["source_health"], "degraded")
            self.assertNotIn("imf:released", json.loads((root / "seen.json").read_text())["items"])
            self.assertIn("Proxy subscription expired", (root / "summary.md").read_text())
            self.assertNotIn("private.example", (root / "summary.md").read_text())

    def test_pipeline_preserves_both_exit_codes_and_only_known_failure_continues(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); source = root / "manifest.json"; source.write_text(json.dumps(manifest()))
            output = root / "output.txt"
            args = [sys.executable, str(Path(health.__file__).resolve()), "--manifest", str(source),
                    "--date-folder", DATE, "--institutions", "imf", "--github-output", str(output)]
            for producer_code, tee_code, expected in ((2, 0, 0), (1, 0, 1), (2, 7, 1)):
                output.unlink(missing_ok=True)
                script = f'''set -e -o pipefail
set +e
(exit {producer_code}) | (cat >/dev/null; exit {tee_code})
institution_fetch_status=("${{PIPESTATUS[@]}}")
set -e
{shlex.join(args)} --producer-exit-code "${{institution_fetch_status[0]}}" --log-exit-code "${{institution_fetch_status[1]}}"
'''
                result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
                with self.subTest(producer=producer_code, log=tee_code):
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertEqual(output.exists(), expected == 0)
                    self.assertNotIn("private diagnostic", result.stdout + result.stderr)

    def test_missing_corrupt_or_symlinked_manifest_stops_without_outputs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); source = root / "manifest.json"; output = root / "output"
            args = ["--manifest", str(source), "--producer-exit-code", "2", "--log-exit-code", "0",
                    "--date-folder", DATE, "--institutions", "imf", "--github-output", str(output)]
            for kind in ("missing", "corrupt", "symlink"):
                if kind == "corrupt": source.write_text("private truncated manifest {")
                if kind == "symlink":
                    source.unlink(); target = root / "target.json"; target.write_text(json.dumps(manifest())); source.symlink_to(target)
                with self.subTest(kind=kind), redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(health.main(args), 1)
                self.assertFalse(output.exists()); self.assertNotIn("private", stderr.getvalue())

    def test_alerts_only_after_a_later_failed_day_for_the_same_source(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "state.json"
            state.write_text("{}")

            def observe(day, checks):
                report = {"date": day, "source_checks": [{"institution": key} for key in checks]}
                return health.update_retry_state(state, report, [key for key in checks if checks[key]])

            self.assertEqual(observe("261119", {"worldbank": True, "imf": True}), [])
            self.assertEqual(observe("261119", {"worldbank": True}), [])
            self.assertEqual(observe("261120", {"bis": True, "imf": False}), [])
            self.assertEqual(observe("261120", {"worldbank": True}), ["worldbank"])
            self.assertEqual(observe("261120", {"worldbank": False, "imf": True}), [])
            self.assertEqual(json.loads(state.read_text()), {"bis": "2026-11-20", "imf": "2026-11-20"})

    def test_invalid_fetch_and_damaged_retry_state_cannot_silence_an_alert(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, state, output = root / "manifest", root / "state", root / "output"
            source.write_text(json.dumps(manifest()))
            args = ["--manifest", str(source), "--date-folder", DATE, "--institutions", "imf",
                    "--github-output", str(output), "--retry-state", str(state), "--log-exit-code", "0"]
            for previous, code in (("{}", "1"), ('{"bad-source": "2026-10-11"}', "2")):
                state.write_text(previous)
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(health.main(args + ["--producer-exit-code", code]), 1)
                self.assertFalse(output.exists())
                self.assertEqual(state.read_text(), previous)

    def test_source_health_job_is_visible_but_not_an_upload_dependency(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/institution-latest-pdf-to-wechat.yml").read_text()
        source_job = workflow.split("\n  source-health:\n", 1)[1].split("\n  upload-wechat-drafts:\n", 1)[0]
        upload_job = workflow.split("\n  upload-wechat-drafts:\n", 1)[1].split("\n  cleanup-private-handoff:\n", 1)[0]
        self.assertNotIn("\n  notify-failure:\n", workflow)
        self.assertIn("needs: [prepare-institution, upload-wechat-drafts]", source_job)
        self.assertIn("always() && !cancelled()", source_job)
        self.assertIn("needs.upload-wechat-drafts.result == 'success' && needs.upload-wechat-drafts.outputs.account_draft_target_met == 'true'", source_job)
        self.assertIn("account_draft_target_met: ${{ steps.delivery.outputs.account_draft_target_met }}", upload_job)
        script = dedent(source_job.split("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary"
            for event, alerts, verified, expected, annotation in (
                    ("schedule", "oecd", "false", 0, ""), ("schedule", "oecd", "true", 0, ""),
                    ("workflow_dispatch", "", "false", 0, ""), ("workflow_dispatch", "oecd", "true", 0, "::warning::"),
                    ("workflow_dispatch", "oecd", "false", 1, "::error::"), ("workflow_dispatch", "oecd", "", 1, "::error::")):
                with self.subTest(event=event, alerts=alerts, verified=verified):
                    summary.write_text("")
                    result = subprocess.run(["bash", "-euc", script], capture_output=True, text=True,
                        env={**os.environ, "GITHUB_EVENT_NAME": event, "FAILED_SOURCES": "oecd,adb", "ALERT_SOURCES": alerts,
                             "DELIVERY_VERIFIED": verified, "GITHUB_STEP_SUMMARY": str(summary)})
                    self.assertEqual(result.returncode, expected, result.stderr)
                    if annotation:
                        self.assertTrue(result.stdout.startswith(annotation), result.stdout)
                    else:
                        self.assertEqual(result.stdout, "")
                    self.assertIn("Incomplete required sources: 2", summary.read_text())
                    self.assertNotIn("oecd", summary.read_text() + result.stdout)
                    self.assertNotIn("adb", summary.read_text() + result.stdout)
                    self.assertIn("retry", summary.read_text())
        self.assertIn("source_health == 'degraded'", source_job)
        self.assertIn('if [ -n "$ALERT_SOURCES" ]; then', source_job)
        self.assertIn("needs.prepare-institution.outputs.source_health_alert_institutions", source_job)
        self.assertIn('retry_args+=(--retry-state institution_feeds/source_retry_state.json)', workflow)
        self.assertIn("needs: fetch-and-build\n", upload_job)
        self.assertNotIn("source-health", upload_job)
        self.assertIn('institution_fetch_status=("${PIPESTATUS[@]}")\n          set -e', workflow)
        self.assertNotIn("continue-on-error", workflow.split("      - name: Fetch the latest documents\n", 1)[1].split("      - name: Extract source data", 1)[0])

    def test_workflow_requires_an_explicit_imf_source_selection(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/institution-latest-pdf-to-wechat.yml").read_text()
        selection, imf_setup = workflow.split("      - name: Select collection sources\n", 1)[1].split(
            "      - name: Prepare the official download route\n", 1)
        script = dedent(selection.split("        run: |\n", 1)[1])
        scheduled = ",".join(source for source in health.enabled_sources("all") if source != "imf")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            for requested, expected, includes_imf in (("", scheduled, "false"), (" ", scheduled, "false"),
                                                       ("imf", "imf", "true"), ("all", "imf," + scheduled, "true"),
                                                       ("BIS, IMF", "bis,imf", "true")):
                with self.subTest(requested=requested):
                    output.write_text("")
                    subprocess.run(["bash", "-ec", script], cwd=root, check=True, capture_output=True,
                                   env={**os.environ, "REQUESTED_INSTITUTIONS": requested, "GITHUB_OUTPUT": str(output)})
                    includes_adb = str("adb" in expected.split(",")).lower()
                    self.assertEqual(output.read_text().splitlines(), [f"institutions={expected}",
                                     f"includes_adb={includes_adb}", f"includes_imf={includes_imf}"])
        self.assertIn("steps.source_selection.outputs.includes_adb == 'true' && steps.fetch.outcome", workflow)
        self.assertIn("&& steps.source_selection.outputs.includes_imf == 'true'", imf_setup)
        self.assertIn("steps.source_selection.outputs.includes_imf == 'true' && steps.fetch.outcome", workflow)
        self.assertIn("INSTITUTION_SOURCES: ${{ steps.source_selection.outputs.institutions }}", workflow)
        self.assertEqual(workflow.count('--institutions "$INSTITUTION_SOURCES"'), 2)


if __name__ == "__main__":
    unittest.main()
