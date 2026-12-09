import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import deploy_publisher_privacy_gate as gate


HOST='example.test'
RID='a'*24
VER='1'*32
SHA='9'*64
ORIGIN='https://'+HOST
GATE=gate.gate_name(HOST)
CANON={'id':'keep','script':gate.ORIGIN_SERVICE,'pattern':HOST+'/*'}


def manifest():
    return {'release_id':VER,'tree_sha256':SHA,'blocked_report_ids':[RID],
            'blocked_paths':['/reports/'+RID+'.html',gate.HUB],
            'managed_shared_paths':['sitemap-en.xml','data/catalog.json'],'replacements':{}}


def owned():
    return {'bindings':[{'name':'SITE_HOST','type':'plain_text','text':HOST},
                        {'name':'GATE_OWNER','type':'plain_text','text':gate.OWNER},
                        {'name':'PUBLISHER_FLOOR','text':gate.policy_floor([RID])},
                        {'name':'GATE_PHASE','text':'routes'},
                        {'name':'ORIGIN','type':'service','service':gate.ORIGIN_SERVICE}]}


class Controls(unittest.TestCase):
    def test_ownership_is_bound_to_account_service_and_host(self):
        self.assertIsNone(gate.read_ownership(None,HOST))
        self.assertEqual(gate.read_ownership(owned(),HOST)['ids'],{RID})
        for changes in [lambda o:o['bindings'].pop(0),lambda o:o['bindings'][-1].update(service='other')]:
            v=owned();changes(v)
            with self.assertRaises(gate.Stop):
                gate.read_ownership(v,HOST)
        with self.assertRaises(gate.Stop):
            gate.zone_for(HOST,'a'*32,lambda *a:[{'name':HOST,'account':{'id':'b'*32},'id':'0'*32}])

    def test_no_catchall_or_api_route_and_all_extended_locale_reports_covered(self):
        pats=gate.route_patterns(HOST,manifest())
        self.assertNotIn(HOST+'/*',pats)
        self.assertFalse(any('/api' in p for p in pats))
        self.assertIn(HOST+'/.well-known/edge-release/*',pats)
        self.assertIn(HOST+'/data*',pats)
        self.assertIn(HOST+'/sitemap*',pats)
        self.assertIn(HOST+'/zh-Hant/*',pats)
        self.assertIn(HOST+'/ja/reports*',pats)
        live=(gate.ROOT/'workers/edge-static-host/src/index.js').read_text().split('const LOCALE_CONTENT_LANGUAGES = Object.freeze({')[1].split('});')[0]
        self.assertEqual(set(gate.LOC),set(gate.re.findall(r'"([^"]+)"\s*:',live)))
        with self.assertRaises(gate.Stop):
            gate.route_patterns(HOST,{**manifest(),'managed_shared_paths':['api/report']})

    def test_never_replace_another_route_or_write_an_existing_owned_route(self):
        candidate=HOST+'/reports*';want=[candidate]
        for conflict in (candidate,'https://'+HOST+'/reports/*',HOST+'/reports/demo.html','*.test/reports/demo*'):
            with self.subTest(conflict=conflict),self.assertRaises(gate.Stop):
                gate.route_plan([CANON,{'id':'keep2','script':'other','pattern':conflict}],HOST,GATE,want)
        self.assertEqual(gate.route_plan([CANON,{'pattern':candidate,'id':'owned','script':GATE}],HOST,GATE,want),[])
        self.assertEqual(gate.route_plan([CANON,{'pattern':HOST+'/api/*','id':'keep','script':'other'}],HOST,GATE,want),want)
        with self.assertRaises(gate.Stop):
            gate.route_plan([{**CANON,'script':'other'}],HOST,GATE,want)

    def test_rollback_only_verified_created_ids(self):
        api=MagicMock(side_effect=[[CANON,{'pattern':'new','id':'n','script':GATE}],{}])
        gate.undo_created([('new','n')],'/routes',GATE,api)
        self.assertEqual([x.args for x in api.call_args_list],[('GET','/routes'),('DELETE','/routes/n')])
        for modified in ({'id':'n','script':'other'},{'id':'changed','script':GATE}):
            api=MagicMock(return_value=[{**modified,'pattern':'new'}])
            with self.assertRaises(gate.Stop):
                gate.undo_created([('new','n')],'/routes',GATE,api)
            self.assertEqual(api.call_count,1)

    def test_upload_one_embedded_module_and_disable_both_public_previews(self):
        api=MagicMock(side_effect=[{}, {}, {'enabled':False,'previews_enabled':False}])
        gate.upload('/only-this-script',manifest(),[],api)
        args=api.call_args_list[0].kwargs['files']
        self.assertNotIn(gate.MARKER,args['index.js'][1]);self.assertIn(RID,args['index.js'][1])
        self.assertEqual(json.loads(args['metadata'][1])['main_module'],'index.js')
        self.assertEqual([c.args for c in api.call_args_list],
                         [('PUT','/only-this-script'),('POST','/only-this-script/subdomain'),('GET','/only-this-script/subdomain')])

    def test_acceptance_requires_native_denial_even_when_canonical_perimeter_active(self):
        m=manifest();control='/control'
        def read(o,p):
            if p==control: return 200,{}
            if p.split('?',1)[0] in m['blocked_paths']: return 403,{'cf-ray':'edge'}
            return 410,{'x-publisher-privacy':'blocked','Cache-Control':'private, no-store','X-Robots-Tag':'noindex'}
        self.assertTrue(gate.verify_live(ORIGIN,m,control,read))
        self.assertFalse(gate.verify_live(ORIGIN,m,control,lambda *a:(403,{'cf-ray':'edge'})))
        self.assertFalse(gate.verify_live(ORIGIN,m,control,lambda o,p:(200,{}) if '/.well-known/' in p else read(o,p)))
        self.assertFalse(gate.verify_live(ORIGIN,m,control,lambda o,p:(410,{}) if p==control else read(o,p)))

    def test_staging_allows_unique_run_prefix_content_addressed_conditional_put_only(self):
        data=b'clean';sha=hashlib.sha256(data).hexdigest();prefix=gate.PREFIX+'123-2/'
        with tempfile.TemporaryDirectory() as d:
            out=Path(d);(out/'objects').mkdir();(out/'objects'/sha).write_bytes(data)
            desc={'sha256':sha,'key':prefix+'objects/'+sha,'size':len(data),'content_type':'application/json'}
            m={'replacements':{'data/catalog.json':desc}}
            c=MagicMock();c.head_object.return_value={'ContentLength':len(data),'Metadata':{'sha256':sha}}
            gate.stage_objects(out,m,prefix,'bucket',c)
            self.assertEqual(c.put_object.call_args.kwargs['IfNoneMatch'],'*')
            self.assertEqual(c.put_object.call_args.kwargs['Metadata'],{'sha256':sha})
            for key in ('edge-static/current.json',prefix+'../current.json'):
                c=MagicMock();desc['key']=key
                with self.assertRaises(gate.Stop): gate.stage_objects(out,m,prefix,'bucket',c)
                c.put_object.assert_not_called()

    def test_local_execution_has_no_remote_side_effects(self):
        mock=MagicMock()
        with patch.dict('os.environ',{},clear=True),self.assertRaises(gate.Stop):
            gate.run('routes',Path('/tmp/unused'),mock)
        mock.assert_not_called()


if __name__=='__main__':
    unittest.main()
