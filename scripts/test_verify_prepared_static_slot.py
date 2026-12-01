#!/usr/bin/env python3
"""Offline checks for the read-only final candidate identity guard."""

from __future__ import annotations

import copy
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import publish_static_slot as publisher
import verify_prepared_static_slot as guard
from test_publish_static_slot import FakeR2, release, write
from test_verify_portal_locale_routes import ORIGIN, describe, fixture as locale_fixture
from portal_extended_locales import direction, select_locales


class PreparedStaticSlotTests(unittest.TestCase):
    def test_final_static_and_runtime_hash_streams_recover_without_partial_digest_reuse(self):
        self.prepare()
        for runtime in (False, True):
            relative = "data/catalog.json" if runtime else "index.html"
            key = (publisher.runtime_release_prefix(self.release) + "catalog.json" if runtime else
                   publisher.slot_prefix(self.slot) + relative)
            descriptor = (publisher.runtime_inventory(self.root)[1]["catalog.json"] if runtime else
                          self.manifest["files"][relative])
            raw = self.client.objects[key]["body"]
            for valid in (True, False):
                with self.subTest(runtime=runtime, valid=valid):
                    broken = Mock()
                    broken.read.side_effect = [raw[:1], TimeoutError("interrupted")]
                    complete = io.BytesIO(raw if valid else b"x" * len(raw))
                    with patch.object(self.client, "get_object", side_effect=[
                        {"Body": broken}, {"Body": complete},
                    ]) as get, patch("r2_transport.time.sleep") as sleep:
                        if valid:
                            guard.verify_object_body(self.client, "bucket", key, descriptor,
                                                     runtime_release=self.release if runtime else None)
                        else:
                            with self.assertRaisesRegex(RuntimeError, "content differs"):
                                guard.verify_object_body(self.client, "bucket", key, descriptor,
                                                         runtime_release=self.release if runtime else None)
                    self.assertEqual(get.call_count, 2); sleep.assert_called_once()
                    broken.close.assert_called_once_with(); self.assertTrue(complete.closed)

    def test_final_hash_stream_does_not_restart_an_sdk_retried_get(self):
        self.prepare()
        key = publisher.slot_prefix(self.slot) + "index.html"
        stream = Mock(); stream.read.side_effect = TimeoutError("SDK already retried")
        with patch.object(self.client, "get_object", return_value={
            "Body": stream, "ResponseMetadata": {"RetryAttempts": 1},
        }) as get, patch("r2_transport.time.sleep") as sleep:
            with self.assertRaisesRegex(TimeoutError, "SDK already retried"):
                guard.verify_object_body(self.client, "bucket", key, self.manifest["files"]["index.html"])
        get.assert_called_once(); sleep.assert_not_called(); stream.close.assert_called_once_with()

    def test_prepared_body_stream_recovers_then_still_checks_committed_checksum(self):
        self.prepare()
        relative = "index.html"
        key = publisher.slot_prefix(self.slot) + relative
        descriptor = self.manifest["files"][relative]
        raw = self.client.objects[key]["body"]
        metadata = self.client.object_metadata(self.client.objects[key])
        for restored, headers, error in (
            (raw, metadata, None),
            (b"x" * len(raw), metadata, "content differs"),
            (raw, {**metadata, "Metadata": {"sha256": "0" * 64}}, "metadata differs"),
        ):
            with self.subTest(error=error):
                broken, complete = io.BytesIO(b"partial"), io.BytesIO(restored)
                broken.read = Mock(side_effect=TimeoutError("interrupted"))
                with patch.object(self.client, "get_object", side_effect=[
                    {"Body": broken, **metadata}, {"Body": complete, **headers},
                ]) as get, patch("r2_transport.time.sleep"):
                    if error is None:
                        self.assertEqual(guard.read_verified_candidate_body(
                            self.client, "bucket", key, descriptor, maximum=1024), raw)
                    else:
                        with self.assertRaisesRegex(RuntimeError, error):
                            guard.read_verified_candidate_body(self.client, "bucket", key, descriptor, maximum=1024)
                self.assertEqual(get.call_count, 2)
                self.assertTrue(broken.closed and complete.closed)

    def test_metadata_and_candidate_guard_import_without_optional_http_packages(self):
        for script in ('verify_prepared_static_slot.py', 'audit_portal_extended_live.py'):
            result = subprocess.run([sys.executable, '-S', '-B', str(Path(__file__).with_name(script)), '--help'],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.client = FakeR2()
        self.slot = "b"
        self.release = release(17)

    def prepare(self, *, multilingual: bool = True, omit: str = "", extra_files: dict | None = None) -> dict:
        paths = set(guard.REQUIRED_STATIC_PATHS) | set(publisher.DEFAULT_RUNTIME_PATHS)
        if multilingual:
            paths.update(guard.REQUIRED_LOCALE_PATHS)
        # Path sorting differs from string sorting for these two siblings.
        paths.update(("alpha.txt", "alpha/z.txt"))
        for relative in sorted(paths - {omit}):
            write(self.root / relative, "fixture: " + relative)
        for relative, body in (extra_files or {}).items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        paths_by_relative, files, tree, total = publisher.build_inventory(self.root)
        for relative, path in paths_by_relative.items():
            self.client.upload_file(
                str(path), "bucket", publisher.slot_prefix(self.slot) + relative,
                ExtraArgs=publisher.upload_extra_args(files[relative]),
            )
        _runtime_paths, runtime_files, runtime_tree = publisher.runtime_inventory(self.root)
        runtime = {
            "schema_version": publisher.RUNTIME_SCHEMA_VERSION,
            "release_id": self.release,
            "prefix": publisher.runtime_release_prefix(self.release),
            "tree_sha256": runtime_tree,
            "file_count": len(runtime_files),
            "files": runtime_files,
        }
        for filename, descriptor in runtime_files.items():
            self.client.put_object(
                Bucket="bucket", Key=runtime["prefix"] + filename,
                Body=(self.root / "data" / filename).read_bytes(),
                Metadata={"sha256": descriptor["sha256"], "release-id": self.release},
                ContentType=descriptor["content_type"], CacheControl=descriptor["cache_control"],
            )
        publisher.put_json(self.client, "bucket", publisher.runtime_manifest_key(self.release), runtime)
        self.manifest = {
            "schema_version": publisher.SCHEMA_VERSION,
            "slot": self.slot,
            "release_id": self.release,
            "tree_sha256": tree,
            "file_count": len(files),
            "total_bytes": total,
            "files": files,
            "runtime_data": {key: runtime[key] for key in ("schema_version", "release_id", "prefix", "tree_sha256")},
        }
        publisher.put_json(self.client, "bucket", publisher.manifest_key(self.slot), self.manifest)
        self.client.operations.clear()
        return self.manifest

    def verify(self, **overrides):
        return guard.verify_prepared_static_slot(
            self.client, "bucket", **{
                "slot": self.slot, "release": self.release, "tree": self.manifest["tree_sha256"],
                **overrides,
            },
        )

    def replace_manifest(self, changes: dict) -> None:
        payload = {**self.manifest, **changes}
        publisher.put_json(self.client, "bucket", publisher.manifest_key(self.slot), payload)

    def locale_files(self) -> tuple[dict, dict]:
        manifest, responses = locale_fixture()
        manifest["coverage"] = dict.fromkeys(guard.locale_routes.LOCALES, 1.0)
        manifest["lazy_javascript_assets"] = {}
        for locale, prefix in [("zh-Hans", ""), *((locale, f"{locale}/") for locale in guard.locale_routes.LOCALES)]:
            path = prefix + "assets/newsfeed-app.js"
            body = f"export function initNewsfeedApp() {{ /* {locale} */ }}".encode()
            manifest["lazy_javascript_assets"][locale] = describe(path, body)
            responses[ORIGIN + "/" + path] = (200, {}, body)
        path = guard.locale_routes.DETAIL_PATH
        body = b"/* detail recovery module */"
        manifest["detail_asset"] = describe(path, body)
        responses[ORIGIN + "/" + path] = (200, {}, body)
        files = {url.removeprefix(ORIGIN + "/"): response[2] for url, response in responses.items()}
        return manifest, files

    def prepare_locales(self, manifest: dict, files: dict) -> None:
        self.prepare(extra_files={**files, "data/i18n/manifest.json": json.dumps(manifest, ensure_ascii=False).encode()})

    def test_declared_locale_shells_and_assets_use_only_committed_r2_objects(self) -> None:
        manifest, files = self.locale_files()
        self.prepare_locales(manifest, files)
        with patch("verify_portal_locale_routes.release_fetch.subprocess.run", side_effect=AssertionError("No live HTTP allowed")):
            result = self.verify(locale_origin=ORIGIN)
        self.assertEqual(result["locale_routes_status"], "passed")
        self.assertEqual(result["locale_objects_verified"], 24)
        self.assertTrue(all(operation in {"head", "get"} for operation, _key in self.client.operations))
        for path in files:
            self.assertIn(("get", publisher.slot_prefix(self.slot) + path), self.client.operations)
        self.assertNotIn(("head", publisher.slot_prefix(self.slot) + "ja/report.html"), self.client.operations)

    def extended_files(self, *, locales=None, pages_per_locale=33, page_counts=None) -> dict[str, bytes]:
        locales = locales or select_locales("all-supported")
        page_counts = page_counts or dict.fromkeys(locales, pages_per_locale)
        files = {}

        def page(locale, url):
            return (f'<html lang="{locale}" dir="{direction(locale)}"><head>'
                    f'<link rel="canonical" href="{url}"><meta name="robots" content="index,follow">'
                    '</head><body><main>Published research</main></body></html>').encode()

        for locale in locales:
            files[f"{locale}/index.html"] = page(locale, f"{ORIGIN}/{locale}/")
            files[f"{locale}/llms.txt"] = b"Published research collection"
            urls = [f"{ORIGIN}/{locale}/blog/20261116-report-{number}.html" for number in range(page_counts[locale])]
            for url in urls:
                files[url.removeprefix(ORIGIN + "/")] = page(locale, url)
            files[f"sitemap-extended-{locale}.xml"] = (
                "<urlset>" + "".join(f"<url><loc>{url}</loc></url>" for url in urls) + "</urlset>"
            ).encode()
        files["sitemap-extended.xml"] = (
            "<sitemapindex>" + "".join(f"<sitemap><loc>{ORIGIN}/sitemap-extended-{locale}.xml</loc></sitemap>"
                                     for locale in locales) + "</sitemapindex>"
        ).encode()
        files["data/extended-locales/assembly.json"] = json.dumps({
            "status": "assembled", "locales": list(locales), "paid_provider_requests": 0,
            "deployment_performed": False, "locale_homepages": True,
            "pages_per_locale": min(page_counts.values()), "page_counts": page_counts,
        }).encode()
        return files

    def test_all_33_locale_pages_are_verified_with_bounded_parallelism_and_no_duplicate_sitemaps(self):
        manifest, files = self.locale_files()
        # Match the heterogeneous 8,065-page candidate in run 43807184739.
        # pages_per_locale is only the minimum, not the total-work estimate.
        page_counts = {
            "bn": 342, "bo": 33, "cs": 342, "de": 278, "es": 278, "fa": 342,
            "fr": 278, "gu": 342, "he": 294, "hi": 342, "id": 278, "it": 278,
            "kk": 33, "km": 228, "mn": 33, "mr": 342, "ms": 278, "my": 158,
            "nl": 342, "pl": 318, "pt": 278, "ru": 278, "ta": 342, "te": 318,
            "th": 33, "tl": 318, "tr": 278, "ug": 33, "uk": 342, "ur": 342,
            "vi": 278, "yue": 33, "zh-Hant": 33,
        }
        self.assertEqual(sum(page_counts.values()), 8065)
        extended = self.extended_files(page_counts=page_counts)
        self.prepare_locales(manifest, {**files, **extended})
        counts_lock = threading.Lock()
        active = peak = 0

        def tracked(function):
            def call(**kwargs):
                nonlocal active, peak
                with counts_lock:
                    active += 1
                    peak = max(peak, active)
                try:
                    time.sleep(0.0005)
                    return function(**kwargs)
                finally:
                    with counts_lock:
                        active -= 1
            return call

        self.client.head_object = tracked(self.client.head_object)
        self.client.get_object = tracked(self.client.get_object)
        diagnostics = io.StringIO()
        with patch("sys.stderr", diagnostics):
            result = self.verify(locale_origin=ORIGIN)
        self.assertEqual(len(result["extended_locales"]), 33)
        self.assertGreater(peak, 1)
        self.assertLessEqual(peak, guard.VERIFY_WORKERS)
        operations = Counter(self.client.operations)
        for relative in extended:
            self.assertEqual(operations["get", publisher.slot_prefix(self.slot) + relative], 1, relative)
            if relative not in guard.REQUIRED_STATIC_PATHS:
                self.assertEqual(operations["head", publisher.slot_prefix(self.slot) + relative], 0, relative)
        for relative in publisher.DEFAULT_RUNTIME_PATHS:
            self.assertEqual(operations["head", publisher.runtime_release_prefix(self.release) + Path(relative).name], 1)
        # The final identity reads are deliberately not deduplicated.
        self.assertEqual(operations["get", publisher.manifest_key(self.slot)], 2)
        self.assertEqual(operations["get", publisher.runtime_manifest_key(self.release)], 2)
        self.assertEqual(operations["head", publisher.incomplete_key(self.slot)], 3)
        output = diagnostics.getvalue()
        self.assertIn("phase=extended-pages completed=8065/8065", output)
        self.assertIn("phase=final-identity", output)
        self.assertIn("elapsed_seconds=", output)
        for sensitive in (ORIGIN, self.release, self.manifest["tree_sha256"], "bucket"):
            self.assertNotIn(sensitive, output)

    def test_extended_middle_page_corruption_and_wrong_semantics_still_fail(self):
        manifest, files = self.locale_files()
        extended = self.extended_files(locales=("fr",), pages_per_locale=3)
        self.prepare_locales(manifest, {**files, **extended})
        relative = "fr/blog/20261116-report-1.html"
        key = publisher.slot_prefix(self.slot) + relative
        self.client.objects[key]["body"] = b"x" * len(extended[relative])
        with self.assertRaisesRegex(RuntimeError, "content differs"):
            self.verify(locale_origin=ORIGIN)
        extended[relative] = extended[relative].replace(b'lang="fr"', b'lang="de"')
        self.prepare_locales(manifest, {**files, **extended})
        with self.assertRaisesRegex(ValueError, "language/direction"):
            self.verify(locale_origin=ORIGIN)

    def test_parallel_progress_flushes_heartbeat_while_work_is_waiting(self):
        started = threading.Event()
        unblock = threading.Event()

        def work(_item):
            started.set()
            unblock.wait(timeout=1)

        real_wait = guard.wait
        waited = False

        def heartbeat(pending, **kwargs):
            nonlocal waited
            if not waited:
                self.assertTrue(started.wait(timeout=1))
                waited = True
                return set(), pending
            unblock.set()
            return real_wait(pending, **kwargs)

        output = Mock()
        with patch("sys.stderr", output), patch.object(guard, "wait", side_effect=heartbeat):
            guard.verify_in_parallel("extended-pages", [1], work, guard.VerificationProgress())
        self.assertGreaterEqual(output.flush.call_count, 3)
        self.assertTrue(waited)

    def test_compressed_source_manifest_passes_the_committed_route_contract(self) -> None:
        from test_portal_locale_manifest import with_source_fallback, compress_source_fallback

        manifest, files = self.locale_files()
        manifest = compress_source_fallback(with_source_fallback(manifest))
        self.prepare_locales(manifest, files)
        self.assertEqual(self.verify(locale_origin=ORIGIN)["locale_objects_verified"], 24)
        manifest['coverage']['ko'] = 1.0
        self.prepare_locales(manifest, files)
        with self.assertRaisesRegex(ValueError, 'coverage.ko'):
            self.verify(locale_origin=ORIGIN)

    def test_source_shards_bind_committed_files_and_reject_missing_or_corrupt_bytes(self) -> None:
        from test_verify_portal_locale_manifest_bundle import sharded_fixture
        manifest, files = self.locale_files()
        manifest, shards = sharded_fixture(manifest)
        files.update(shards)
        self.prepare_locales(manifest, files)
        self.assertEqual(self.verify(locale_origin=ORIGIN)['locale_source_shards_verified'], 1)
        relative = next(iter(shards))
        key = publisher.slot_prefix(self.slot) + relative
        original = self.client.objects[key]['body']
        self.client.objects[key]['body'] = b'x' * len(original)
        with self.assertRaisesRegex(RuntimeError, 'content differs'):
            self.verify(locale_origin=ORIGIN)
        self.client.objects[key]['body'] = original
        # A root descriptor must agree with the committed inventory before GET.
        manifest['source_fallbacks']['shards'][0]['byte_size'] += 1
        self.prepare_locales(manifest, files)
        self.client.operations.clear()
        with self.assertRaisesRegex(RuntimeError, 'committed static manifest'):
            self.verify(locale_origin=ORIGIN)
        self.assertNotIn(('get', key), self.client.operations)


    def test_three_megabyte_source_fallback_manifest_passes_the_same_route_contract(self) -> None:
        manifest, files = self.locale_files()
        rows = {}
        for index in range(2000):
            source = f"Report {index}: " + "original source text " * 18
            key = hashlib.sha256(f"portal-public-locales-v4\0copy\0{source}".encode()).hexdigest()
            rows[key] = {"source": source, "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                         "context": "html:text:p", "translation_class": "copy", "reason": "translation_time_budget"}
        locales = guard.locale_routes.LOCALES
        manifest.update(prompt_version="portal-public-locales-v4", source_unit_count=len(rows),
                        coverage=dict.fromkeys(locales, 0), translation_entry_count=dict.fromkeys(locales, 0),
                        resolved_entry_count=dict.fromkeys(locales, len(rows)), resolved_coverage=dict.fromkeys(locales, 1.0),
                        source_fallbacks={"schema_version": 1, "counts": dict.fromkeys(locales, len(rows)),
                                          "units": {locale: rows for locale in locales}})
        self.assertGreater(len(json.dumps(manifest).encode()), 3 * 1024 * 1024)
        self.prepare_locales(manifest, files)
        self.assertEqual(self.verify(locale_origin=ORIGIN)["locale_objects_verified"], 24)

    def test_oversized_locale_manifest_is_rejected_before_its_r2_body_is_read(self) -> None:
        manifest, files = self.locale_files()
        self.prepare_locales(manifest, files)
        descriptor = self.manifest["files"]["data/i18n/manifest.json"]
        descriptor["size"] = guard.MAX_LOCALE_MANIFEST_BYTES + 1
        self.manifest["tree_sha256"] = guard.static_tree_sha256(self.manifest["files"])
        self.manifest["total_bytes"] = sum(row["size"] for row in self.manifest["files"].values())
        self.replace_manifest({})
        self.client.operations.clear()
        with self.assertRaisesRegex(RuntimeError, "byte size exceeds its bound"):
            self.verify(locale_origin=ORIGIN)
        self.assertNotIn(("get", publisher.slot_prefix(self.slot) + "data/i18n/manifest.json"), self.client.operations)

    def test_semantically_wrong_shell_fails_even_when_all_committed_hashes_match(self) -> None:
        manifest, files = self.locale_files()
        path = "ja/report.html"
        files[path] = files[path].replace(b'data-page="report"', b'data-page="404"')
        manifest["application_routes"]["ja"]["report.html"] = describe(path, files[path])
        self.prepare_locales(manifest, files)
        with self.assertRaisesRegex(RuntimeError, "wrong page identity"):
            self.verify(locale_origin=ORIGIN)

    def test_locale_descriptor_must_match_the_committed_slot_before_reading_routes(self) -> None:
        manifest, files = self.locale_files()
        manifest["application_routes"]["ja"]["report.html"]["sha256"] = "0" * 64
        self.prepare_locales(manifest, files)
        with self.assertRaisesRegex(RuntimeError, "descriptor differs from the committed"):
            self.verify(locale_origin=ORIGIN)
        self.assertNotIn(("get", publisher.slot_prefix(self.slot) + "ja/report.html"), self.client.operations)

    def test_arbitrary_route_url_cannot_escape_the_slot(self) -> None:
        manifest, files = self.locale_files()
        manifest["application_routes"]["ja"]["report.html"]["path"] = "https://other.invalid/report.html"
        self.prepare_locales(manifest, files)
        with self.assertRaises(guard.locale_routes.RouteVerificationError):
            self.verify(locale_origin=ORIGIN)
        self.assertFalse(any("other.invalid" in key for _operation, key in self.client.operations))

    def test_r2_streams_close_on_success_and_oversized_route_failure(self) -> None:
        manifest, files = self.locale_files()
        self.prepare_locales(manifest, files)
        original_get = self.client.get_object
        streams = []
        corrupt = False

        def tracked_get(*, Bucket, Key):
            response = original_get(Bucket=Bucket, Key=Key)
            if corrupt and Key.endswith("/ja/report.html"):
                response["Body"].close()
                response["Body"] = io.BytesIO(files["ja/report.html"] + b"x")
            streams.append(response["Body"])
            return response

        self.client.get_object = tracked_get
        self.verify(locale_origin=ORIGIN)
        self.assertTrue(streams and all(stream.closed for stream in streams))
        streams.clear()
        corrupt = True
        with self.assertRaisesRegex(RuntimeError, "byte size bound"):
            self.verify(locale_origin=ORIGIN)
        self.assertTrue(streams and all(stream.closed for stream in streams))

    def test_locale_origin_requires_a_locale_manifest_and_valid_origin(self) -> None:
        self.prepare(multilingual=False)
        with self.assertRaisesRegex(RuntimeError, "locale manifest is required"):
            self.verify(locale_origin=ORIGIN)
        self.client.operations.clear()
        with self.assertRaises(guard.locale_routes.RouteVerificationError):
            self.verify(locale_origin="https://other.invalid/ar/")
        self.assertEqual(self.client.operations, [])

    def test_cli_locale_origin_enables_the_r2_route_gate(self) -> None:
        manifest, files = self.locale_files()
        self.prepare_locales(manifest, files)
        argv = ["verify_prepared_static_slot.py", "--slot", self.slot, "--release", self.release,
                "--tree", self.manifest["tree_sha256"], "--locale-origin", ORIGIN]
        output = io.StringIO()
        with patch("sys.argv", argv), patch.object(guard, "build_r2_client", return_value=(self.client, None)), \
                patch.object(guard, "require_env", return_value="bucket"), patch("sys.stdout", output):
            self.assertEqual(guard.main(), 0)
        self.assertEqual(json.loads(output.getvalue())["locale_objects_verified"], 24)

    def test_multilingual_candidate_passes_without_writes_or_full_inventory_reads(self) -> None:
        manifest = self.prepare()
        result = self.verify()
        self.assertTrue(result["verified"])
        self.assertEqual(result["static_objects_verified"], len(guard.REQUIRED_STATIC_PATHS) + len(guard.REQUIRED_LOCALE_PATHS))
        self.assertEqual(result["runtime_objects_verified"], 3)
        self.assertEqual(guard.static_tree_sha256(manifest["files"]), manifest["tree_sha256"])
        self.assertNotEqual(publisher.runtime_tree_sha256(manifest["files"]), manifest["tree_sha256"])
        self.assertTrue(all(operation in {"head", "get"} for operation, _key in self.client.operations))
        self.assertFalse(any(key.endswith("alpha/z.txt") for _operation, key in self.client.operations))

    def test_plain_chinese_candidate_does_not_require_locale_objects(self) -> None:
        self.prepare(multilingual=False)
        result = self.verify()
        self.assertTrue(result["verified"])
        self.assertEqual(result["static_objects_verified"], len(guard.REQUIRED_STATIC_PATHS))

    def test_multilingual_manifest_requires_all_three_locale_homes(self) -> None:
        self.prepare(omit="ar/index.html")
        with self.assertRaisesRegex(RuntimeError, "required object: ar/index.html"):
            self.verify()

    def test_requested_identity_cannot_follow_a_reused_slot(self) -> None:
        self.prepare()
        self.replace_manifest({"release_id": release(18)})
        with self.assertRaisesRegex(RuntimeError, "requested candidate"):
            self.verify()

    def test_manifest_tree_is_recomputed_instead_of_trusting_its_header(self) -> None:
        self.prepare()
        changed = copy.deepcopy(self.manifest["files"])
        changed["alpha.txt"]["sha256"] = "0" * 64
        self.replace_manifest({"files": changed})
        with self.assertRaisesRegex(RuntimeError, "file tree"):
            self.verify()

    def test_incomplete_marker_is_rejected_even_when_not_a_json_object(self) -> None:
        self.prepare()
        self.client.put_object(Bucket="bucket", Key=publisher.incomplete_key(self.slot), Body=b"[]")
        with self.assertRaisesRegex(RuntimeError, "incomplete publication marker"):
            self.verify()

    def test_same_length_corruption_is_rejected_even_with_unchanged_digest_metadata(self) -> None:
        self.prepare()
        key = publisher.slot_prefix(self.slot) + "index.html"
        self.client.objects[key]["body"] = b"x" * len(self.client.objects[key]["body"])
        with self.assertRaisesRegex(RuntimeError, "content differs"):
            self.verify()

    def test_wrong_metadata_is_rejected_even_with_correct_object_bytes(self) -> None:
        self.prepare()
        key = publisher.slot_prefix(self.slot) + "index.html"
        self.client.objects[key]["metadata"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(RuntimeError, "metadata differs"):
            self.verify()

    def test_runtime_binding_and_release_metadata_are_both_checked(self) -> None:
        self.prepare()
        self.replace_manifest({"runtime_data": {**self.manifest["runtime_data"], "tree_sha256": "0" * 64}})
        with self.assertRaisesRegex(RuntimeError, "runtime manifest identities differ"):
            self.verify()
        self.replace_manifest({})
        key = publisher.runtime_release_prefix(self.release) + "catalog.json"
        self.client.objects[key]["metadata"]["release-id"] = release(18)
        with self.assertRaisesRegex(RuntimeError, "runtime metadata differs"):
            self.verify()

    def test_runtime_bytes_and_static_source_must_match(self) -> None:
        self.prepare()
        key = publisher.runtime_release_prefix(self.release) + "catalog.json"
        self.client.objects[key]["body"] = b"x" * len(self.client.objects[key]["body"])
        with self.assertRaisesRegex(RuntimeError, "content differs"):
            self.verify()

    def test_publication_started_during_checks_is_detected_before_return(self) -> None:
        self.prepare()
        get_object = self.client.get_object
        def begin_new_publication(*, Bucket, Key):
            if Key.endswith("/password_rules.json"):
                self.client.put_object(Bucket=Bucket, Key=publisher.incomplete_key(self.slot), Body=b"{}")
            return get_object(Bucket=Bucket, Key=Key)
        self.client.get_object = begin_new_publication
        with self.assertRaisesRegex(RuntimeError, "incomplete publication marker"):
            self.verify()

    def test_manifest_replaced_during_checks_is_detected_before_return(self) -> None:
        self.prepare()
        get_object = self.client.get_object
        def replace_on_runtime_read(*, Bucket, Key):
            if Key.endswith("/password_rules.json"):
                self.replace_manifest({"release_id": release(18)})
            return get_object(Bucket=Bucket, Key=Key)
        self.client.get_object = replace_on_runtime_read
        with self.assertRaisesRegex(RuntimeError, "requested candidate"):
            self.verify()

    def test_publication_started_during_final_manifest_read_is_detected(self) -> None:
        self.prepare()
        get_object = self.client.get_object
        reads = 0
        def begin_on_second_manifest_read(*, Bucket, Key):
            nonlocal reads
            if Key == publisher.manifest_key(self.slot):
                reads += 1
                if reads == 2:
                    self.client.put_object(Bucket=Bucket, Key=publisher.incomplete_key(self.slot), Body=b"{}")
            return get_object(Bucket=Bucket, Key=Key)
        self.client.get_object = begin_on_second_manifest_read
        with self.assertRaisesRegex(RuntimeError, "incomplete publication marker"):
            self.verify()


if __name__ == "__main__":
    unittest.main()
