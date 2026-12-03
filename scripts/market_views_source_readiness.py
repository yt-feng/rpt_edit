"""Offline verification of native PDF and exact legacy Daily source producers.

Inputs are captured GitHub run metadata and one complete `filter=latest` jobs
inventory. This module performs no network requests and reads no source contents.
"""
from __future__ import annotations

import re
import time
from github_latest_jobs import IncompleteJobs, MAX_JOBS
from market_views_publication import OCR_CACHE_RECOVERY_WORKFLOW

SOURCE_GATES = {
    '.github/workflows/market-views-legacy-recovery.yml': (
        'recover',
        ('Authenticate and materialize all exact legacy Market Views sources',
         'Archive complete legacy sources in private R2',
         'Verify the archived complete legacy source handoff'),
    ),
    '.github/workflows/market-views-native-recovery.yml': (
        'recover',
        ('Extract and verify the complete original source batch',
         'Archive verified native sources in private R2',
         'Audit complete cloud OCR numeric evidence'),
    ),
    '.github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml': (
        'recover-market-sources',
        ('Extract and verify every original report for Market Views',
         'Audit complete cloud OCR backup evidence',
         'Save complete native sources to private R2'),
    ),
}

# A Daily run can produce different handoffs. A successful native/OCR step
# cannot stand in for a failed MinerU recovery (or the other way around).
SOURCE_KIND_GATES = {
    (workflow, 'legacy-daily' if 'legacy-recovery' in workflow else 'native-pdf'): gate
    for workflow, gate in SOURCE_GATES.items()
}
SOURCE_KIND_GATES.update({
    ('.github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml', 'ocr-pages'): (
        'recover-ocr-page-sources',
        ('Restore and verify complete Daily original OCR pages from cache only',
         'Archive and verify complete Daily OCR page sources in private R2'),
    ),
    (OCR_CACHE_RECOVERY_WORKFLOW, 'ocr-pages'): (
        'recover',
        ('Restore and verify complete original OCR pages from cache only',
         'Archive and verify recovered original OCR pages in private R2'),
    ),
    (OCR_CACHE_RECOVERY_WORKFLOW, 'ocr-synthesis'): (
        'recover',
        ('Restore and verify complete OCR sources from cache only',
         'Archive and verify recovered OCR sources in private R2'),
    ),
    ('.github/workflows/market-views-mineru-recovery.yml', 'mineru-recovery'): (
        'recover',
        ('Recover complete source-only MinerU batch with durable lineage',
         'Archive complete verified sources in private R2'),
    ),
    ('.github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml', 'mineru-recovery'): (
        'recover-market-sources',
        ('Recover existing MinerU tasks for daily Market Views',
         'Save complete recovered MinerU sources to private R2'),
    ),
    ('.github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml', 'ocr-synthesis'): (
        'recover-market-sources',
        ('Build complete OCR summaries and charts for Market Views',
         'Save complete OCR synthesis to private R2'),
    ),
})


class SourceReadinessError(ValueError):
    """Fixed error categories avoid reflecting untrusted job/step metadata."""


def _require(condition, category):
    if not condition:
        raise SourceReadinessError(category)


def require_daily_page_fallback(jobs, run_id, sha):
    """Independent REST evidence complements the producer's outcome gate.

    A continue-on-error MinerU step may have a successful REST conclusion. The
    checked workflow uses its actual outcome; REST must still prove it ran and
    that no full article source was archived before pages fallback. A partial
    Market Views edition needs its own successful, receipt-verified branch.
    """
    matches = [job for job in jobs if job.get('name') == 'recover-market-sources']
    _require(len(matches) == 1, 'daily_pages_recovery_job_missing_or_ambiguous')
    job = matches[0]
    _require(job.get('run_id') == run_id and job.get('head_sha') == sha
            and job.get('status') == 'completed' and job.get('conclusion') in {'failure', 'success'},
             'daily_pages_recovery_not_failed')
    steps = job.get('steps')
    _require(isinstance(steps, list) and all(isinstance(step, dict) for step in steps),
             'daily_pages_recovery_steps_invalid')
    numbers = [step.get('number') for step in steps]
    _require(all(type(n) is int and n > 0 for n in numbers) and len(numbers) == len(set(numbers)),
             'daily_pages_recovery_steps_invalid')
    partial = [step for step in steps if step.get('name') == 'Confirm partial OCR synthesis requires original pages']
    partial_ready = (len(partial) == 1 and partial[0].get('status') == 'completed'
                     and partial[0].get('conclusion') == 'success')
    _require(job.get('conclusion') == 'failure' or partial_ready, 'daily_pages_recovery_not_failed')
    names = (
        ('Recover existing MinerU tasks for daily Market Views', {'success', 'failure'}),
        ('Save complete recovered MinerU sources to private R2', {'skipped', 'failure'}),
        ('Build complete OCR summaries and charts for Market Views', {'success', 'failure'}),
        ('Save private OCR synthesis cache even after interruption', {'success', 'failure'}),
        ('Save complete OCR synthesis to private R2', {'success'} if partial_ready else {'skipped', 'failure'}),
        ('Capture Daily OCR page fallback eligibility', {'success'}),
    )
    selected = []
    for name, conclusions in names:
        matches = [step for step in steps if step.get('name') == name]
        _require(len(matches) == 1 and matches[0].get('status') == 'completed'
                 and matches[0].get('conclusion') in conclusions, 'daily_pages_prior_gate_invalid')
        selected.append(matches[0]['number'])
    _require(selected == sorted(selected), 'daily_pages_prior_gate_order_invalid')
    if partial_ready:
        _require(partial[0]['number'] > selected[-1], 'daily_pages_prior_gate_order_invalid')
        synthesis = [step for step in steps if step.get('name') == 'Build complete OCR summaries and charts for Market Views']
        _require(synthesis[0]['conclusion'] == 'success', 'daily_pages_prior_gate_invalid')


