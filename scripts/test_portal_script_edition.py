"""Offline contracts for script conversion and the isolated daily matrix path."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from build_portal_extended_locales import build, Memo
from portal_extended_continuation import origin_key
from portal_extended_daily_queue import immutable_record
from portal_extended_handoff import repair_handoff_generation
from portal_extended_locales import make_corpus, ExpansionError, digest, stable_bytes
from portal_extended_r2 import R2Store
from portal_orthography import convert_text, LOCALE
import portal_script_edition as edition
from test_portal_extended_incremental import daily_doc, DAY
from test_portal_extended_r2 import FakeR2


class CreateOnlyClient(FakeR2):
    def put_object(self, *, IfNoneMatch=None, **kwargs):
        if IfNoneMatch:
            assert IfNoneMatch == '*' and kwargs['Key'] not in self.objects
        super().put_object(**kwargs)


class Labels:
    def translate(self, text, target, source=None, **kwargs):
        return text if source == 'zh' else '语言资料'


FORWARD = str.maketrans('语资发报数据万亿页读项计划', '語資發報數據萬億頁讀項計劃')
BACK = str.maketrans('語資發報數據萬億頁讀項計劃', '语资发报数据万亿页读项计划')


def convert(text):
    return convert_text(text, lambda s: s.translate(FORWARD), lambda s: s.translate(BACK))


class EditionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.f = Path(temp.name)
        doc = daily_doc(body='<h1>资料</h1><p>本月新发布的研究报告包含数据和资料 30 万。</p>')
        self.corpus = make_corpus([doc])
        self.g = self.corpus['documents_sha256']
        self.previous = self.f/'original.json'
        self.old = build(self.corpus, LOCALE, self.f/'original', self.previous, Labels(),
                         allow_source_fallback=True)
        self.assertEqual(self.old['source_fallback_unit_count'], 1)

    def test_guards_terms_amounts_links_and_symbols(self):
        original = '语言|300万|https://example.invalid/资料?x=10'
        self.assertEqual(convert(original), '語言|300萬|https://example.invalid/资料?x=10')
        for replacement in ('资料 120', '资料 1.0', '研究 100'):
            with self.assertRaises(ExpansionError):
                convert_text('资料 100', lambda _: replacement, lambda x: x)

    def test_strict_seed_replay_and_ordinary_daily_conversion_match(self):
        output, checkpoint, manifest = edition.render(
            self.corpus, json.loads(self.previous.read_bytes()), self.f, convert)
        self.assertNotEqual(manifest['files_sha256'], self.old['files_sha256'])
        self.assertTrue(manifest['translation_complete'])
        self.assertEqual(manifest['source_fallback_unit_count'], 0)
        self.assertEqual(manifest['translation_calls_this_run'], 0)
        self.assertFalse(manifest['indexable'])
        body = (output/manifest['pages'][0]['path']).read_text()
        self.assertIn('數據和資料 30 萬', body)
        self.assertIn('語言資料', body)
        self.assertIn('noindex', body)
        new = build(self.corpus, LOCALE, self.f/'new', self.f/'new.json', Labels(),
                    seed_checkpoint=self.previous, script_convert=convert)
        self.assertEqual(new['files_sha256'], manifest['files_sha256'])
        self.assertEqual(new['translation_calls_this_run'], 0)
        with self.assertRaises(ExpansionError):
            Memo(checkpoint, 'fr', Labels(), 1, script_convert=convert)

    def test_foreign_fallback_and_tampered_source_fail_closed(self):
        seed = json.loads(self.previous.read_bytes())
        key = next(k for k,row in seed['rows'].items() if row['language'] != 'zh')
        seed['source_fallbacks'][key] = seed['rows'].pop(key)
        with self.assertRaises(ExpansionError):
            edition.make_seed(seed, self.g, convert)
        item = json.loads(self.previous.read_bytes())
        next(iter(item['rows'].values()))['source'] += 'new'
        with self.assertRaises(ExpansionError):
            edition.make_seed(item, self.g, convert)

    def test_exact_handoff_rejects_unfinished_operations(self):
        for args in [('true','failure'),('false','skipped'),('true','skipped')]:
            with self.assertRaises(ExpansionError):
                repair_handoff_generation('script-edition', self.g, *args)
        self.assertEqual(repair_handoff_generation('script-edition', self.g, 'true', 'success'), self.g)

    def test_verified_commit_preserves_other_generations_and_original_objects(self):
        store = R2Store(CreateOnlyClient(), 'private', '_extended-locales/staging/edition')
        store.put_source(self.corpus)
        cp = store.put_checkpoint(LOCALE, self.g, self.previous)
        ref = store.upload_candidate(self.f/'original', LOCALE, self.g)
        owner = {'run_id':'123','attempt':'1','sha':'a'*40}
        origin = dict(schema_version=1, generation=self.g, source_day=DAY, locales=[LOCALE],
                      source_sha256=digest(stable_bytes(self.corpus)), producer=owner, pages=1)
        immutable_record(store, origin_key(store,self.g), origin, kind='generation-origin')
        before = dict(status='complete', continuations=0, snapshot=dict(candidate_id=ref['candidate_id'],
            manifest_sha256=ref['manifest_sha256'], checkpoint_sha256=cp['sha256'], completed_pages=1,
            resolved_units=len(edition.checkpoint_evidence(store,LOCALE,self.g,cp['sha256']))))
        sibling = {'status':'started','continuations':0,'owner':owner}
        edition.save_queue(store, LOCALE, {self.g:before,'d'*64:sibling})
        edition.write_state(store,'completed',LOCALE,{'pages':{doc['url']:dict(
            content_key=edition.content_key(doc),candidate_id=ref['candidate_id'],generation=self.g)
            for doc in self.corpus['documents']}},DAY)
        path = self.f/'work'
        path.mkdir()
        edition.commit(store, self.corpus, before, path, owner, convert)
        final = edition.queue(store,LOCALE)
        self.assertEqual(final['d'*64],sibling)
        self.assertNotEqual(final[self.g]['snapshot']['candidate_id'],ref['candidate_id'])
        self.assertEqual(store._get(cp['object_key'], maximum=1000000),self.previous.read_bytes())
        self.assertFalse(edition.read_state(store,'memo',LOCALE))
        self.assertTrue(edition.validate_snapshot(store,LOCALE,self.g,final[self.g])[0]['translation_complete'])
        self.assertIn('completion_sha256', final[self.g])
        with self.assertRaises(ExpansionError):
            edition.page_receipts(store,self.corpus,'a'*64,'b'*64)

    def test_only_a_matching_registered_input_reaches_storage(self):
        with patch.object(edition,'queue',return_value={}) as queue:
            with self.assertRaises(ExpansionError):
                edition.plan(None,self.g,'not-a-checksum','repo',None)
            queue.assert_not_called()
            with self.assertRaises(ExpansionError):
                edition.plan(None,self.g,'a'*64,'repo',None)


if __name__ == '__main__':
    unittest.main()
