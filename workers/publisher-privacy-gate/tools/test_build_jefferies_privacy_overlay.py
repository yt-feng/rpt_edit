import json
from pathlib import Path
import tempfile
import unittest

import build_jefferies_privacy_overlay as gate

SITE='https://portal.example.invalid'
ID='a'*24
SECOND='b'*24
SAFE='c'*24
PREFIX='isolated/unit/'
STATE={'slot':'a','release_id':'a'*32,'tree_sha256':'c'*64}

def mock_data():
    return {
        gate.RELEASE_STATE: gate.json_bytes(STATE),
        '/data/catalog.json': gate.json_bytes({'item_count':2,'items':[{'id':ID,'bank_code':'JEF'},{'id':SAFE,'bank_code':'GS','title':'Client coverage'}]}),
        gate.HUB: f'<a href="../../{ID}.html">This publisher</a><a href="../../{SAFE}.html">Related publisher</a>'.encode(),
    }

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.out=Path(self.tmp.name)/'out'
        self.data=mock_data()
    def read(self,path,*,optional=False):
        if optional: return self.data.get(path)
        return self.data[path]
    def test_routes_unions_only_confirmed_issuer_with_legacy_paths(self):
        result=gate.build(SITE,self.out,PREFIX,read=self.read,previous_urls=[SITE+f'/reports/{SECOND}.html',SITE+gate.HUB],min_reports=2)
        manifest=json.loads((self.out/'manifest.json').read_bytes())
        self.assertEqual(result['blocked_reports'],2)
        self.assertEqual(set(manifest['blocked_report_ids']),{ID,SECOND})
        self.assertEqual(set(manifest['blocked_paths']),{gate.HUB,f'/reports/{ID}.html',f'/reports/{SECOND}.html'})
        self.assertEqual(manifest['release_id'],STATE['release_id'])
        self.assertEqual(manifest['replacements'],{})
        self.assertNotIn('items',manifest)
        self.assertFalse((self.out/'objects').exists())
    def test_no_empty_inventory_on_an_unexpected_catalog(self):
        self.data[gate.HUB]=None
        with self.assertRaisesRegex(ValueError,'minimum'):
            gate.build(SITE,self.out,PREFIX,read=self.read,min_reports=4)
        self.assertFalse((self.out/'manifest.json').exists())
    def test_release_change_aborts_before_manifest_is_committed(self):
        def changing(path,**kw):
            old=self.read(path,**kw)
            if path==gate.RELEASE_STATE:self.data[path]=gate.json_bytes({**STATE,'slot':'b'})
            return old
        with self.assertRaisesRegex(ValueError,'changed'):
            gate.build(SITE,self.out,PREFIX,read=changing)
        self.assertFalse((self.out/'manifest.json').exists())
    def test_wrong_release_or_unrelated_previous_link_cannot_generate_a_gate(self):
        with self.assertRaisesRegex(ValueError,'expected public release'):
            gate.build(SITE,self.out,PREFIX,read=self.read,expected_release='b'*32)
        with self.assertRaisesRegex(ValueError,'Unexpected previous URL'):
            gate.build(SITE,self.out,PREFIX,read=self.read,previous_urls=['https://external.invalid/report'])
        self.assertFalse(self.out.exists())

    def test_independent_waf_may_block_only_the_optional_institution_input(self):
        from unittest.mock import patch
        from subprocess import CompletedProcess
        with patch.object(gate.subprocess,'run',return_value=CompletedProcess([],0,stdout=b'403',stderr=b'')):
            self.assertIsNone(gate.public_get(SITE,gate.HUB,optional=True))
            with self.assertRaisesRegex(ValueError,'403'):
                gate.public_get(SITE,'/data/catalog.json')
            with self.assertRaisesRegex(ValueError,'403'):
                gate.public_get(SITE,'/data/i18n/manifest.json',optional=True)

    def test_data_phase_replaces_only_affected_same_release_assets(self):
        import hashlib
        self.data['/sitemap.xml']=f'<sitemapindex><sitemap><loc>{SITE}/sitemap-pages.xml</loc></sitemap><sitemap><loc>{SITE}/sitemap-en.xml</loc></sitemap></sitemapindex>'.encode()
        def xml(paths):
            return ('<urlset>'+''.join(f'<url><loc>{SITE}{p}</loc><lastmod>2025-01-01</lastmod></url>' for p in paths)+'</urlset>').encode()
        self.data['/sitemap-pages.xml']=xml([gate.HUB, '/ja'+gate.HUB, f'/fr/reports/{ID}.html',f'/reports/{SAFE}.html','/privacy.html'])
        self.data['/sitemap-en.xml']=xml(['/en/terms.html'])
        rows={'rows':[[ID,'unrecognized translated author'],[SAFE,'Safe title']],'fields':['title'],'item_count':2}
        localized=gate.json_bytes(rows)
        overlay_path='data/i18n/ja/catalog-titles.json'
        self.data['/'+overlay_path]=localized
        self.data['/data/i18n/manifest.json']=gate.json_bytes({'catalog_item_count':2,'catalog_overlays':{'ja':{'full':{
            'path':overlay_path,'sha256':hashlib.sha256(localized).hexdigest(),'byte_size':len(localized),'item_count':2}}}})
        self.data['/data/catalog_preview.json']=gate.json_bytes({'item_count':1,'total_item_count':2,'items':[{'id':SAFE}]})
        result=gate.build(SITE,self.out,PREFIX,phase='data',read=self.read)
        manifest=json.loads((self.out/'manifest.json').read_bytes())
        repl=manifest['replacements']
        def body(path):
            desc=repl[path]
            blob=(self.out/'objects'/desc['sha256']).read_bytes()
            self.assertEqual(desc['key'],PREFIX+'objects/'+hashlib.sha256(blob).hexdigest())
            self.assertEqual(len(blob),desc['size'])
            return blob
        self.assertNotIn('sitemap-en.xml',repl)
        self.assertEqual(set(manifest['managed_shared_paths']),set(repl))
        self.assertEqual(set(repl),{'data/catalog.json','data/catalog_preview.json',overlay_path,'data/i18n/manifest.json','sitemap-pages.xml'})
        self.assertEqual(result['blocked_reports'],1)
        self.assertEqual(body('data/catalog.json'),(json.dumps(gate.public_catalog_projection(json.loads(self.data['/data/catalog.json'])),ensure_ascii=False,indent=2)+'\n').encode('utf-8'))
        self.assertEqual(json.loads(body('data/catalog.json'))['items'],[{'id':SAFE,'bank_code':'GS','title':'Client coverage'}])
        self.assertEqual(json.loads(body('data/catalog_preview.json'))['total_item_count'],1)
        self.assertEqual(json.loads(body(overlay_path))['rows'],[[SAFE,'Safe title']])
        local_desc=json.loads(body('data/i18n/manifest.json'))['catalog_overlays']['ja']['full']
        self.assertEqual(local_desc['sha256'],repl[overlay_path]['sha256'])
        self.assertEqual(local_desc['item_count'],1)
        self.assertEqual(body('sitemap-pages.xml'),xml([f'/reports/{SAFE}.html','/privacy.html']))

    def test_refuses_changed_localized_input(self):
        self.data['/data/i18n/manifest.json']=gate.json_bytes({'catalog_overlays':{'ja':{'full':{
            'path':'data/i18n/ja/catalog-titles.json','sha256':'0'*64,'byte_size':0}}}})
        self.data['/data/i18n/ja/catalog-titles.json']=b'{}'
        with self.assertRaisesRegex(ValueError,'differs from'):
            gate.build(SITE,self.out,PREFIX,phase='data',read=self.read)
        self.assertFalse((self.out/'manifest.json').exists())

if __name__=='__main__':
    unittest.main()