def require_source_readiness(producer, jobs_page, *, source_kind=None):
    """Admit only exact, successfully completed source gates for this run/SHA.

    The enclosing producer may still be waiting for this PDF consumer, or may
    have failed after all source gates. Its overall conclusion is intentionally
    not an admission condition, so the manual generate-and-wait step cannot
    create a circular dependency.
    """
    _require(isinstance(producer, dict), 'invalid_producer_metadata')
    run_id, sha, workflow = producer.get('id'), producer.get('head_sha'), producer.get('path')
    _require(type(run_id) is int and run_id > 0 and producer.get('head_branch') == 'main'
             and isinstance(sha, str) and re.fullmatch(r'[a-f0-9]{40}', sha) is not None
             and isinstance(workflow, str)
             and any(path == workflow for path, _kind in SOURCE_KIND_GATES), 'invalid_source_producer')
    if source_kind is None:
        # Preserve the old native/legacy call contract. New multi-kind Daily
        # consumers must pass their handoff kind explicitly.
        _require(workflow in SOURCE_GATES, 'explicit_source_kind_required')
        source_kind = 'legacy-daily' if 'legacy-recovery' in workflow else 'native-pdf'
    _require(isinstance(source_kind, str) and (workflow, source_kind) in SOURCE_KIND_GATES,
             'unsupported_source_kind_for_producer')
    if workflow == '.github/workflows/market-views-legacy-recovery.yml':
        _require(producer.get('event') == 'workflow_dispatch', 'invalid_legacy_source_producer')
    _require(isinstance(jobs_page, dict), 'invalid_jobs_response')
    count, jobs = jobs_page.get('total_count'), jobs_page.get('jobs')
    _require(type(count) is int and 0 <= count <= MAX_JOBS and isinstance(jobs, list)
             and len(jobs) == count, 'incomplete_or_oversized_jobs_response')
    job_ids = []
    for item in jobs:
        _require(isinstance(item, dict) and type(item.get('id')) is int and item['id'] > 0,
                 'invalid_job_metadata')
        job_ids.append(item['id'])
    _require(len(job_ids) == len(set(job_ids)), 'ambiguous_jobs_response')
    if source_kind == 'ocr-pages' and workflow == '.github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml':
        _require(producer.get('event') in {'schedule', 'workflow_dispatch'}, 'invalid_daily_pages_producer')
        require_daily_page_fallback(jobs, run_id, sha)
    if workflow == '.github/workflows/market-views-mineru-recovery.yml':
        _require(producer.get('event') == 'workflow_dispatch', 'invalid_mineru_source_producer')
    if workflow == OCR_CACHE_RECOVERY_WORKFLOW:
        _require(producer.get('event') == 'workflow_dispatch', 'invalid_ocr_cache_source_producer')
    job_name, step_names = SOURCE_KIND_GATES[(workflow, source_kind)]
    matches = [item for item in jobs if item.get('name') == job_name]
    _require(len(matches) == 1, 'missing_or_ambiguous_source_job')
    source_job = matches[0]
    _require(type(source_job.get('run_id')) is int and source_job['run_id'] == run_id
             and source_job.get('head_sha') == sha, 'source_job_run_or_sha_mismatch')
    _require(source_job.get('status') in {'in_progress', 'completed'}, 'source_job_not_started')
    steps = source_job.get('steps')
    _require(isinstance(steps, list) and all(isinstance(step, dict) for step in steps), 'invalid_source_steps')
    numbers = [step.get('number') for step in steps]
    _require(all(type(number) is int and number > 0 for number in numbers)
             and len(numbers) == len(set(numbers)), 'ambiguous_source_steps')
    admitted = []
    for name in step_names:
        matches = [step for step in steps if step.get('name') == name]
        _require(len(matches) == 1, 'missing_or_ambiguous_source_gate')
        step = matches[0]
        _require(step.get('status') == 'completed' and step.get('conclusion') == 'success',
                 'source_gate_not_successful')
        admitted.append(step)
    _require([step['number'] for step in admitted] == sorted(step['number'] for step in admitted),
             'source_gate_order_mismatch')
    return {'ready': True, 'source_kind': source_kind, 'producer_run_id': run_id, 'execution_sha': sha,
            'source_job_id': source_job['id'], 'source_job_name': job_name,
            'completed_source_gates': list(step_names)}


def wait_for_source_readiness(producer, read_jobs, *, source_kind, delays=(3, 8, 15)):
    """Re-read GitHub's job inventory while recently completed steps propagate."""
    retryable = {
        'daily_pages_recovery_job_missing_or_ambiguous', 'daily_pages_recovery_not_failed',
        'daily_pages_prior_gate_invalid', 'missing_or_ambiguous_source_job',
        'source_job_not_started', 'missing_or_ambiguous_source_gate', 'source_gate_not_successful',
    }
    for attempt, delay in enumerate((0, *delays)):
        if delay:
            time.sleep(delay)
        try:
            return require_source_readiness(producer, read_jobs(), source_kind=source_kind)
        except IncompleteJobs:
            if attempt == len(delays):
                raise
        except SourceReadinessError as error:
            if str(error) not in retryable or attempt == len(delays):
                raise
