"""Reproduce an unserved script edition from one authenticated daily checkpoint.

The original Simplified Chinese prose is authoritative. Only non-Chinese units
reuse the existing language model output. No model, payment, URL discovery,
automatic approval, user data or live object access is needed to render a page.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile

from assemble_portal_extended_locales import verified_candidate
from build_portal_extended_locales import build, CHECKPOINT_VERSION
from portal_orthography import LOCALE, POLICY, converter
from portal_extended_completion import authenticate, record
from portal_extended_continuation import (action_owner, checkpoint_evidence, queue, read_origin,
    save_queue, validate_snapshot)
from portal_extended_daily_queue import batch_admission, immutable_record, read_corpus
from portal_extended_french_repair import RepairPipeline
from portal_extended_handoff import verified_active_batches
from portal_extended_incremental import content_key, read_state, write_state
from portal_extended_locales import ExpansionError, daily_corpus_day, digest, stable_bytes, validate_corpus
from portal_extended_publication import CacheOnly, prove_approved_baseline
from portal_extended_quality import candidate_quality, record_quality
from portal_extended_quality_recovery import exact_result, verify_debt
from portal_extended_repair_contract import quality_contract
from portal_extended_r2 import (HEX64, MAX_CHECKPOINT_BYTES, MAX_CANDIDATE_MANIFEST_BYTES,
    MODEL_ID, R2Store, checkpoint_is_valid)
from review_portal_extended_handoff import api

ENGINE = RepairPipeline(quality_contract(LOCALE))


def require(ok, reason):
    if not ok:
        raise ExpansionError(reason)


def make_seed(original, generation, convert):
    checkpoint_is_valid(original, LOCALE, generation)
    accepted, fallback = original['rows'], original.get('source_fallbacks', {})
    require(not set(accepted).intersection(fallback), 'ambiguous prior checkpoint')
    result = {}
    for key, row in {**accepted, **fallback}.items():
        source, language = row['source'], row['language']
        key_fields = [CHECKPOINT_VERSION, MODEL_ID, LOCALE, language, source]
        require(key in {digest(stable_bytes(key_fields)), digest(stable_bytes(key_fields+['markdown']))},
                'source unit key differs')
        if language == 'zh':
            base = source
        else:
            require(key in accepted and bool(row.get('text')), 'missing verified foreign label')
            base = row['text']
        result[key] = {'source': source, 'language': language, 'text': convert(base)}
    return {'version': CHECKPOINT_VERSION, 'model': MODEL_ID, 'locale': LOCALE,
            'source_generation': generation, 'rows': result}


def render(corpus, prior, folder, convert):
    """Strict render and a second independent cache-only replay before staging."""
    generation = corpus['documents_sha256']
    docs = validate_corpus(corpus)
    require(1 <= len(docs) <= 24 and daily_corpus_day(corpus), 'requires a single daily batch')
    seed = make_seed(prior, generation, convert)
    seed_file, checkpoint, output = folder/'seed.json', folder/'converted.json', folder/'edition'
    seed_file.write_bytes(stable_bytes(seed))
    manifest = build(corpus, LOCALE, output, checkpoint, CacheOnly(), seed_checkpoint=seed_file)
    require(manifest['status'] == 'complete-candidate' and manifest['translation_complete']
            and not manifest['source_fallback_unit_count'] and not manifest['translation_calls_this_run']
            and manifest['completed_page_count'] == len(docs), 'incomplete script edition')
    used = json.loads(checkpoint.read_bytes())
    require(used['rows'] == seed['rows'] and not used.get('source_fallbacks'), 'unit inventory differs')
    manifest['script_conversion'] = {'policy': POLICY, 'input_sha256': digest(stable_bytes(prior)),
        'source_units': sum(r['language'] == 'zh' for r in used['rows'].values()),
        'unchanged_links': True, 'non_han_characters_preserved': True, 'reverse_checked': True}
    (output/'candidate-manifest.json').write_bytes(stable_bytes(manifest))
    verified_candidate(output, corpus)
    proof = prove_approved_baseline(corpus, LOCALE, folder, checkpoint, manifest)
    require(proof['manifest']['files_sha256'] == manifest['files_sha256'], 'round trip differs')
    return output, checkpoint, manifest


def plan(store, generation, previous, repository, client):
    """Reject a stale request, a live target or a changed source before any write."""
    require(bool(HEX64.fullmatch(generation)) and bool(HEX64.fullmatch(previous)), 'exact inputs required')
    current = queue(store, LOCALE).get(generation)
    require(current and current['status'] == 'complete', 'requires an existing complete outcome')
    exact_result(store, LOCALE, generation, current)
    origin = read_origin(store, generation)
    admitted = batch_admission(store, generation)
    require(admitted and origin and origin.get('source_admission') == admitted['admission']
            and origin['source_day'] == admitted['day'], 'missing original admission')
    snapshot = current['snapshot']
    ENGINE.authenticate_original(store, origin, repository, client, completed_row=current, snapshot=snapshot)
    authenticate(store, origin, LOCALE, repository, client, completed_row=current, expected_snapshot=snapshot)
    validate_snapshot(store, LOCALE, generation, current)
    corpus = read_corpus(store, generation)
    docs = validate_corpus(corpus)
    require(1 <= len(docs) <= 24 and daily_corpus_day(corpus) == origin['source_day']
            and all('/blog/' in doc['url'] for doc in docs), 'unexpected source selection')
    urls = {doc['url'] for doc in docs}
    active = verified_active_batches(store)
    live = [b for b in active if LOCALE in b['candidates']]
    require(live, 'locale is not enabled')
    for batch in live:
        active_docs = read_corpus(store, batch['generation'])['documents']
        require(urls.isdisjoint(d['url'] for d in active_docs), 'already published source')
    if digest(stable_bytes(current)) != previous:
        # A previous request may have reached private storage before dispatch.
        raw = store._get(store.candidate_manifest_key(LOCALE, generation, snapshot['candidate_id']),
                         maximum=MAX_CANDIDATE_MANIFEST_BYTES)
        info = json.loads(raw).get('script_conversion', {})
        require(info.get('policy') == POLICY and info.get('prior_outcome') == previous
                and digest(raw) == snapshot['manifest_sha256'], 'prior result has changed')
        return corpus, current, False
    debt = read_state(store, 'quality-debt', LOCALE).get('generations', {}).get(generation)
    require(debt and debt['candidate_id'] == snapshot['candidate_id'], 'missing blocked candidate')
    proof = verify_debt(store, LOCALE, generation, debt)
    require(proof['manifest_sha256'] == snapshot['manifest_sha256'] and proof['source_fallback_unit_count']
            and set(proof['source_fallback_codes']) == {'untranslated-source-validation'},
            'other validation failures require independent review')
    return corpus, current, True


def page_receipts(store, corpus, prior, candidate):
    generation, day = corpus['documents_sha256'], daily_corpus_day(corpus)
    pages = read_state(store, 'completed', LOCALE, day).get('pages', {})
    for doc in corpus['documents']:
        page = pages.get(doc['url'], {})
        require(page.get('generation') == generation and page.get('content_key') == content_key(doc)
                and page.get('candidate_id') in {prior, candidate}, 'daily source has advanced')
    return pages


def commit(store, corpus, before, folder, owner, convert):
    generation, day = corpus['documents_sha256'], daily_corpus_day(corpus)
    snap = before['snapshot']
    old = store._get(store.checkpoint_object_key(LOCALE, generation, snap['checkpoint_sha256']),
                     maximum=MAX_CHECKPOINT_BYTES)
    require(digest(old) == snap['checkpoint_sha256'], 'checkpoint changed')
    original = folder/'previous'
    store.restore_candidate(LOCALE, generation, snap['candidate_id'], original)
    manifest, _ = verified_candidate(original, corpus)
    require(digest((original/'candidate-manifest.json').read_bytes()) == snap['manifest_sha256'],
            'prior manifest differs')
    seed = folder/'before.json'
    seed.write_bytes(old)
    prove_approved_baseline(corpus, LOCALE, folder/'previous-proof', seed, manifest)
    output, checkpoint, result = render(corpus, json.loads(old), folder, convert)
    result['script_conversion']['prior_outcome'] = digest(stable_bytes(before))
    manifest_raw = stable_bytes(result)
    (output/'candidate-manifest.json').write_bytes(manifest_raw)
    candidate = result['files_sha256']
    require(candidate != snap['candidate_id'], 'no script change')
    raw = checkpoint.read_bytes()
    checksum = digest(raw)
    ENGINE.put_immutable_bytes(store, store.checkpoint_object_key(LOCALE, generation, checksum),
                               raw, kind='checkpoint', maximum=MAX_CHECKPOINT_BYTES)
    upload = ENGINE.upload_immutable_candidate(store, output, generation)
    require(upload['ready'] and upload['candidate_id'] == candidate
            and upload['manifest_sha256'] == digest(manifest_raw), 'staging readback differs')
    ENGINE.put_immutable_bytes(store, store.key('incremental', 'continuation-manifests', generation,
        LOCALE, digest(manifest_raw)+'.json'), manifest_raw, kind='continuation-manifest',
        maximum=MAX_CANDIDATE_MANIFEST_BYTES)
    quality = candidate_quality(store, LOCALE, generation, candidate, manifest_sha256=digest(manifest_raw))
    require(quality['translation_ready'], 'translation not ready')
    snapshot = {'checkpoint_sha256': checksum, 'candidate_id': candidate,
                'manifest_sha256': digest(manifest_raw), 'completed_pages': len(corpus['documents']),
                'resolved_units': len(checkpoint_evidence(store, LOCALE, generation, checksum))}
    require(snapshot['resolved_units'] == snap['resolved_units'], 'unit count differs')
    after = {'status': 'complete', 'snapshot': snapshot, 'continuations': before['continuations'],
             'completion_sha256': record(store, read_origin(store, generation), LOCALE, snapshot, owner)}
    validate_snapshot(store, LOCALE, generation, after)
    immutable_record(store, store.key('incremental','continuation-results',generation,LOCALE,
        digest(stable_bytes(after))+'.json'), after, kind='continuation-result')
    # The language lock covers the entire write. Accept only this operation's
    # exact before/after values after interruption. Never move the shared memo.
    pointer = store.restore_checkpoint(LOCALE, generation, folder/'pointer.json')
    require(pointer.get('sha256') in {snap['checkpoint_sha256'], checksum}, 'generation pointer advanced')
    pages = page_receipts(store, corpus, snap['candidate_id'], candidate)
    rows = queue(store, LOCALE)
    require(rows.get(generation) == before, 'outcome advanced')
    store.put_checkpoint(LOCALE, generation, checkpoint)
    for doc in corpus['documents']:
        pages[doc['url']] = {**pages[doc['url']], 'candidate_id': candidate}
    write_state(store, 'completed', LOCALE, {'pages': pages}, day)
    rows[generation] = after
    save_queue(store, LOCALE, rows)
    require(queue(store, LOCALE).get(generation) == after, 'outcome readback differs')
    page_receipts(store, corpus, candidate, candidate)
    record_quality(store, LOCALE, generation, candidate, manifest_sha256=digest(manifest_raw))


def main(stage):
    require(os.environ.get('GITHUB_REF') == 'refs/heads/main' and os.environ.get('GITHUB_ACTIONS') == 'true'
            and os.environ.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
            and os.environ.get('GITHUB_ACTOR') == os.environ['GITHUB_REPOSITORY_OWNER'],
            'owner dispatch on reviewed main required')
    require(os.environ['REQUESTED_LOCALES'] == LOCALE, 'one script target required')
    generation = os.environ['REQUESTED_SOURCE_GENERATION']
    previous = os.environ['CONTINUATION_EVIDENCE']
    store = R2Store.from_env()
    corpus, before, changed = plan(store, generation, previous, os.environ['GITHUB_REPOSITORY'], api)
    day = daily_corpus_day(corpus)
    if stage == 'prepare':
        jobs = [{'locale': LOCALE, 'generation': generation, 'day': day}]
        with open(os.environ['GITHUB_OUTPUT'], 'a') as target:
            for k, v in {'has_work': 'true', 'generation': generation, 'day': day,
                         'requested_locales': LOCALE, 'locales_json': json.dumps([LOCALE]),
                         'locale_jobs_json': json.dumps(jobs)}.items():
                print(f'{k}={v}', file=target)
        return
    require(stage == 'convert', 'unexpected script stage')
    if changed:
        with tempfile.TemporaryDirectory() as work:
            commit(store, corpus, before, Path(work), action_owner(), converter())
    else:
        candidate = before['snapshot']['candidate_id']
        page_receipts(store, corpus, candidate, candidate)
        require(record_quality(store, LOCALE, generation, candidate)['translation_ready'], 'invalid replay')


if __name__ == '__main__':
    try:
        main(sys.argv[1])
    except Exception as exc:
        # Public diagnostics contain controlled stage labels, never source data.
        frames = []
        trace = exc.__traceback__
        while trace:
            if trace.tb_frame.f_code.co_filename == __file__:
                frames.append(str(trace.tb_lineno))
            trace = trace.tb_next
        print('Edition check stopped at ' + '/'.join(frames), file=sys.stderr)
        raise SystemExit(1) from None
