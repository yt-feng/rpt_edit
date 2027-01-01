#!/usr/bin/env python3
from __future__ import annotations

import subprocess
import json
import re
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from private_release_evidence import DIAGNOSTICS

# This existing CI entrypoint also replays admission and failed-review cleanup.
from test_neutral_edge_release_admission import (
    FailedReviewCancellationTests, FailedReviewCleanupTests, ReleaseAdmissionTests,
)
from test_admit_neutral_release_source import SourceAdmissionTests, WorkflowGateTests
from test_research_refresh_concurrency import ResearchRefreshConcurrencyTests
from test_post_blog_refresh import PostBlogRefreshTests


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/neutral-edge-cutover.yml"


class NeutralEdgeCutoverWorkflowTests(unittest.TestCase):
    def test_catalog_and_locale_modes_keep_activation_history_and_handoff_contracts(self):
        step = self.workflow.split('      - name: Require reviewed main operation\n', 1)[1]
        script = textwrap.dedent(step.split('        run: |\n', 1)[1].split('      - name:', 1)[0])
        variants = [({}, 'catalog'), ({'REQUESTED_PUBLICATION_MODE': 'locales'}, 'locales'),
                    ({'EXTENDED_HANDOFF': 'verified-handoff', 'REQUESTED_PUBLICATION_MODE': 'locales'}, 'catalog'),
                    ({'ENGLISH_HANDOFF': 'verified-handoff'}, 'catalog'),
                    ({'REQUESTED_TRANSLATION_SCOPE': 'release'}, 'full'),
                    ({'REQUESTED_OPERATION': 'rehearse'}, 'full'),
                    ({'REQUESTED_OPERATION': 'locale-shadow', 'REQUESTED_TRANSLATION_SCOPE': 'month'}, 'full'),
                    ({'PORTAL_MULTILINGUAL_LIVE_CONFIGURED': 'false'}, 'full'),
                    ({'PORTAL_MULTILINGUAL_CONFIGURED': 'false'}, 'full'),
                    ({'CATALOG_RECOVERY_RELEASE': 'a' * 32}, 'full'),
                    ({'REQUESTED_PUBLICATION_MODE': 'invalid'}, None)]
        for changes, expected in variants:
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as temporary:
                output, exported = Path(temporary) / 'output', Path(temporary) / 'env'
                env = {'PATH': os.environ['PATH'], 'GITHUB_REF': 'refs/heads/main',
                       'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_SHA': 'a' * 40,
                       'GITHUB_OUTPUT': str(output), 'GITHUB_ENV': str(exported),
                       'REQUESTED_OPERATION': 'migrate', 'REQUESTED_TRANSLATION_SCOPE': 'incremental',
                       'REQUESTED_PUBLICATION_MODE': 'catalog', 'CATALOG_RECOVERY_RELEASE': '',
                       'PORTAL_MULTILINGUAL_CONFIGURED': 'true', 'PORTAL_MULTILINGUAL_LIVE_CONFIGURED': 'true',
                       'PORTAL_MULTILINGUAL_INDEX_START_DATE': '2026-01-01',
                       'EXTENDED_LOCALES_REQUESTED': '', 'EXTENDED_SOURCE_GENERATION': '',
                       'EXTENDED_CANDIDATE_IDS': '', 'EXTENDED_HANDOFF': '', 'ENGLISH_HANDOFF': '', **changes}
                result = subprocess.run(['bash', '-c', script], env=env, text=True, capture_output=True)
                if expected is None:
                    self.assertNotEqual(result.returncode, 0)
                    continue
                self.assertEqual(result.returncode, 0, result.stderr)
                values = dict(line.split('=', 1) for line in output.read_text().splitlines())
                self.assertEqual(values['publication_mode'], expected)
                self.assertEqual(values['english_requested'], str(bool(env['ENGLISH_HANDOFF'])).lower())
                self.assertEqual(values['extended_requested'], str(bool(env['EXTENDED_HANDOFF'])).lower())

    def test_catalog_retention_and_pinned_locale_source_preserve_existing_checks(self):
        def step(name):
            return self.workflow.split('      - name: ' + name + '\n', 1)[1].split('      - name:', 1)[0]
        build = step('Build Korean Japanese and Arabic static locales')
        self.assertLess(build.index('retain_published_core_locales.py'), build.index('build_portal_locales.py'))
        self.assertIn('core_locale_publication_mode=retained', build)
        self.assertIn('echo \'ready=true\' >> "$GITHUB_OUTPUT"', build)
        for name in ('Restore resumable multilingual translation checkpoint',
                     'Use active multilingual cache only without a CI checkpoint',
                     'Detect multilingual translation checkpoint', 'Save multilingual translation checkpoint'):
            self.assertIn("steps.operation.outputs.publication_mode != 'catalog'", step(name))
        for name in ('Build private static release', 'Refresh report catalog with additive PDF sync',
                     'Download private chart search index', 'Translate missing report titles'):
            self.assertIn("if: steps.operation.outputs.publication_mode != 'locales'", step(name))
        restored = step('Restore the latest source for the language update')
        self.assertIn("if: steps.operation.outputs.publication_mode == 'locales'", restored)
        self.assertIn('--active-manifest "$RUNNER_TEMP/previous-slot-manifest.json"', restored)
        snapshot = step('Snapshot the protected source before building variants')
        self.assertIn('--active-manifest "$RUNNER_TEMP/chinese-locale-source.json"', snapshot)
        validation = step('Validate complete static release')
        self.assertIn('retention = validate_retention(', validation)
        self.assertIn('set(retention["detail_prefixes"][locale])', validation)
        self.assertIn('if index_policy != retention["index_policy"]:', validation)
        for filename in ('locale-retention.json', 'locale-retention-active-manifest.json',
                         'chinese-locale-source.json'):
            self.assertIn(filename, DIAGNOSTICS)
            self.assertNotIn(filename, step('Preserve translation diagnostics even on failure'))
            self.assertIn(filename, step('Build public validation artifact'))
        plan = step('Validate multilingual shadow sample plan before upload')
        self.assertIn('manifest_files(load_locale_manifest(', plan)
        self.assertLess(self.workflow.index('Validate multilingual shadow sample plan before upload'),
                        self.workflow.index('Upload inactive static slot and immutable runtime'))

    def test_locale_followup_requires_catalog_acceptance_and_cannot_recurse(self):
        job = self.workflow.split('\n  schedule_locale_followup:\n', 1)[1].split('\n  cleanup_multilingual_shadow:', 1)[0]
        self.assertIn("needs.prepare_release.outputs.publication_mode == 'catalog'", job)
        self.assertIn("needs.prepare_release.result == 'success'", job)
        self.assertIn("needs.prepare_release.outputs.changed != 'true' || needs.cutover.result == 'success'", job)
        self.assertIn('actions: write', job)
        self.assertIn('GH_TOKEN: ${{ github.token }}', job)
        self.assertNotIn('GH_DISPATCH_TOKEN', job)
        self.assertIn('scripts/dispatch_neutral_locale_followup.py', job)

    def test_locale_followup_shell_keeps_verified_history_configuration(self):
        from test_restore_published_chinese_source import PublishedChineseSourceTests
        build = self.workflow.split('      - name: Build Korean Japanese and Arabic static locales\n', 1)[1]
        prefix = '          history_state="$RUNNER_TEMP/active-locale-history.json"'
        configuration = textwrap.dedent(prefix + build.split(prefix, 1)[1].split('          cache_args=()', 1)[0])
        index_prefix = '          index_args=(--index-start-date'
        index_setup = textwrap.dedent(index_prefix + build.split(index_prefix, 1)[1].split(
            '          if [ -n "$PORTAL_MULTILINGUAL_INDEX_ALLOWLIST_PATH" ]', 1)[0])
        for policy in ('incremental', 'history', 'allowlist'):
            historical = policy == 'history'
            fixture = PublishedChineseSourceTests()
            fixture.setUp()
            try:
                if historical:
                    previous = fixture.history_source()
                allowlist = ''
                if policy == 'allowlist':
                    fixture.locale['translation_scope'] = 'release'
                    fixture.locale['index_policy'].update(mode='fixed-publication-cutoff', default='hubs-only',
                                                         allowlist_count=1)
                    fixture.raw['data/i18n/manifest.json'] = json.dumps(fixture.locale).encode()
                    fixture.publish_manifest()
                    allowlist_path = fixture.base / 'allowlist.txt'
                    allowlist_path.write_text('https://portal.example.invalid/\n')
                    allowlist = allowlist_path.name
                receipt, _value = fixture.receipt()
                receipt.rename(fixture.base / 'chinese-locale-source.json')
                output = fixture.base / 'github-output'
                env = dict(os.environ, PUBLICATION_MODE='locales', NEUTRAL_OPERATION='migrate',
                           RUNNER_TEMP=str(fixture.base), GITHUB_OUTPUT=str(output),
                           PORTAL_MULTILINGUAL_TRANSLATION_SCOPE='incremental',
                           PORTAL_MULTILINGUAL_INDEX_START_DATE='2026-10-01',
                           PORTAL_MULTILINGUAL_HISTORY_START_DATE='2026-08-05',
                           PORTAL_MULTILINGUAL_INDEX_ALLOWLIST_PATH=allowlist,
                           PORTAL_MULTILINGUAL_HISTORY_PAUSED='false', PYTHONPATH=str(ROOT / 'scripts'))
                program = 'set -euo pipefail\n' + configuration + index_setup + '\nprintf \'arguments=%s\\n\' "${index_args[*]}" >> "$GITHUB_OUTPUT"\n'
                result = subprocess.run(['bash', '-c', program], cwd=fixture.base, env=env,
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                values = dict(line.split('=', 1) for line in output.read_text().splitlines())
                config = json.loads((fixture.base / 'locale-followup-config.json').read_text())
                self.assertEqual(values['translation_scope'], 'incremental' if policy == 'incremental' else 'release')
                self.assertEqual(config['history_paused'], historical)
                self.assertEqual('--history-' in values['arguments'], historical)
                if historical:
                    self.assertEqual(config['history_daily_limit'], previous['daily_limit'])
                    self.assertEqual(json.loads(Path(config['history_state_in']).read_text()), previous)
                else:
                    self.assertEqual(config['history_state_in'], '')
                self.assertIn('core_locale_publication_mode=translated', result.stdout)
            finally:
                fixture.doCleanups()

    def test_retained_validation_inline_imports_execute_against_real_proof(self):
        from unittest.mock import patch
        from test_retain_published_core_locales import RetentionTests
        fixture = RetentionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.run_retention()
        (fixture.folder / 'locale-retention.json').write_bytes(fixture.receipt_path.read_bytes())
        (fixture.folder / 'locale-retention-active-manifest.json').write_bytes(fixture.active_path.read_bytes())
        step = self.workflow.split('      - name: Validate complete static release\n', 1)[1]
        step = step.split('      - name:', 1)[0]
        pattern = (r'          import sys\n          sys.path.insert\(0, "scripts"\)\n'
                   r'          from portal_locale_manifest import load_locale_manifest\n.*?'
                   r'(?=          if manifest.get\("quality_gate_version"\))')
        match = re.search(pattern, step, re.S)
        self.assertIsNotNone(match)
        namespace = {'root': fixture.root, 'Path': Path, 'os': os}
        with patch.dict(os.environ, {'RETAINED_CORE_LOCALES': 'true', 'RUNNER_TEMP': str(fixture.folder)}):
            exec(textwrap.dedent(match.group(0)), namespace)
        self.assertEqual(namespace['retention']['translation_scope'], 'incremental')
        self.assertEqual(namespace['retention']['index_policy'], namespace['manifest']['index_policy'])

    def test_locale_followup_ready_summary_keeps_fixed_policy_without_history_ledger(self):
        from test_restore_published_chinese_source import PublishedChineseSourceTests
        fixture = PublishedChineseSourceTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.locale['translation_scope'] = 'release'
        fixture.locale['index_policy'].update(mode='fixed-publication-cutoff', default='hubs-only')
        fixture.raw['data/i18n/manifest.json'] = json.dumps(fixture.locale).encode()
        fixture.publish_manifest()
        receipt, _value = fixture.receipt()
        receipt.rename(fixture.base / 'chinese-locale-source.json')
        fixture.populate_followup()
        (fixture.base / 'locale-full-diagnostics.json').write_text(json.dumps({'status': 'passed', 'ready': True}))
        build = self.workflow.split('      - name: Build Korean Japanese and Arabic static locales\n', 1)[1]
        build = build.split('      - name:', 1)[0]
        program = textwrap.dedent(build.split('          python3 - <<\'PY\' >> "$GITHUB_OUTPUT"\n', 1)[1].split('          PY\n', 1)[0])
        summary = fixture.base / 'summary'
        env = dict(os.environ, PUBLICATION_MODE='locales', PORTAL_MULTILINGUAL_TRANSLATION_SCOPE='release',
                   RUNNER_TEMP=str(fixture.base), GITHUB_STEP_SUMMARY=str(summary), PYTHONPATH=str(ROOT / 'scripts'))
        result = subprocess.run([sys.executable, '-c', program], cwd=fixture.base, env=env,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'ready=true')
        self.assertIn('fixed-index candidate', summary.read_text())
        self.assertFalse((fixture.root / 'data/i18n/history-release.json').exists())

    def test_automatic_environment_preflight_accepts_no_reviewers_and_rejects_lookup_failure(self):
        step = self.workflow.split('      - name: Require automatic extended production environment\n', 1)[1]
        step = step.split('      - name:', 1)[0]
        script = textwrap.dedent(step.split('        run: |\n', 1)[1])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            gh = root / 'gh'
            gh.write_text('#!/bin/sh\nprintf "%s\\n" "$REVIEWERS_PRESENT"\nexit "$LOOKUP_STATUS"\n')
            gh.chmod(0o755)
            for reviewers, status, accepted in [('false', '0', True), ('true', '0', False),
                                               ('false', '1', False), ('', '0', False)]:
                with self.subTest(reviewers=reviewers, status=status):
                    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True,
                        env={**os.environ, 'PATH': str(root) + os.pathsep + os.environ['PATH'],
                             'GITHUB_REPOSITORY': 'example/repo', 'REVIEWERS_PRESENT': reviewers,
                             'LOOKUP_STATUS': status})
                    self.assertEqual(result.returncode == 0, accepted, result.stderr)

    def test_catalog_inheritance_precedes_scan_and_is_checked_before_upload(self):
        names = ["Load the current catalog before refreshing sources",
                 "Refresh report catalog with additive PDF sync", "Build private static release",
                 "Verify catalog IDs after the source build",
                 "Verify catalog inheritance before publication",
                 "Upload inactive static slot and immutable runtime"]
        offsets = [self.workflow.index("      - name: " + name + "\n") for name in names]
        self.assertEqual(offsets, sorted(offsets))
        for name in (names[3], names[4]):
            step = self.workflow.split("      - name: " + name + "\n", 1)[1].split("      - name:", 1)[0]
            self.assertIn('scripts/restore_published_catalog.py validate', step)
            self.assertIn('--catalog-path "$RUNNER_TEMP/portal-private-runtime/data/catalog.json"', step)
            self.assertIn('--public-catalog-path _neutral_site/data/catalog.json', step)
            self.assertIn('--manifest "$RUNNER_TEMP/catalog-inheritance.json"', step)
            self.assertNotIn('continue-on-error', step)
            self.assertNotIn('|| true', step)

    def test_previous_catalog_details_stay_on_the_runner(self):
        self.assertNotIn("_release_validation/previous/catalog.json", self.workflow)
        self.assertNotIn("_release_validation/previous/sitemap.xml", self.workflow)
        self.assertIn(" > _release_validation/previous/catalog.sha256", self.workflow)
        self.assertIn("cmp _release_validation/previous/catalog.sha256 <(sha256sum", self.workflow)
        self.assertIn('--previous "$RUNNER_TEMP/live-catalog-before.json"', self.workflow)
        self.assertIn("jq '{schema_version,required_count,required_sha256,sources}'", self.workflow)
        self.assertIn('for key in catalog) or any(member_only_report(row)', self.workflow)

    def test_actual_restore_step_forbids_automatic_historical_override(self):
        block = self.workflow.split("      - name: Load the current catalog before refreshing sources\n", 1)[1].split("      - name:", 1)[0]
        script = textwrap.dedent(block.split("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            record = root / 'args.txt'
            python = root / 'python3'
            python.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARG_RECORD"\n')
            python.chmod(0o755)
            env = {**os.environ, 'PATH': str(root) + os.pathsep + os.environ['PATH'],
                   'RUNNER_TEMP': str(root), 'R2_OBJECT_PREFIX': 'reports', 'ARG_RECORD': str(record)}
            release = 'a' * 32
            for event, recovery, accepted in [('schedule', '', True), ('workflow_dispatch', release, True),
                                              ('schedule', release, False), ('workflow_run', release, False)]:
                with self.subTest(event=event, recovery=bool(recovery)):
                    record.unlink(missing_ok=True)
                    result = subprocess.run(['bash', '-c', script], cwd=root,
                                            env={**env, 'GITHUB_EVENT_NAME': event, 'CATALOG_RECOVERY_RELEASE': recovery},
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, accepted, result.stderr)
                    self.assertEqual(record.exists(), accepted)
                    if accepted:
                        args = record.read_text().splitlines()
                        self.assertIn('scripts/restore_published_catalog.py', args)
                        self.assertIn(str(root / 'previous-edge-state.json'), args)
                        self.assertIn(str(root / 'previous-public-catalog.json'), args)
                        self.assertEqual('--recovery-release' in args, bool(recovery))
                        if recovery:
                            self.assertEqual(args[args.index('--recovery-release') + 1], release)

    def test_fresh_cutover_runner_installs_storage_and_live_audit_dependencies(self):
        for path in (WORKFLOW, ROOT / '.github/workflows/neutral-locale-resume.yml'):
            step = path.read_text().split('      - name: Verify committed candidate immediately before cutover', 1)[1]
            step = step.split('      - name: ', 1)[0]
            self.assertIn('"boto3>=1.34,<2" "requests>=2.31,<3"', step)
            self.assertIn('scripts/verify_prepared_static_slot.py', step)
        recovery = (ROOT / '.github/workflows/neutral-locale-resume.yml').read_text()
        setup = recovery.split('      - name: Install read-only recovery dependencies', 1)[1].split('      - name: ', 1)[0]
        self.assertIn('"requests>=2.31,<3"', setup)

    def test_chart_public_content_is_bound_to_candidate_and_transactional_acceptance(self):
        prepare = self.workflow.split("Build public validation artifact", 1)[1].split(
            "Upload release validation artifact", 1)[0]
        self.assertIn("scripts/verify_public_chart_index.py prepare", prepare)
        self.assertIn("--index _neutral_site/data/chart_search_index.json", prepare)
        self.assertIn("--output _release_validation/candidate/chart-index-expected.json", prepare)
        acceptance = self.workflow.split("Accept prepared release through the live edge", 1)[1].split(
            "Audit extended locale pages after live cutover", 1)[0]
        self.assertIn("$origin/.well-known/edge-release/$STATIC_RELEASE/data/chart_search_index.json", acceptance)
        self.assertIn("$origin/data/chart_search_index.json", acceptance)
        self.assertEqual(acceptance.count('--expect-sha256 "$chart_sha" --expected-bytes "$chart_bytes"'), 2)
        self.assertIn("scripts/verify_public_chart_index.py verify", acceptance)
        self.assertIn("--output _release_acceptance/chart-index.json", acceptance)
        self.assertNotIn("continue-on-error", acceptance)
        self.assertIn("steps.release_acceptance.outcome != 'success'", self.workflow)
        evidence = self.workflow.split("Preserve public chart acceptance evidence", 1)[1].split(
            "cleanup_multilingual_shadow:", 1)[0]
        self.assertIn("if: always()", evidence)
        self.assertIn("neutral-release-acceptance-${{ github.run_id }}-${{ github.run_attempt }}", evidence)
        self.assertIn("_release_validation/candidate/chart-index-expected.json", evidence)
        self.assertIn("_release_acceptance/chart-index.json", evidence)
        self.assertNotIn("public-chart-index-after.json", evidence)
        for path in (WORKFLOW, ROOT / ".github/workflows/public-identity-guard.yml",
                     ROOT / ".github/workflows/neutral-locale-resume.yml"):
            self.assertIn("scripts/test_verify_public_chart_index.py", path.read_text())


    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = WORKFLOW.read_text(encoding="utf-8")

    def test_public_release_reads_share_bounded_atomic_transport(self):
        # Include rollback and baseline reads: the production incident timed out
        # twice on the same 12.8 MB catalog, on both sides of the transaction.
        steps = (
            "Capture exact previous state and public discovery",
            "Prove live release is unchanged before cutover",
            "Require live search support for language variants",
            "Accept prepared release through the live edge",
            "Verify exact previous release after rollback",
        )
        for name in steps:
            step = self.workflow.split("      - name: " + name + "\n", 1)[1]
            step = step.split("      - name: ", 1)[0]
            self.assertIn("scripts/fetch_release_asset.py", step, name)
            self.assertNotIn("curl ", step, name)
            self.assertIn("--max-total-time", step, name)
            self.assertNotIn("continue-on-error", step, name)
        acceptance = self.workflow.split("Accept prepared release through the live edge", 1)[1]
        acceptance = acceptance.split("Audit extended locale pages after live cutover", 1)[0]
        self.assertEqual(acceptance.count('--expected-file "_release_validation/candidate/catalog.json"'), 2)
        self.assertIn('--expected-file "_release_validation/candidate/data/i18n/manifest.json"', acceptance)
        # The state check now owns its bounded reads and only compares a
        # successfully fetched response. Both release paths exercise that
        # transport with a failed read between otherwise valid responses.
        self.assertIn("set -euo pipefail", acceptance)
        self.assertIn("python3 -B scripts/verify_edge_activation.py\n"
                      "          python3 -B scripts/edge_route_cutover.py verify", acceptance)
        self.assertNotIn("|| true", acceptance)
        rollback = self.workflow.split("Verify exact previous release after rollback", 1)[1]
        rollback = rollback.split("Enforce transactional outcome", 1)[0]
        self.assertIn('--expected-file "$RUNNER_TEMP/live-catalog-before.json"', rollback)
        self.assertIn('--attempts 8', rollback)
        self.assertNotIn('|| true', rollback)

    def test_transport_regressions_run_before_merge_and_in_both_release_paths(self):
        for path in (
            WORKFLOW,
            ROOT / ".github/workflows/neutral-locale-resume.yml",
            ROOT / ".github/workflows/public-identity-guard.yml",
        ):
            self.assertIn("scripts/test_fetch_release_asset.py", path.read_text(), str(path))

    def test_history_release_uses_only_active_ledger_and_fixed_daily_quota(self):
        restore = self.workflow.index("Restore history release ledger from active production only")
        build = self.workflow.index("Build Korean Japanese and Arabic static locales")
        self.assertLess(restore, build)
        ledger_step = self.workflow[restore:build]
        self.assertIn("$PREVIOUS_STATIC_RELEASE/data/i18n/history-release.json", ledger_step)
        self.assertNotIn("actions/cache", ledger_step)
        self.assertIn('if [ "$MULTILINGUAL_LIVE" = "true" ]', ledger_step)
        self.assertIn("do not reset the daily release quota", ledger_step)
        locale_step = self.workflow[build:self.workflow.index("Detect multilingual translation checkpoint")]
        self.assertIn('history_daily_limit=100', locale_step)
        self.assertIn('history_state="$RUNNER_TEMP/active-locale-history.json"', locale_step)
        self.assertIn('--history-daily-limit "$history_daily_limit"', locale_step)
        self.assertIn('--history-state-in "$history_state"', locale_step)
        self.assertIn('from restore_published_chinese_source import followup_configuration', locale_step)
        self.assertIn('history_state="$(jq -r \'.history_state_in // empty\' "$config")"', locale_step)
        self.assertIn('validate_followup(Path("_neutral_site")', locale_step)
        self.assertIn('TZ=Asia/Shanghai date +%F', locale_step)
        self.assertIn('--history-start-date "$PORTAL_MULTILINGUAL_HISTORY_START_DATE"', locale_step)
        self.assertIn('true) index_args+=(--history-paused)', locale_step)

    def test_materialized_detail_contract_is_checked_before_expensive_work(self):
        materialize = self.workflow.index("Materialize private deployment profile")
        preflight = self.workflow.index("Validate materialized locale detail hooks before refresh")
        refresh = self.workflow.index("Refresh report catalog with additive PDF sync")
        translation = self.workflow.index("Translate missing report titles")
        self.assertLess(materialize, preflight)
        self.assertLess(preflight, refresh)
        self.assertLess(preflight, translation)
        step = self.workflow[preflight:refresh]
        self.assertIn("steps.operation.outputs.multilingual_enabled == 'true'", step)
        self.assertIn('Path("portal_suite/site_src/assets/app.js").read_text', step)
        self.assertIn("for locale in LOCALES:", step)
        self.assertIn('inject_locale_detail_hooks(source, "app.js", locale)', step)
        self.assertIn('["node", "--check"]', step)
        self.assertIn("capture_output=True", step)
        self.assertNotIn("DEEPSEEK_API_KEY", step)
        self.assertNotIn("print(source)", step)

    def test_title_checkpoint_is_saved_before_multilingual_work(self):
        restore = self.workflow.index("Restore source title checkpoint")
        translate = self.workflow.index("Translate missing report titles")
        detect = self.workflow.index("Detect source title checkpoint")
        save = self.workflow.index("Save source title checkpoint")
        locale = self.workflow.index("Build Korean Japanese and Arabic static locales")
        self.assertLess(restore, translate)
        self.assertLess(translate, detect)
        self.assertLess(detect, save)
        self.assertLess(save, locale)
        self.assertIn("uses: actions/cache/restore@v4", self.workflow[restore:translate])
        self.assertIn('portal-title-cache-v1-', self.workflow[restore:translate])
        self.assertIn('--cache-path "$RUNNER_TEMP/portal-title-cache/cache-v1.json"', self.workflow[translate:detect])
        self.assertIn('--seed-catalog-path "$RUNNER_TEMP/previous-public-catalog.json"', self.workflow[translate:detect])
        self.assertIn("if: always()", self.workflow[detect:save])
        self.assertIn("scripts/validate_portal_locale_checkpoint.py --kind title", self.workflow[detect:save])
        self.assertLess(self.workflow[detect:save].index("scripts/validate_portal_locale_checkpoint.py --kind title"),
                        self.workflow[detect:save].index('echo "present=true"'))
        self.assertIn("if: always() && steps.public_title_checkpoint.outcome == 'success'", self.workflow[save:locale])
        self.assertIn("scripts/project_portal_title_checkpoint.py portal_suite/data/catalog.json", self.workflow[detect:save])
        self.assertIn("uses: actions/cache/save@v4", self.workflow[save:locale])
        self.assertIn("python3 -B scripts/test_translate_portal_titles.py", self.workflow)

    def test_individual_title_failures_warn_without_blocking_publication(self):
        start = self.workflow.index('Translate missing report titles')
        end = self.workflow.index('Detect source title checkpoint')
        step = self.workflow[start:end]
        self.assertNotIn('--fail-on-error', step)
        self.assertNotIn('continue-on-error', step)
        self.assertIn('set -euo pipefail', step)
        self.assertIn('last_run_failed', step)
        self.assertIn('::warning title=Report title translation deferred::', step)
        self.assertIn('missing translations retry on the next run', step)

    def test_incremental_scope_is_default_and_shared_by_canary_and_full_build(self):
        trigger = self.workflow.split("\npermissions:\n", 1)[0]
        scope_input = trigger.split("      translation_scope:\n", 1)[1]
        self.assertIn("required: true", scope_input)
        self.assertIn("type: choice", scope_input)
        self.assertRegex(scope_input, r"options:\n\s+- incremental\n\s+- release\n\s+- month\n\s+default: incremental")
        locale = self.workflow.split("Build Korean Japanese and Arabic static locales", 1)[1].split(
            "Detect multilingual translation checkpoint", 1)[0]
        self.assertIn(
            "PORTAL_MULTILINGUAL_TRANSLATION_SCOPE: ${{ inputs.translation_scope || 'incremental' }}",
            locale,
        )
        shared_args = locale.split("          locale_args=(\n", 1)[1].split("\n          )", 1)[0]
        self.assertIn('--allow-source-fallback', shared_args)
        self.assertIn('--offline-time-budget-seconds 60', locale)
        self.assertIn('--offline-time-budget-seconds 600', locale)
        self.assertIn('--translation-scope "$PORTAL_MULTILINGUAL_TRANSLATION_SCOPE"', shared_args)
        self.assertEqual(locale.count("--translation-scope"), 1)
        self.assertIn('scripts/build_portal_locales.py "${locale_args[@]}"', locale)
        self.assertIn('scripts/build_portal_locales.py "${locale_args[@]}"', locale)
        self.assertIn("--workers 1", locale)
        self.assertIn("Locale translation scope:", locale)

    def test_locale_translation_uses_one_offline_engine_without_provider_secrets(self):
        locale = self.workflow.split("Build Korean Japanese and Arabic static locales", 1)[1].split(
            "Detect multilingual translation checkpoint", 1)[0]
        self.assertIn("--provider hymt", locale)
        self.assertIn("--checkpoint-on-budget --workers 1", locale)
        self.assertNotIn("DEEPSEEK_API_KEY", locale)
        self.assertNotIn("DEEPL_API_KEY", locale)

    def test_locale_inventory_and_rendering_have_a_bound_and_resource_telemetry(self):
        locale = self.workflow.split("Build Korean Japanese and Arabic static locales", 1)[1].split(
            "Detect multilingual translation checkpoint", 1)[0]
        self.assertIn("timeout-minutes: ${{", locale)
        self.assertIn("&& 180 || 75 }}", locale)
        self.assertIn("run_with_resource_monitor.py --label locale-preflight --", locale)
        self.assertIn("run_with_resource_monitor.py --label locale-build --", locale)
        self.assertNotIn("continue-on-error", locale)
        persistence = self.workflow.split("Detect multilingual translation checkpoint", 1)[1].split(
            "Report optional cache service failures", 1)[0]
        self.assertIn("if: always()", persistence)

    def test_month_scope_is_rejected_before_provider_calls_unless_shadow(self):
        locale = self.workflow.split("Build Korean Japanese and Arabic static locales", 1)[1].split(
            "Detect multilingual translation checkpoint", 1)[0]
        shell = locale.split("        run: |\n", 1)[1]
        guard = 'case "$PORTAL_MULTILINGUAL_TRANSLATION_SCOPE" in' + shell.split(
            'case "$PORTAL_MULTILINGUAL_TRANSLATION_SCOPE" in', 1)[1].split('          cache_args=()', 1)[0]
        guard = textwrap.dedent(guard)
        self.assertIn('case "$PORTAL_MULTILINGUAL_TRANSLATION_SCOPE" in', guard)
        self.assertNotIn("python", guard)
        self.assertNotIn("curl", guard)
        for scope in ("incremental", "release", "month", "", "all", "month; exit 0"):
            for operation in ("locale-shadow", "rehearse", "migrate"):
                with self.subTest(scope=scope, operation=operation):
                    result = subprocess.run(
                        ["/bin/bash", "-c", guard],
                        env={"PORTAL_MULTILINGUAL_TRANSLATION_SCOPE": scope, "NEUTRAL_OPERATION": operation},
                        capture_output=True, text=True, check=False,
                    )
                    allowed = scope in {"incremental", "release"} or (scope == "month" and operation == "locale-shadow")
                    self.assertEqual(result.returncode, 0 if allowed else 2, result.stdout + result.stderr)
        cutover = self.workflow.split("\n  cutover:\n", 1)[1].split("\n    runs-on:", 1)[0]
        self.assertIn("needs.prepare_release.outputs.operation != 'locale-shadow'", cutover)

    def test_incremental_scope_does_not_restore_or_pass_historical_ledger(self):
        ledger = self.workflow.split("Restore history release ledger from active production only", 1)[1].split(
            "Build Korean Japanese and Arabic static locales", 1)[0]
        self.assertIn("(inputs.translation_scope || 'incremental') != 'incremental'", ledger)
        locale = self.workflow.split("Build Korean Japanese and Arabic static locales", 1)[1].split(
            "Detect multilingual translation checkpoint", 1)[0]
        setup = locale.split('          index_args=(--index-start-date', 1)[1].split(
            '          if [ -n "$PORTAL_MULTILINGUAL_INDEX_ALLOWLIST_PATH" ]', 1)[0]
        setup = 'index_args=(--index-start-date ' + textwrap.dedent(setup)
        for scope in ("incremental", "release"):
            with tempfile.TemporaryDirectory() as temporary:
                env = {
                    "PORTAL_MULTILINGUAL_TRANSLATION_SCOPE": scope,
                    "PORTAL_MULTILINGUAL_INDEX_START_DATE": "2026-09-05",
                    "PORTAL_MULTILINGUAL_HISTORY_START_DATE": "2026-08-05",
                    "PORTAL_MULTILINGUAL_HISTORY_PAUSED": "false",
                    "RUNNER_TEMP": temporary,
                    "history_daily_limit": "100",
                    "history_state": str(Path(temporary) / 'active-locale-history.json'),
                    "PATH": "/usr/bin:/bin",
                }
                result = subprocess.run(["/bin/bash", "-c", setup + '\nprintf "%s\\n" "${index_args[@]}"'],
                                        env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual("--history-start-date" in result.stdout, scope == "release")
                self.assertIn("--index-start-date\n2026-09-05", result.stdout)
        self.assertIn('elif ready:', locale)
        self.assertIn('Historical backfill and historical placeholder pages are disabled.', locale)

    def test_shadow_plan_is_validated_before_bounded_parallel_upload(self):
        plan = self.workflow.index("Validate multilingual shadow sample plan before upload")
        upload = self.workflow.index("Upload inactive static slot and immutable runtime")
        self.assertLess(plan, upload)
        self.assertIn("scripts/audit_portal_shadow_preview.py plan", self.workflow[plan:upload])
        upload_step = self.workflow[upload:self.workflow.index("Prepare isolated multilingual shadow worker")]
        self.assertIn('--max-workers 16', upload_step)
        self.assertIn('--head-workers 8', upload_step)
        self.assertIn('automatic incremental refresh', self.workflow.split('\non:', 1)[0])

    def test_static_policy_validation_matches_only_the_selected_scope(self):
        import os
        from unittest.mock import patch
        block = self.workflow.split('          index_policy = manifest.get("index_policy") or {}', 1)[1].split(
            '          def safe_required_path', 1)[0]
        block = textwrap.dedent('          index_policy = manifest.get("index_policy") or {}' + block)
        for scope in ("incremental", "release", "month"):
            incremental = scope == "incremental"
            manifest = {"translation_scope": scope, "index_policy": {
                "index_start_date": "2026-09-05",
                "mode": "incremental-publication-cutoff" if incremental else "fixed-publication-cutoff",
                "default": "new-content-and-core-hubs" if incremental else "hubs-only",
                "history_release_count": 0,
                "translation_mode": "new-content-only",
            }}
            env = {"PORTAL_MULTILINGUAL_INDEX_START_DATE": "2026-09-05", "PORTAL_MULTILINGUAL_TRANSLATION_SCOPE": scope}
            with patch.dict(os.environ, env), self.subTest(scope=scope):
                exec(block, {"manifest": manifest, "os": os, "retention": None})
                manifest["translation_scope"] = "different"
                with self.assertRaises(SystemExit):
                    exec(block, {"manifest": manifest, "os": os, "retention": None})
                manifest["translation_scope"] = scope
                manifest["index_policy"]["index_start_date"] = "2026-08-05"
                with self.assertRaises(SystemExit):
                    exec(block, {"manifest": manifest, "os": os, "retention": None})
                manifest["index_policy"]["index_start_date"] = "2026-09-05"
                if incremental:
                    manifest["index_policy"]["history_release_count"] = 1
                    with self.assertRaises(SystemExit):
                        exec(block, {"manifest": manifest, "os": os, "retention": None})

    def test_schedule_and_content_triggers_are_gated_and_reviewed(self) -> None:
        trigger = self.workflow[: self.workflow.index("\npermissions:\n")]
        self.assertIn('cron: "30 1,5,9,13 * * *"', trigger)
        self.assertIn("workflow_run:", trigger)
        for producer in (
            "Catalog build",
            "Handoff replay",
            "Batch processing",
            "Collection intake",
            "Document intake",
            "Feed intake",
            "Draft intake",
            "Index build",
        ):
            self.assertIn(f"- {producer}", trigger)
        self.assertNotIn("Mirror synchronization", trigger)
        self.assertIn("types: [completed]", trigger)
        self.assertIn("branches: [main]", trigger)
        self.assertRegex(trigger, r"(?m)^\s+- rehearse\s*$")
        self.assertRegex(trigger, r"(?m)^\s+- locale-shadow\s*$")
        self.assertRegex(trigger, r"(?m)^\s+- migrate\s*$")
        self.assertNotIn("switch", trigger)
        self.assertIn("default: rehearse", trigger)
        self.assertIn("vars.NEUTRAL_SCHEDULE_ENABLED == 'true'", self.workflow)
        self.assertIn("vars.PORTAL_MULTILINGUAL_ENABLED != 'true'", self.workflow)
        self.assertIn("vars.PORTAL_MULTILINGUAL_LIVE == 'true'", self.workflow)
        self.assertIn("github.event.workflow_run.conclusion == 'success'", self.workflow)
        self.assertIn("github.event.workflow_run.head_branch == github.event.repository.default_branch", self.workflow)
        self.assertIn("github.event.workflow_run.head_repository.full_name == github.repository", self.workflow)
        self.assertIn('case "$GITHUB_EVENT_NAME" in', self.workflow)
        self.assertIn('rehearse|locale-shadow|migrate) operation="$REQUESTED_OPERATION"', self.workflow)
        self.assertIn('schedule|workflow_run|repository_dispatch)', self.workflow)
        self.assertIn('types: [portal-dropbox-report-refresh]', self.workflow)

        operation = self.workflow[
            self.workflow.index("Require reviewed main operation"):
            self.workflow.index("Checkout public source")
        ]
        self.assertIn(
            "PORTAL_MULTILINGUAL_INDEX_START_DATE: "
            "${{ vars.PORTAL_MULTILINGUAL_INDEX_START_DATE || '' }}",
            operation,
        )
        self.assertIn(
            "PORTAL_MULTILINGUAL_LIVE_CONFIGURED: "
            "${{ vars.PORTAL_MULTILINGUAL_LIVE || 'false' }}",
            operation,
        )
        self.assertIn('if [ "$operation" = "locale-shadow" ]; then', operation)
        self.assertIn('multilingual_enabled="true"', operation)
        self.assertNotIn("PORTAL_MULTILINGUAL_ACTIVATION_APPROVED", operation)
        self.assertNotIn("PORTAL_MULTILINGUAL_APPROVED_STATIC_TREE", operation)
        self.assertIn('true|false) multilingual_live="$PORTAL_MULTILINGUAL_LIVE_CONFIGURED"', operation)
        self.assertIn("PORTAL_MULTILINGUAL_LIVE must be true or false", operation)
        self.assertIn('if [ -n "$PORTAL_MULTILINGUAL_INDEX_START_DATE" ]; then', operation)
        self.assertIn('parsed = date.fromisoformat(value)', operation)
        self.assertIn('parsed.isoformat() != value', operation)
        self.assertIn('elif [ "$operation" != "locale-shadow" ]; then', operation)
        self.assertIn(
            "Multilingual cutover requires a fixed PORTAL_MULTILINGUAL_INDEX_START_DATE",
            operation,
        )
        self.assertIn("printf 'commit_sha=%s\\n'", operation)
        self.assertIn("printf 'multilingual_enabled=%s\\n'", operation)
        self.assertIn("printf 'multilingual_live=%s\\n'", operation)

    def test_prepare_and_cutover_are_separate_bounded_jobs(self) -> None:
        self.assertIn("  prepare_release:\n", self.workflow)
        self.assertIn("  multilingual_approval:\n", self.workflow)
        self.assertIn("  cutover:\n", self.workflow)
        self.assertIn(
            "needs: [prepare_release, multilingual_approval, extended_locales_approval, english_approval, extended_daily_review, english_daily_review]",
            self.workflow,
        )
        prepare = self.workflow.index("  prepare_release:\n")
        upload = self.workflow.index("Upload inactive static slot and immutable runtime")
        approval = self.workflow.index("  multilingual_approval:\n")
        cutover = self.workflow.index("  cutover:\n")
        deploy = self.workflow.index("Deploy prepared neutral edge release")
        self.assertLess(prepare, upload)
        self.assertLess(upload, approval)
        self.assertLess(approval, cutover)
        self.assertLess(upload, cutover)
        self.assertLess(cutover, deploy)
        self.assertIn("--max-workers 16", self.workflow[upload:cutover])
        preparation = self.workflow[prepare:cutover]
        preparation_timeout = int(re.search(r"^    timeout-minutes: (\d+)$", preparation, re.M)[1])
        upload_step = self.workflow[upload:cutover].split("      - name:", 1)[0]
        upload_timeout = int(re.search(r"^        timeout-minutes: (\d+)$", upload_step, re.M)[1])
        # The observed full build takes 111 minutes before the 44k-file upload.
        # Leave 30 minutes for post-upload checks without weakening either gate.
        self.assertGreaterEqual(upload_timeout, 90)
        self.assertGreaterEqual(preparation_timeout, 120 + upload_timeout + 30)
        self.assertLessEqual(preparation_timeout, 360)
        transaction = self.workflow[cutover:].split("  cleanup_multilingual_shadow:", 1)[0]
        job_timeout = int(re.search(r"^    timeout-minutes: (\d+)$", transaction, re.M)[1])
        step_timeouts = [int(value) for value in re.findall(r"^        timeout-minutes: (\d+)$", transaction, re.M)]
        self.assertGreaterEqual(job_timeout, sum(step_timeouts) + 20)
        extended = transaction.split("Audit extended locale pages after live cutover", 1)[1].split(
            "Roll back failed release or completed rehearsal", 1)[0]
        self.assertIn("timeout-minutes: 15", extended)
        self.assertLessEqual(job_timeout, 360)
        self.assertEqual(self.workflow.count("ref: ${{ github.sha }}"), 8)
        for job in ('source_admission', 'prepare_release', 'extended_daily_review', 'english_daily_review', 'english_approval',
                    'reject_failed_daily_review', 'cutover'):
            block = re.search(r'^  '+job+r':\n(.*?)(?=^  [a-z_]+:\n|\Z)', self.workflow, re.M | re.S)[1]
            self.assertEqual(block.count("ref: ${{ github.sha }}"), 1, job)
        self.assertNotIn("ref: main", self.workflow)
        self.assertNotIn('echo "::add-mask::$release_id"', self.workflow)

    def test_cutover_transaction_guard_receives_empty_extended_locale_value(self) -> None:
        cutover = self.workflow.split("\n  cutover:\n", 1)[1].split("\n    steps:\n", 1)[0]
        self.assertIn(
            "EXTENDED_LOCALES: ${{ needs.prepare_release.outputs.extended_locales || '' }}",
            cutover,
        )

    def test_portal_suite_uses_stable_isolated_node_runner(self) -> None:
        self.assertIn("for test_file in portal_suite/tests/*.test.mjs; do", self.workflow)
        self.assertIn('node "$test_file"', self.workflow)
        self.assertNotIn("node --test portal_suite/tests/*.test.mjs", self.workflow)
        self.assertNotIn("--test-isolation", self.workflow)

    def test_multilingual_release_is_opt_in_cached_and_transactional(self) -> None:
        prepare_start = self.workflow.index("  prepare_release:\n")
        prepare_steps = self.workflow.index("    steps:\n", prepare_start)
        prepare_header = self.workflow[prepare_start:prepare_steps]
        validate_source = self.workflow[
            self.workflow.index("Validate public source"):
            self.workflow.index("Prepare masked release context")
        ]
        restore = self.workflow.index("Restore resumable multilingual translation checkpoint")
        active_cache = self.workflow.index("Use active multilingual cache only without a CI checkpoint")
        hot_report_source = self.workflow.index("Download public Hot Reports translation source")
        base_build = self.workflow.index("Build private static release")
        locale_build = self.workflow.index("Build Korean Japanese and Arabic static locales")
        detect_checkpoint = self.workflow.index("Detect multilingual translation checkpoint")
        save_checkpoint = self.workflow.index("Save multilingual translation checkpoint")
        validate_release = self.workflow.index("Validate complete static release")
        brand_check = self.workflow.index("Validate built public brand")
        upload = self.workflow.index("Upload inactive static slot and immutable runtime")

        self.assertLess(restore, active_cache)
        self.assertLess(hot_report_source, locale_build)
        self.assertLess(active_cache, base_build)
        self.assertLess(base_build, locale_build)
        self.assertLess(locale_build, detect_checkpoint)
        self.assertLess(detect_checkpoint, save_checkpoint)
        self.assertLess(save_checkpoint, validate_release)
        self.assertLess(locale_build, validate_release)
        self.assertLess(validate_release, brand_check)
        self.assertLess(brand_check, upload)
        self.assertGreaterEqual(
            self.workflow.count("if: steps.operation.outputs.multilingual_enabled == 'true'"),
            3,
        )
        self.assertIn(
            "multilingual_enabled: ${{ steps.operation.outputs.multilingual_enabled }}",
            prepare_header,
        )
        self.assertIn(
            "multilingual_live: ${{ steps.operation.outputs.multilingual_live }}",
            prepare_header,
        )

        hot_report_download = self.workflow[hot_report_source:restore]
        self.assertIn("if: steps.operation.outputs.multilingual_enabled == 'true'", hot_report_download)
        self.assertIn('key = "_hot-reports/indexes/public-v2.json"', hot_report_download)
        self.assertIn("read_r2_bytes(client, bucket, key, maximum=4 * 1024 * 1024)", hot_report_download)
        self.assertIn("Hot Reports public translation source is unavailable", hot_report_download)
        self.assertIn('Path(os.environ["RUNNER_TEMP"]) / "hot-reports-public-v2.json"', hot_report_download)

        restore_cache = self.workflow[restore:active_cache]
        self.assertIn("uses: actions/cache/restore@v4", restore_cache)
        self.assertIn("${{ runner.temp }}/portal-locale-cache/cache-v1.json.gz", restore_cache)
        self.assertIn(
            "key: portal-locale-cache-${{ hashFiles('scripts/build_portal_locales.py') }}-"
            "${{ github.run_id }}-${{ github.run_attempt }}",
            restore_cache,
        )
        restore_keys = restore_cache.split("restore-keys: |\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(
            [line.strip() for line in restore_keys.splitlines()],
            [
                "portal-locale-cache-",
            ],
        )

        cache = self.workflow[active_cache:base_build]
        checkpoint_guard = cache.index('if [ -s "$cache_path" ]; then')
        active_download = cache.index('status="$(python3 -B scripts/read_private_locale_checkpoint.py')
        self.assertLess(checkpoint_guard, active_download)
        self.assertIn("Using the latest resumable CI translation checkpoint", cache)
        self.assertIn("exit 0", cache[checkpoint_guard:active_download])
        self.assertIn(
            '--state "$RUNNER_TEMP/previous-edge-state.json" --output "$active_cache"',
            cache,
        )
        self.assertRegex(cache, r"(?m)^\s+404\)\s*$")
        self.assertIn('mv "$active_cache" "$cache_path"', cache)
        self.assertNotIn('rm -f "$cache_path"', cache)

        locale = self.workflow[locale_build:detect_checkpoint]
        self.assertNotIn("DEEPSEEK_API_KEY", locale)
        self.assertNotIn("DEEPL_API_KEY", locale)
        self.assertIn("--provider hymt", locale)
        self.assertIn(
            "PORTAL_MULTILINGUAL_INDEX_START_DATE: "
            "${{ vars.PORTAL_MULTILINGUAL_INDEX_START_DATE || '' }}",
            locale,
        )
        self.assertIn(
            "PORTAL_MULTILINGUAL_INDEX_ALLOWLIST_PATH: "
            "${{ vars.PORTAL_MULTILINGUAL_INDEX_ALLOWLIST_PATH || '' }}",
            locale,
        )
        for argument in (
            "--root _neutral_site",
            '--site-url "$LIVE_ORIGIN"',
            '--hot-report-index "$RUNNER_TEMP/hot-reports-public-v2.json"',
            "--cache-out _neutral_site/data/i18n/cache-v1.json.gz",
            "--assets-root portal_suite/locale_assets",
            '--workers 1',
            '--provider hymt',
        ):
            self.assertIn(argument, locale)
        self.assertIn('cache_args+=(--cache-in "$RUNNER_TEMP/portal-locale-cache/cache-v1.json.gz")', locale)
        self.assertEqual(locale.count("--cache-in"), 2)
        preflight = locale.index("--preflight-only --preflight-batches-per-locale 1")
        full = locale.index("--cache-in _neutral_site/data/i18n/cache-v1.json.gz")
        self.assertLess(preflight, full)
        self.assertIn("set -euo pipefail", locale)
        self.assertIn("--workers 1", locale[:full])
        self.assertIn('test -s _neutral_site/data/i18n/cache-v1.json.gz', locale[preflight:full])
        self.assertIn('"$RUNNER_TEMP/locale-preflight-diagnostics.json"', locale)
        self.assertIn('"$RUNNER_TEMP/locale-full-diagnostics.json"', locale)
        self.assertIn("scripts/build_portal_locales.py", locale)
        self.assertNotIn("--max-provider-cost-cny 400", locale[full:])
        self.assertNotIn("|| true", locale)
        diagnostics = self.workflow.index("Preserve translation diagnostics even on failure")
        self.assertLess(save_checkpoint, diagnostics)
        self.assertLess(diagnostics, validate_release)
        diagnostics_step = self.workflow[diagnostics:validate_release]
        self.assertIn("if: always() && steps.operation.outputs.multilingual_enabled == 'true'", diagnostics_step)
        self.assertIn("uses: ./.github/actions/resilient-diagnostic-artifact", diagnostics_step)
        for filename in ("locale-preflight-diagnostics.json", "locale-full-diagnostics*.json"):
            self.assertIn(filename, DIAGNOSTICS)
            self.assertNotIn(filename, diagnostics_step)
        self.assertIn("private_release_evidence.py pack diagnostics", self.workflow[save_checkpoint:diagnostics])
        self.assertIn('index_args=(--index-start-date "$PORTAL_MULTILINGUAL_INDEX_START_DATE")', locale)
        self.assertIn('if [ -n "$PORTAL_MULTILINGUAL_INDEX_ALLOWLIST_PATH" ]; then', locale)
        self.assertIn('PurePosixPath(value)', locale)
        self.assertIn('candidate.resolve().relative_to(Path.cwd().resolve())', locale)
        self.assertIn('not candidate.is_file() or candidate.is_symlink()', locale)
        self.assertIn(
            'git ls-files --error-unmatch -- "$PORTAL_MULTILINGUAL_INDEX_ALLOWLIST_PATH"',
            locale,
        )
        self.assertIn(
            'index_args+=(--index-allowlist "$PORTAL_MULTILINGUAL_INDEX_ALLOWLIST_PATH")',
            locale,
        )
        self.assertIn('"${index_args[@]}"', locale)

        checkpoint = self.workflow[detect_checkpoint:validate_release]
        self.assertIn("if: always() && steps.operation.outputs.multilingual_enabled == 'true'", checkpoint)
        self.assertIn('cp "_neutral_site/data/i18n/cache-v1.json.gz"', checkpoint)
        self.assertIn('echo "present=true" >> "$GITHUB_OUTPUT"', checkpoint)
        self.assertIn("uses: actions/cache/save@v4", checkpoint)
        self.assertIn("if: always() && github.event.repository.private == true && (steps.operation.outputs.publication_mode != 'catalog' || steps.core_locale_policy.outputs.rebuild_locales == 'true') && steps.locale_checkpoint.outputs.present == 'true'", checkpoint)
        self.assertIn("${{ runner.temp }}/portal-locale-cache/cache-v1.json.gz", checkpoint)
        self.assertIn(
            "key: portal-locale-cache-${{ hashFiles('scripts/build_portal_locales.py') }}-"
            "${{ github.run_id }}-${{ github.run_attempt }}",
            checkpoint,
        )

        self.assertIn("scripts/test_build_portal_locales.py", validate_source)
        self.assertIn("scripts/test_portal_locale_runtime.js", validate_source)
        self.assertIn("scripts/build_portal_locales.py", validate_source)
        self.assertIn("portal_suite/locale_assets/locale-runtime.js", validate_source)

    def test_deepl_is_only_a_build_time_secret_with_offline_validation(self) -> None:
        locale = self.workflow.split("Build Korean Japanese and Arabic static locales", 1)[1].split(
            "Detect multilingual translation checkpoint", 1)[0]
        secret = "DEEPL_API_KEY: ${{ secrets.DEEPL_API_KEY }}"
        self.assertEqual(self.workflow.count(secret), 0)
        self.assertNotIn(secret, locale)
        validation = self.workflow.split("Validate public source", 1)[1].split("Prepare masked release context", 1)[0]
        compile_step = validation.split("python3 -m py_compile", 1)[1].split("python3 -B", 1)[0]
        for script in ("deepl_locale_repair.py", "preflight_deepl_locale_repair.py"):
            self.assertIn(f"scripts/{script}", compile_step)
        for script in ("test_deepl_locale_repair.py", "test_portal_locale_deepl_fallback.py",
                       "test_preflight_deepl_locale_repair.py"):
            self.assertIn(f"python3 -B scripts/{script}", validation)
        self.assertNotIn("DEEPL_API_KEY", validation)
        self.assertIn("--workers 1", locale)

    def test_checkpointed_locales_never_reach_publication_but_keep_chinese_evidence(self) -> None:
        def step(name: str) -> str:
            return self.workflow.split(f"      - name: {name}\n", 1)[1].split("\n      - name:", 1)[0]

        candidate_condition = "steps.operation.outputs.multilingual_enabled != 'true' || steps.locale_build.outputs.ready == 'true'"
        for name in (
            "Validate complete static release", "Validate built public brand",
            "Detect meaningful public release changes", "Upload inactive static slot and immutable runtime",
            "Build public validation artifact", "Upload release validation artifact",
        ):
            with self.subTest(step=name):
                self.assertIn(candidate_condition, step(name).split("\n        run:", 1)[0])
        for name in ("Compute multilingual index policy identity", "Prepare isolated multilingual shadow worker"):
            self.assertIn("steps.locale_build.outputs.ready == 'true'", step(name).split("\n        env:", 1)[0])
        for prefix in ("steps.shadow_context.outcome == 'success'", "steps.shadow_deploy.outcome == 'success'"):
            self.assertIn(f"if: {prefix} && steps.locale_build.outputs.ready == 'true'", self.workflow)
        for job in ("shadow_review_hold", "multilingual_approval", "cutover"):
            header = self.workflow.split(f"\n  {job}:\n", 1)[1].split("\n    runs-on:", 1)[0]
            self.assertIn("needs.prepare_release.outputs.locale_ready == 'true'", header)
        cutover_header = self.workflow.split("\n  cutover:\n", 1)[1].split("\n    runs-on:", 1)[0]
        self.assertIn("needs.prepare_release.outputs.multilingual_enabled != 'true' ||", cutover_header)
        self.assertIn("locale_ready: ${{ steps.locale_build.outputs.ready }}", self.workflow)
        self.assertIn("id: locale_build", step("Build Korean Japanese and Arabic static locales"))
        self.assertIn('report.get("status") == "passed" and report.get("ready") is True', self.workflow)
        self.assertIn("not published", self.workflow)
        parity = step("Verify the protected source after building variants")
        self.assertIn("if: always()", parity)
        self.assertIn("steps.chinese_snapshot.outcome == 'success'", parity)
        self.assertIn("LOCALE_READY: ${{ steps.locale_build.outputs.ready }}", parity)
        self.assertIn("parity_args+=(--locale-build-incomplete)", parity)
        self.assertLess(parity.index('if [ "$LOCALE_READY" != "true" ]; then',
                                     parity.index('"${parity_args[@]}"')),
                        parity.index('PARITY_REPORT='))
        self.assertIn("not publishable", parity)
        self.assertIn("id: chinese_snapshot", step("Snapshot the protected source before building variants"))
        diagnostics = step("Preserve translation diagnostics even on failure")
        self.assertIn("if: always()", diagnostics)
        for filename in ("locale-full-diagnostics*.json", "chinese-parity.json", "chinese-performance.json"):
            self.assertIn(filename, DIAGNOSTICS)
            self.assertNotIn(filename, diagnostics)
        self.assertIn("diagnostic-receipt/evidence-receipt.json", diagnostics)
        self.assertLess(self.workflow.index("Verify the protected source after building variants"),
                        self.workflow.index("Preserve translation diagnostics even on failure"))
        for script in ("test_check_deepseek_balance.py", "test_run_portal_locale_backfill.py", "test_portal_locale_residual_repair.py"):
            self.assertIn(f"python3 -B scripts/{script}", step("Validate public source"))

    def test_static_release_validation_still_requires_full_locale_integrity(self) -> None:
        validate_release = self.workflow.index("Validate complete static release")
        brand_check = self.workflow.index("Validate built public brand")
        upload = self.workflow.index("Upload inactive static slot and immutable runtime")

        release_gate = self.workflow[validate_release:brand_check]
        for path in (
            '"$locale/index.html"',
            '"$locale/assets/$locale_asset"',
            '"$locale/data/course-materials.json"',
            '"sitemap-$locale.xml"',
            "data/i18n/cache-v1.json.gz",
            "data/i18n/manifest.json",
            "assets/locale.css",
            "assets/locale-runtime.js",
        ):
            self.assertIn(path, release_gate)
        for asset in (
            "app.js",
            "charts.js",
            "contact.js",
            "locale-runtime.js",
            "report-chat.js",
            "report-research-export.js",
            "site-runtime.js",
            "xlsx-export.js",
            "locale.css",
        ):
            self.assertIn(asset, release_gate)
        self.assertIn("node --check", release_gate)
        self.assertIn('locale_directions = {"ko": "ltr", "ja": "ltr", "ar": "rtl"}', release_gate)
        self.assertIn('root / f"sitemap-{locale}.xml"', release_gate)
        self.assertIn("gzip.open(cache_path", release_gate)
        self.assertIn('manifest.get("quality_gate_version") != 3', release_gate)
        self.assertIn('validate_translation_resolution(manifest, locale_directions)', release_gate)
        self.assertIn('manifest.get("html_page_count")', release_gate)
        self.assertIn('actual_html_page_count != expected_html_page_count', release_gate)
        self.assertNotIn('"data/i18n/$locale/catalog-titles.json"', release_gate)
        self.assertIn('manifest.get("required_paths")', release_gate)
        self.assertIn('manifest.get("catalog_overlays")', release_gate)
        self.assertIn('manifest.get("catalog_detail_overlays")', release_gate)
        self.assertIn('manifest.get("chart_overlays")', release_gate)
        self.assertIn('manifest.get("hot_report_overlays")', release_gate)
        self.assertIn('manifest.get("locale_data_files")', release_gate)
        self.assertIn('runtime_data_byte_limits = {', release_gate)
        self.assertIn('"preview": 512_000', release_gate)
        self.assertIn('"detail": 512_000', release_gate)
        self.assertIn('"full": 8_000_000', release_gate)
        self.assertIn('"charts": 32_000_000', release_gate)
        self.assertIn('"hot-reports": 6_000_000', release_gate)
        self.assertIn('"course-materials": 2_000_000', release_gate)
        self.assertIn('expected_size > maximum_size', release_gate)
        self.assertIn('kind.startswith("detail:")', release_gate)
        self.assertIn('register_metadata(locale, "hot-reports", metadata)', release_gate)
        self.assertIn('register_metadata(locale, "charts", metadata)', release_gate)
        self.assertIn('register_locale_data(locale, kind, metadata)', release_gate)
        self.assertIn('PurePosixPath(value)', release_gate)
        self.assertIn('relative.is_absolute()', release_gate)
        self.assertIn('any(part in {"", ".", ".."}', release_gate)
        self.assertIn('set(required_paths) != set(manifest_metadata)', release_gate)
        self.assertIn('hashlib.sha256(payload_bytes).hexdigest()', release_gate)
        self.assertIn('payload.get("locale") != locale', release_gate)
        self.assertIn('payload.get("kind") != kind', release_gate)
        self.assertIn('payload.get("item_count") != item_count', release_gate)
        self.assertIn('"assets/locale-runtime.js": 32_768', release_gate)
        self.assertIn('"assets/locale.css": 24_576', release_gate)
        self.assertIn('size <= maximum_asset_bytes', release_gate)
        self.assertIn('localized_asset.read_bytes() != expected', release_gate)
        self.assertIn('index_policy.get("index_start_date") != configured_start_date', release_gate)
        self.assertIn("maximum_files = 100_000 if multilingual else 20_000", release_gate)
        self.assertIn("maximum_bytes = 2_500_000_000 if multilingual else 1_000_000_000", release_gate)
        self.assertIn("len(files) <= maximum_files", release_gate)

        delta = self.workflow[
            self.workflow.index("Detect meaningful public release changes"):
            upload
        ]
        self.assertIn("--build-contract scripts/build_portal_locales.py", delta)
        self.assertIn("--build-contract scripts/retain_published_core_locales.py", delta)
        self.assertIn("--build-contract scripts/restore_published_chinese_source.py", delta)
        self.assertIn("--build-contract portal_suite/locale_assets/locale.css", delta)
        self.assertIn("--build-contract portal_suite/locale_assets/locale-runtime.js", delta)
        for generated_contract in (
            "_neutral_site/data/i18n/cache-v1.json.gz",
            "_neutral_site/data/i18n/manifest.json",
            "_neutral_site/sitemap-ko.xml",
            "_neutral_site/sitemap-ja.xml",
            "_neutral_site/sitemap-ar.xml",
        ):
            self.assertIn(f"--build-contract {generated_contract}", delta)
        self.assertIn("--public-root _neutral_site", delta)
        self.assertIn('if [ "$PORTAL_MULTILINGUAL_ENABLED" = "true" ]; then', delta)

    def test_multilingual_chinese_parity_gate_wraps_locale_build(self) -> None:
        validate_source = self.workflow[
            self.workflow.index("Validate public source"):
            self.workflow.index("Prepare masked release context")
        ]
        capture_manifest = self.workflow.index("Capture exact active static manifest")
        base_build = self.workflow.index("Build private static release")
        snapshot = self.workflow.index("Snapshot the protected source before building variants")
        locale_build = self.workflow.index("Build Korean Japanese and Arabic static locales")
        save_checkpoint = self.workflow.index("Save multilingual translation checkpoint")
        parity = self.workflow.index("Verify the protected source after building variants")
        validate_release = self.workflow.index("Validate complete static release")

        self.assertLess(capture_manifest, base_build)
        self.assertLess(base_build, snapshot)
        self.assertLess(snapshot, locale_build)
        self.assertLess(locale_build, save_checkpoint)
        self.assertLess(save_checkpoint, parity)
        self.assertLess(parity, validate_release)

        active_manifest_step = self.workflow[capture_manifest:base_build]
        self.assertIn('manifest["files"].get("assets/app.js")', active_manifest_step)
        self.assertIn('slot_prefix(state["slot"]) + "assets/app.js"', active_manifest_step)
        self.assertIn('runner / "previous-active-app.js"', active_manifest_step)

        snapshot_step = self.workflow[snapshot:locale_build]
        self.assertIn("if: steps.operation.outputs.multilingual_enabled == 'true'", snapshot_step)
        self.assertIn('if [ "$MULTILINGUAL_LIVE" != "true" ]; then', snapshot_step)
        self.assertIn('--active-manifest "$RUNNER_TEMP/previous-slot-manifest.json"', snapshot_step)
        self.assertIn("verify_portal_chinese_parity.py snapshot", snapshot_step)
        self.assertIn('--output "$RUNNER_TEMP/chinese-before-locales.json"', snapshot_step)
        self.assertIn("scripts/check_portal_app_budget.py", snapshot_step)
        self.assertIn('--candidate _neutral_site/assets/app.js', snapshot_step)
        self.assertIn('--active "$RUNNER_TEMP/previous-active-app.js"', snapshot_step)
        self.assertIn('--output "$RUNNER_TEMP/chinese-performance.json"', snapshot_step)

        parity_step = self.workflow[parity:validate_release]
        self.assertIn("id: chinese_parity", parity_step)
        self.assertIn("verify_portal_chinese_parity.py verify", parity_step)
        self.assertIn('--snapshot "$RUNNER_TEMP/chinese-before-locales.json"', parity_step)
        self.assertIn('--output "$RUNNER_TEMP/chinese-parity.json"', parity_step)
        self.assertIn('print(f"sha256={hashlib.sha256(report.read_bytes()).hexdigest()}")', parity_step)

        self.assertIn("scripts/test_verify_portal_chinese_parity.py", validate_source)
        self.assertIn("scripts/test_audit_portal_shadow_preview.py", validate_source)
        self.assertIn("chinese_parity_sha256: ${{ steps.chinese_parity.outputs.sha256 }}", self.workflow)
        self.assertIn("PORTAL_MULTILINGUAL_APPROVED_CHINESE_PARITY_SHA256", self.workflow)
        self.assertIn('_release_validation/candidate/chinese-performance.json', self.workflow)

    def test_app_budget_is_checked_before_refresh_and_after_materialization(self):
        source = self.workflow.index("Validate public source")
        materialize = self.workflow.index("Materialize private deployment profile")
        budget = self.workflow.index("Validate materialized app loading budget before refresh")
        refresh = self.workflow.index("Refresh report catalog with additive PDF sync")
        self.assertLess(source, materialize)
        self.assertLess(materialize, budget)
        self.assertLess(budget, refresh)
        self.assertIn("check_portal_app_budget.py --candidate portal_suite/site_src/assets/app.js",
                      self.workflow[source:materialize])
        self.assertIn("scripts/test_check_portal_app_budget.py", self.workflow[source:materialize])
        self.assertIn("chinese-source-performance.json", self.workflow[budget:refresh])

    def test_multilingual_candidate_is_exactly_accepted_without_rollback_assumption(self) -> None:
        artifact = self.workflow[
            self.workflow.index("Build public validation artifact"):
            self.workflow.index("Upload release validation artifact")
        ]
        self.assertIn(
            "PORTAL_MULTILINGUAL_ENABLED: ${{ steps.operation.outputs.multilingual_enabled }}",
            artifact,
        )
        self.assertIn('if [ "$PORTAL_MULTILINGUAL_ENABLED" = "true" ]; then', artifact)
        for candidate in (
            '"_release_validation/candidate/$locale/index.html"',
            '"_release_validation/candidate/sitemap-$locale.xml"',
            "_release_validation/candidate/data/i18n/manifest.json",
        ):
            self.assertIn(candidate, artifact)

        cutover_start = self.workflow.index("  cutover:\n")
        cutover_steps = self.workflow.index("    steps:\n", cutover_start)
        cutover_env = self.workflow[cutover_start:cutover_steps]
        self.assertIn(
            "PORTAL_MULTILINGUAL_ENABLED: ${{ needs.prepare_release.outputs.multilingual_enabled }}",
            cutover_env,
        )
        self.assertIn("needs.prepare_release.outputs.changed == 'true'", cutover_env)
        self.assertIn("needs.prepare_release.outputs.operation != 'locale-shadow'", cutover_env)

        acceptance = self.workflow[
            self.workflow.index("Accept prepared release through the live edge"):
            self.workflow.index("Roll back failed release or completed rehearsal")
        ]
        self.assertIn('if [ "$PORTAL_MULTILINGUAL_ENABLED" = "true" ]; then', acceptance)
        for live_path in (
            '"$origin/$locale/"',
            '"$origin/sitemap-$locale.xml"',
            '"$origin/data/i18n/manifest.json"',
        ):
            self.assertIn(live_path, acceptance)
        for candidate in (
            '"_release_validation/candidate/$locale/index.html"',
            '"_release_validation/candidate/sitemap-$locale.xml"',
            "_release_validation/candidate/data/i18n/manifest.json",
        ):
            self.assertIn(candidate, acceptance)
        self.assertIn("--dump-header", acceptance)
        self.assertIn('if values != [locale]:', acceptance)
        self.assertIn('expected_direction = "rtl" if locale == "ar" else "ltr"', acceptance)
        self.assertIn('relative = parsed.path[len(prefix):].strip("/")', acceptance)
        self.assertIn('if "/" in relative:', acceptance)
        self.assertIn('sorted(set(candidates))[0]', acceptance)
        self.assertIn("--write-out-http-code", acceptance)
        self.assertIn('test "$deep_status" = "200"', acceptance)
        self.assertIn('parser.canonicals != [deep_url]', acceptance)
        self.assertIn('parser.meta.get("og:url") != [deep_url]', acceptance)
        self.assertIn('set(parser.alternates) != set(expected_alternates)', acceptance)
        self.assertIn('Deep locale page has invalid JSON-LD', acceptance)
        self.assertIn('Deep locale page has no JSON-LD', acceptance)
        self.assertIn('has_locale_language(document)', acceptance)

        rollback = self.workflow[
            self.workflow.index("Verify exact previous release after rollback"):
            self.workflow.index("Enforce transactional outcome")
        ]
        self.assertIn(
            'cmp _release_validation/previous/edge-state.json "$RUNNER_TEMP/rollback-edge-state.json"',
            rollback,
        )
        self.assertIn(
            'cmp "$RUNNER_TEMP/live-catalog-before.json" "$RUNNER_TEMP/rollback-public-catalog.json"',
            rollback,
        )
        self.assertNotIn('"$origin/$locale/"', rollback)
        self.assertNotIn('"$origin/sitemap-$locale.xml"', rollback)
        self.assertNotIn("public-locale-manifest", rollback)

    def test_multilingual_shadow_is_isolated_reviewable_and_removed(self) -> None:
        upload = self.workflow.index("Upload inactive static slot and immutable runtime")
        prepare = self.workflow.index("Prepare isolated multilingual shadow worker")
        deploy = self.workflow.index("Deploy isolated multilingual shadow worker")
        verify = self.workflow.index("Verify isolated multilingual shadow worker")
        artifact = self.workflow.index("Build public validation artifact")
        hold = self.workflow.index("  shadow_review_hold:\n")
        approval = self.workflow.index("  multilingual_approval:\n")
        cleanup = self.workflow.index("  cleanup_multilingual_shadow:\n")
        self.assertLess(upload, prepare)
        self.assertLess(prepare, deploy)
        self.assertLess(deploy, verify)
        self.assertLess(verify, artifact)
        self.assertLess(artifact, hold)
        self.assertLess(hold, approval)
        self.assertGreater(cleanup, self.workflow.index("  cutover:\n"))

        shadow = self.workflow[prepare:artifact]
        self.assertIn("portal-locale-shadow-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}", shadow)
        self.assertIn("workers_dev = true", shadow)
        self.assertIn("preview_urls = false", shadow)
        self.assertIn('CANONICAL_HOST = ""', shadow)
        self.assertIn('--public-origin "$LIVE_ORIGIN"', shadow)
        self.assertIn('SHADOW_MODE = "true"', shadow)
        self.assertIn('service = "portal-suite-worker"', shadow)
        self.assertIn("steps.operation.outputs.operation == 'locale-shadow'", shadow)
        self.assertIn("steps.operation.outputs.multilingual_live != 'true'", shadow)
        self.assertIn("uses: cloudflare/wrangler-action@v4", shadow)
        self.assertIn("workingDirectory: .neutral_edge_shadow", shadow)
        self.assertIn("command: deploy", shadow)
        self.assertNotIn("versions deploy", shadow)
        self.assertIn('test -s "$RUNNER_TEMP/shadow-samples.json"', shadow)
        self.assertIn("audit_portal_shadow_preview.py plan", self.workflow[:prepare])
        self.assertIn("audit_portal_shadow_preview.py audit", shadow)

        artifact_section = self.workflow[artifact:self.workflow.index("Upload release validation artifact")]
        for name in (
            "chinese-parity.json",
            "shadow-preview.json",
            "shadow-samples.json",
            "shadow-http-audit.json",
            "assets/locale.css",
            "assets/locale-runtime.js",
        ):
            self.assertIn(name, artifact_section)

        hold_section = self.workflow[hold:approval]
        self.assertIn("name: portal-multilingual-shadow-review", hold_section)
        self.assertIn("needs.prepare_release.outputs.operation == 'locale-shadow'", hold_section)
        self.assertIn("Download exact shadow review artifact", hold_section)
        self.assertIn("Confirm reviewed shadow identity", hold_section)
        self.assertIn("shadow-http-audit.json", hold_section)

        cleanup_section = self.workflow[cleanup:]
        self.assertIn(
            "needs: [prepare_release, shadow_review_hold, multilingual_approval, cutover]",
            cleanup_section,
        )
        self.assertIn('test "$SHADOW_WORKER_NAME" = "$expected"', cleanup_section)
        self.assertIn("/workers/scripts/$SHADOW_WORKER_NAME", cleanup_section)
        self.assertIn('payload.get("success") is not True', cleanup_section)

    def test_multilingual_cutover_is_bound_to_the_reviewed_candidate_identity(self) -> None:
        policy_start = self.workflow.index("Compute multilingual index policy identity")
        compare_start = self.workflow.index("Detect meaningful public release changes")
        upload_start = self.workflow.index("Upload inactive static slot and immutable runtime")
        review_start = self.workflow.index("Publish multilingual review identity")
        artifact_start = self.workflow.index("Build public validation artifact")
        artifact_upload = self.workflow.index("Upload release validation artifact")
        approval_job = self.workflow.index("  multilingual_approval:\n")
        cutover_job = self.workflow.index("  cutover:\n")
        self.assertLess(policy_start, compare_start)
        self.assertLess(compare_start, upload_start)
        self.assertLess(upload_start, review_start)
        self.assertLess(review_start, artifact_start)
        self.assertLess(artifact_start, artifact_upload)
        self.assertLess(artifact_upload, approval_job)
        self.assertLess(approval_job, cutover_job)

        policy = self.workflow[policy_start:compare_start]
        self.assertIn("id: locale_policy", policy)
        self.assertIn('manifest.get("index_policy")', policy)
        self.assertIn('hashlib.sha256(allowlist_bytes).hexdigest()', policy)
        self.assertIn('sort_keys=True', policy)
        self.assertIn('index_policy_sha256={digest}', policy)

        review = self.workflow[review_start:artifact_start]
        self.assertNotIn("PORTAL_MULTILINGUAL_APPROVED_", review)
        self.assertIn(
            "CANDIDATE_COMMIT_SHA: ${{ steps.operation.outputs.commit_sha }}",
            review,
        )
        self.assertIn(
            "CANDIDATE_STATIC_TREE: ${{ steps.static_upload.outputs.tree_sha256 }}",
            review,
        )
        self.assertIn(
            "CANDIDATE_INDEX_POLICY_SHA256: ${{ steps.locale_policy.outputs.index_policy_sha256 }}",
            review,
        )
        self.assertNotIn('if approved != actual:', review)
        self.assertIn("GITHUB_STEP_SUMMARY", review)
        self.assertIn("Static tree SHA-256", review)
        self.assertIn("Index policy SHA-256", review)

        artifact = self.workflow[
            artifact_start:
            self.workflow.index("Upload release validation artifact")
        ]
        self.assertIn("multilingual-review-identity.json", artifact)
        artifact_upload_step = self.workflow[artifact_upload:approval_job]
        self.assertIn("retention-days: 7", artifact_upload_step)

        # Inspect only the protected approval job, not adjacent jobs that may
        # execute reviewed main code to submit a delegated daily review.
        approval = re.search(r'^  multilingual_approval:\n(.*?)(?=^  [a-z_]+:\n|\Z)',
                             self.workflow, re.M | re.S)[1]
        self.assertIn("needs: prepare_release", approval)
        self.assertIn("needs.prepare_release.outputs.operation != 'locale-shadow'", approval)
        self.assertIn("needs.prepare_release.outputs.multilingual_enabled == 'true'", approval)
        self.assertIn("needs.prepare_release.outputs.multilingual_live != 'true'", approval)
        self.assertIn("name: portal-multilingual-production", approval)
        self.assertIn("Download exact multilingual candidate identity", approval)
        self.assertIn("Approve exact same-run multilingual candidate", approval)
        self.assertNotIn("actions/checkout", approval)
        self.assertNotIn("build_portal_locales.py", approval)
        self.assertIn(
            "CANDIDATE_COMMIT_SHA: ${{ needs.prepare_release.outputs.candidate_commit }}",
            approval,
        )
        self.assertIn(
            "CANDIDATE_STATIC_TREE: ${{ needs.prepare_release.outputs.static_tree }}",
            approval,
        )
        self.assertIn(
            "CANDIDATE_INDEX_POLICY_SHA256: "
            "${{ needs.prepare_release.outputs.multilingual_index_policy_sha256 }}",
            approval,
        )
        for environment_variable in (
            "PORTAL_MULTILINGUAL_APPROVED_COMMIT_SHA",
            "PORTAL_MULTILINGUAL_APPROVED_STATIC_TREE",
            "PORTAL_MULTILINGUAL_APPROVED_INDEX_POLICY_SHA256",
        ):
            self.assertIn(f"vars.{environment_variable}", approval)
        self.assertIn("vars.PORTAL_MULTILINGUAL_ACTIVATION_APPROVED", approval)
        self.assertIn('if os.environ["PORTAL_MULTILINGUAL_ACTIVATION_APPROVED"] != "true":', approval)
        self.assertIn('artifact_identity != actual', approval)
        self.assertIn('if approved != actual:', approval)
        self.assertIn("Multilingual environment identity mismatch", approval)

        cutover_header = self.workflow[
            cutover_job:
            self.workflow.index("    steps:\n", cutover_job)
        ]
        self.assertIn(
            "needs: [prepare_release, multilingual_approval, extended_locales_approval, english_approval, extended_daily_review, english_daily_review]",
            cutover_header,
        )
        self.assertIn("always()", cutover_header)
        self.assertIn("needs.prepare_release.result == 'success'", cutover_header)
        self.assertIn("needs.multilingual_approval.result == 'success'", cutover_header)
        self.assertIn("needs.prepare_release.outputs.multilingual_enabled != 'true'", cutover_header)
        self.assertIn("needs.prepare_release.outputs.multilingual_live == 'true'", cutover_header)
        self.assertNotIn("gh variable set", self.workflow)
        self.assertNotIn("PORTAL_MULTILINGUAL_LIVE_CONFIGURED=true", self.workflow)

    def test_multilingual_live_truth_table_preserves_noop_and_skipped_dependencies(self) -> None:
        def automatic_prepare_allowed(
            *, schedule_enabled: bool = True, multilingual: bool = False,
            live: bool = False,
        ) -> bool:
            return schedule_enabled and (not multilingual or live)

        def approval_required(
            *, prepare_result: str = "success", changed: bool = True,
            operation: str = "migrate", multilingual: bool = True, live: bool = False,
        ) -> bool:
            return (
                prepare_result == "success"
                and changed
                and operation != "locale-shadow"
                and multilingual
                and not live
            )

        def cutover_allowed(
            *, prepare_result: str = "success", changed: bool = True,
            operation: str = "migrate", multilingual: bool = True, live: bool = False,
            approval_result: str = "skipped",
        ) -> bool:
            return (
                prepare_result == "success"
                and changed
                and operation != "locale-shadow"
                and (
                    not multilingual
                    or live
                    or approval_result == "success"
                )
            )

        self.assertTrue(automatic_prepare_allowed(multilingual=False, live=False))
        self.assertTrue(automatic_prepare_allowed(multilingual=True, live=True))
        self.assertFalse(automatic_prepare_allowed(multilingual=True, live=False))
        self.assertFalse(automatic_prepare_allowed(schedule_enabled=False, multilingual=False))
        self.assertTrue(approval_required())
        self.assertFalse(approval_required(live=True))
        self.assertFalse(approval_required(multilingual=False))
        self.assertFalse(approval_required(operation="locale-shadow"))
        self.assertTrue(cutover_allowed(approval_result="success"))
        self.assertFalse(cutover_allowed(approval_result="skipped"))
        self.assertFalse(cutover_allowed(approval_result="failure"))
        self.assertTrue(cutover_allowed(live=True, approval_result="skipped"))
        self.assertTrue(cutover_allowed(multilingual=False, approval_result="skipped"))
        self.assertFalse(cutover_allowed(operation="locale-shadow", live=True))
        self.assertFalse(cutover_allowed(changed=False, live=True))
        self.assertFalse(cutover_allowed(prepare_result="failure", live=True))

    def test_transaction_has_exact_state_and_operation_aware_rollback(self) -> None:
        self.assertIn("previous-edge-state.json", self.workflow)
        self.assertIn("previous_release", self.workflow)
        self.assertIn("previous_tree", self.workflow)
        self.assertIn("Prove live release is unchanged before cutover", self.workflow)
        self.assertIn("cmp _release_validation/previous/edge-state.json", self.workflow)
        self.assertIn("Capture exact edge rollback target", self.workflow)
        self.assertIn("steps.release_acceptance.outcome != 'success'", self.workflow)
        self.assertIn(
            "needs.prepare_release.outputs.extended_ready == 'true' && steps.extended_acceptance.outcome != 'success'",
            self.workflow,
        )
        self.assertIn("needs.prepare_release.outputs.operation == 'rehearse'", self.workflow)
        self.assertIn("rollback ${{ env.EDGE_PREVIOUS_VERSION_ID }}", self.workflow)
        self.assertIn("--expect-version \"$EDGE_PREVIOUS_VERSION_ID\"", self.workflow)
        self.assertIn("Verify exact previous release after rollback", self.workflow)
        self.assertIn("Enforce transactional outcome", self.workflow)

        previous_state = self.workflow[
            self.workflow.index("Capture exact previous state and public discovery"):
            self.workflow.index("Capture active release semantics")
        ]
        self.assertEqual(previous_state.count("python3 - <<'PY'"), 1)

    def test_semantic_manifest_prevents_unchanged_automatic_cutovers(self) -> None:
        compare = self.workflow.index("Detect meaningful public release changes")
        upload = self.workflow.index("Upload inactive static slot and immutable runtime")
        deploy = self.workflow.index("Deploy prepared neutral edge release")
        self.assertLess(compare, upload)
        self.assertLess(upload, deploy)
        self.assertIn("previous-release-semantics.json", self.workflow)
        self.assertIn('PYTHONPATH=scripts PREVIOUS_MANIFEST="$output" python3', self.workflow)
        self.assertIn("--write-current-manifest _neutral_site/data/release-semantics.json", self.workflow)
        for component in (
            "--current-catalog",
            "--current-search-index",
            "--current-chart-search-index",
            "--current-password-rules",
            "--current-runtime-config",
            "--blog-archive-root",
            "--site-source-root",
            "--public-root",
        ):
            self.assertIn(component, self.workflow)
        self.assertIn('if [ "$GITHUB_EVENT_NAME" = "workflow_dispatch" ]', self.workflow)
        self.assertEqual(self.workflow.count("--force"), 1)
        self.assertIn("if: steps.release_delta.outputs.changed == 'true'", self.workflow)
        cutover_header = self.workflow[
            self.workflow.index("  cutover:\n"):
            self.workflow.index("    steps:\n", self.workflow.index("  cutover:\n"))
        ]
        self.assertIn("needs.prepare_release.outputs.changed == 'true'", cutover_header)
        self.assertIn("needs.prepare_release.outputs.operation != 'locale-shadow'", cutover_header)
        self.assertIn("release-semantics-after.json", self.workflow)

    def test_unchanged_preparation_keeps_baseline_validation_without_full_route_probes(self) -> None:
        preparation = self.workflow.split("\n  shadow_review_hold:\n", 1)[0]
        self.assertNotIn("scripts/edge_route_cutover.py verify", preparation)
        baseline = preparation.split("Capture exact previous state and public discovery", 1)[1].split(
            "Capture active release semantics", 1)[0]
        for path in ("/.well-known/edge-state", "/data/catalog.json", "/sitemap-baidu.xml"):
            self.assertIn(f'"$origin{path}"', baseline)
        for failure in (
            "Previous Edge state is invalid",
            "Previous public catalog is empty or invalid",
            "Previous public sitemap is empty or invalid",
        ):
            self.assertIn(f'raise SystemExit("{failure}")', baseline)
        cutover_header = self.workflow.split("\n  cutover:\n", 1)[1].split("    steps:\n", 1)[0]
        self.assertIn("needs.prepare_release.outputs.changed == 'true'", cutover_header)
        for name in ("Build public validation artifact", "Upload release validation artifact"):
            step = preparation.split(f"      - name: {name}\n", 1)[1].split("      - name:", 1)[0]
            self.assertIn("steps.release_delta.outputs.changed == 'true'", step)
        self.assertIn('install -m 0600 "$RUNNER_TEMP/previous-edge-state.json"', preparation)
        self.assertIn('sha256sum < "$RUNNER_TEMP/previous-public-catalog.json"', preparation)

    def test_reduced_preflight_preserves_full_post_cutover_and_rollback_acceptance(self) -> None:
        preflight = self.workflow.split("Prove live release is unchanged before cutover", 1)[1].split(
            "Require live search support for language variants", 1)[0]
        self.assertIn('EDGE_VERIFY_CONSECUTIVE: "1"', preflight)
        self.assertIn("cmp _release_validation/previous/edge-state.json", preflight)
        self.assertIn("cmp _release_validation/previous/catalog.sha256", preflight)
        acceptance = self.workflow.split("Accept prepared release through the live edge", 1)[1].split(
            "Roll back failed release or completed rehearsal", 1)[0]
        rollback = self.workflow.split("Verify exact previous release after rollback", 1)[1].split(
            "Enforce transactional outcome", 1)[0]
        for step in (acceptance, rollback):
            self.assertIn('EDGE_VERIFY_CONSECUTIVE: "3"', step)
            self.assertIn('EDGE_VERIFY_ATTEMPTS: "6"', step)
            self.assertIn("scripts/edge_route_cutover.py verify", step)
            self.assertIn("api/health?runtime-data=1", step)
            self.assertIn("scripts/check_public_brand.py", step)
        self.assertIn("scripts/verify_portal_locale_routes.py", acceptance)
        self.assertIn('runtime.get("catalog_versioned") is not True', acceptance)
        self.assertIn('runtime.get("rules_versioned") is not True', acceptance)

    def test_locale_acceptance_contract_runs_before_upload_and_deployment(self) -> None:
        local_gate = self.workflow.index("Validate locale application routes before upload")
        upload = self.workflow.index("Upload inactive static slot and immutable runtime")
        remote_gate = self.workflow.index("Verify committed candidate immediately before cutover")
        self.assertIn('timeout-minutes: 45', self.workflow[remote_gate:].split('      - name:', 1)[0])
        deployment = self.workflow.index("      - name: Deploy prepared neutral edge release")
        self.assertLess(local_gate, upload)
        self.assertLess(remote_gate, deployment)
        local = self.workflow[local_gate:self.workflow.index("Validate built public brand", local_gate)]
        self.assertIn("scripts/verify_portal_locale_routes.py", local)
        self.assertIn('--local-root _neutral_site --origin "$LIVE_ORIGIN"', local)
        remote = self.workflow[remote_gate:deployment]
        self.assertIn('locale_args+=(--locale-origin "$LIVE_ORIGIN")', remote)
        self.assertIn('"${locale_args[@]}"', remote)
        complete = self.workflow[self.workflow.index("Validate complete static release"):local_gate]
        self.assertIn('load_locale_manifest(root / "data/i18n/manifest.json")', complete)

    def test_public_brand_gate_covers_build_publish_and_live_acceptance(self) -> None:
        build = self.workflow.index("Build private static release")
        brand_check = self.workflow.index("Validate built public brand")
        compare = self.workflow.index("Detect meaningful public release changes")
        upload = self.workflow.index("Upload inactive static slot and immutable runtime")
        self.assertLess(build, brand_check)
        self.assertLess(brand_check, compare)
        self.assertLess(compare, upload)
        self.assertIn("python3 -B scripts/test_check_public_brand.py", self.workflow)
        self.assertIn("python3 -B scripts/test_render_private_config.py", self.workflow)
        self.assertIn("python3 -B scripts/check_public_brand.py _neutral_site", self.workflow)

        acceptance = self.workflow[
            self.workflow.index("Accept prepared release through the live edge"):
            self.workflow.index("Roll back failed release or completed rehearsal")
        ]
        rollback = self.workflow[
            self.workflow.index("Verify exact previous release after rollback"):
            self.workflow.index("Enforce transactional outcome")
        ]
        for section, directory in (
            (acceptance, "public-brand-after"),
            (rollback, "public-brand-rollback"),
        ):
            self.assertIn(directory, section)
            self.assertIn('"$origin/"', section)
            for path in ("assets/app.js", "assets/app-mark.svg", "doc.html", "report.html"):
                self.assertIn(f'"$origin/{path}"', section)
            self.assertIn("python3 -B scripts/check_public_brand.py", section)

    def test_member_contact_card_is_rebuilt_privately_and_changes_release_semantics(self) -> None:
        install = self.workflow.index("Install refresh dependencies")
        validate = self.workflow.index("Validate public source")
        materialize = self.workflow[
            self.workflow.index("Materialize private deployment profile"):
            self.workflow.index("Refresh report catalog with additive PDF sync")
        ]
        build = self.workflow[
            self.workflow.index("Build private static release"):
            self.workflow.index("Validate built public brand")
        ]
        delta = self.workflow[
            self.workflow.index("Detect meaningful public release changes"):
            self.workflow.index("Upload inactive static slot and immutable runtime")
        ]
        upload = self.workflow[
            self.workflow.index("Upload inactive static slot and immutable runtime"):
            self.workflow.index("Build public validation artifact")
        ]

        self.assertLess(install, validate)
        for dependency in (
            '"Pillow>=10.1,<12"',
            '"qrcode>=8,<9"',
            '"zxing-cpp>=2.3,<4"',
        ):
            self.assertIn(dependency, self.workflow)
        self.assertIn("scripts/build_member_contact_card.py", self.workflow)
        self.assertIn("scripts/test_build_member_contact_card.py", self.workflow)
        self.assertIn('member_contact_card="$RUNNER_TEMP/member-contact-card.jpg"', materialize)
        self.assertIn('--source "$legacy_contact_card"', materialize)
        self.assertIn('--output "$member_contact_card"', materialize)
        self.assertIn("--forbid-profile-private-for admin-a", materialize)
        self.assertIn(
            "--forbid-profile-private-for admin-a@users.portal.example.invalid",
            materialize,
        )
        self.assertIn('rm -f "$legacy_contact_card"', materialize)
        self.assertIn('test ! -e "$legacy_contact_card"', materialize)
        self.assertIn("test ! -e _neutral_site/assets/contact-card.jpg", build)
        self.assertIn("--build-contract scripts/build_member_contact_card.py", delta)
        self.assertIn('--build-contract "$RUNNER_TEMP/member-contact-card.jpg"', delta)
        self.assertIn('--member-contact-card "$RUNNER_TEMP/member-contact-card.jpg"', upload)
        self.assertIn(
            "NEUTRAL_OPERATION: ${{ steps.operation.outputs.operation }}",
            upload,
        )
        self.assertIn('if [ "$NEUTRAL_OPERATION" = "locale-shadow" ]; then', upload)
        self.assertIn("private_asset_args+=(--skip-shared-private-assets)", upload)
        self.assertIn('"${private_asset_args[@]}"', upload)

        artifact = self.workflow[
            self.workflow.index("Build public validation artifact"):
            self.workflow.index("Upload release validation artifact")
        ]
        self.assertNotIn("member-contact-card.jpg", artifact)

    def test_cutover_proves_portal_runtime_and_canonical_routes(self) -> None:
        cutover = self.workflow[self.workflow.index("  cutover:\n"):]
        route_context = cutover.index("Prepare masked live route context")
        route_verify = cutover.index("Prove live release is unchanged before cutover")
        capability_gate = cutover.index("Require live search support for language variants")
        edge_prepare = cutover.index("Prepare neutral edge runtime")
        self.assertLess(route_context, route_verify)
        self.assertLess(route_verify, capability_gate)
        self.assertLess(capability_gate, edge_prepare)
        self.assertIn("printf 'SITE_HOST=%s\\n'", cutover)
        self.assertIn("printf 'EDGE_ALIAS_HOSTS=%s\\n'", cutover)
        self.assertIn("printf 'LIVE_ORIGIN=%s\\n'", cutover)
        self.assertIn("python3 -B scripts/edge_route_cutover.py verify", cutover)
        self.assertGreaterEqual(cutover.count("api/health?runtime-data=1"), 2)
        self.assertIn('runtime.get("release_id") != os.environ["STATIC_RELEASE"]', cutover)
        self.assertIn('runtime.get("catalog_versioned") is not True', cutover)
        self.assertIn('runtime.get("rules_versioned") is not True', cutover)
        self.assertIn('runtime.get("release_id") != os.environ["PREVIOUS_STATIC_RELEASE"]', cutover)
        capability = cutover[capability_gate:edge_prepare]
        self.assertIn(
            "if: needs.prepare_release.outputs.multilingual_enabled == 'true'",
            capability,
        )
        self.assertIn('"$LIVE_ORIGIN/api/health"', capability)
        self.assertIn('capabilities.get("hot_report_locale_ids_v1") is not True', capability)

    def test_live_deep_url_python_to_shell_handoff_survives_errexit(self) -> None:
        acceptance = self.workflow.split("Accept prepared release through the live edge", 1)[1].split(
            "Roll back failed release or completed rehearsal", 1)[0]
        selection = acceptance.split('DEEP_URL_FILE="$RUNNER_TEMP/public-$locale-deep-url.txt"', 1)[1]
        selection = textwrap.dedent(selection.split("python3 - <<'PY'\n", 1)[1].split("\n          PY", 1)[0])
        read_line = next(line.strip() for line in acceptance.splitlines() if "IFS= read -r deep_url" in line)
        with tempfile.TemporaryDirectory() as temporary:
            for locale in ("ko", "ja", "ar"):
                with self.subTest(locale=locale):
                    sitemap = Path(temporary) / f"sitemap-{locale}.xml"
                    expected = f"https://portal.example.invalid/{locale}/blog/ready.html"
                    sitemap.write_text(
                        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                        f'<url><loc>https://portal.example.invalid/{locale}/</loc></url>'
                        f'<url><loc>{expected}</loc></url></urlset>', encoding="utf-8",
                    )
                    destination = Path(temporary) / f"public-{locale}-deep-url.txt"
                    selected = subprocess.run(
                        [sys.executable, "-B", "-c", selection],
                        env={"LOCALE": locale, "SITE_ORIGIN": "https://portal.example.invalid",
                             "LOCALE_SITEMAP": str(sitemap), "DEEP_URL_FILE": str(destination)},
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(selected.returncode, 0, selected.stdout + selected.stderr)
                    # Execute the workflow's actual read command under its exact
                    # strict-shell mode. An unterminated final line exits 1 and
                    # would trigger rollback before the live deep-page check.
                    result = subprocess.run(
                        ["/bin/bash", "-c", 'set -euo pipefail\n' + read_line + '\nprintf "%s" "$deep_url"'],
                        env={"RUNNER_TEMP": temporary, "locale": locale},
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(result.stdout, expected)

    def test_destructive_and_nontransactional_tail_actions_are_absent(self) -> None:
        self.assertIn('CATALOG_PDF_CLEANUP_ENABLED: "false"', self.workflow)
        for forbidden in (
            "--enable-pdf-cleanup",
            "api/hot-reports",
            "build_report_chat_index.py",
            "build_report_research_index.py",
            "submit_portal_indexnow.py",
            "commit_output_dir.sh",
            "Prune obsolete legacy static releases",
            "edge_route_cutover.py migrate",
            "edge_route_cutover.py rollback",
            "cache_purge",
        ):
            self.assertNotIn(forbidden, self.workflow)

    def test_static_edge_production_mutators_share_one_non_cancelling_lock(self) -> None:
        workflows = (
            WORKFLOW,
            ROOT / ".github/workflows/manual-edge-canonical-redirect-hotfix.yml",
            ROOT / ".github/workflows/manual-cloudflare-url-cache-purge.yml",
        )
        for path in workflows:
            body = path.read_text(encoding="utf-8")
            if path == WORKFLOW:
                # ReleaseAdmissionTests evaluates the full trigger matrix; only
                # admitted release candidates share the production lock.
                concurrency = body.split('\nconcurrency:\n', 1)[1].split('\njobs:', 1)[0]
                self.assertIn("&& 'portal-production-release' ||", concurrency)
            else:
                self.assertIn("group: portal-production-release", body, path.name)
            self.assertIn("cancel-in-progress: false", body, path.name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
