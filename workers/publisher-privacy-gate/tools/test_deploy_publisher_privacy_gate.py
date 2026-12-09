from contextlib import ExitStack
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
            gate.zone_for(HOST,'a'*32,lambda *a,**kw:[{'name':HOST,'account':{'id':'b'*32},'id':'0'*32}])

    def test_canonical_zone_query_and_authoritative_inventory(self):
        z=MagicMock(return_value=[{'name':HOST,'account':{'id':'a'*32},'id':'1'*32}])
        self.assertEqual(gate.zone_for(HOST,'a'*32,z),'1'*32)
        self.assertEqual(z.call_args.args,('GET','/zones?name='+HOST+'&status=active&per_page=50'))
        self.assertEqual(z.call_args.kwargs,{'stage':'zone_lookup'})
        account='a'*32
        for rows in ([],[{'id':'another'}],[{'id':gate.ORIGIN_SERVICE},{}],
                     [{'id':gate.ORIGIN_SERVICE},{'id':gate.ORIGIN_SERVICE}]):
            api=MagicMock(return_value=rows)
            with self.assertRaises(gate.Stop): gate.gate_settings(account,GATE,api)
            self.assertEqual(api.call_count,1)
        entries=[{'id':gate.ORIGIN_SERVICE},{'id':GATE}]
        settings=owned()
        api=MagicMock(side_effect=[entries,settings])
        self.assertEqual(gate.read_ownership(gate.gate_settings(account,GATE,api),HOST)['ids'],{RID})
        self.assertEqual([c.kwargs['stage'] for c in api.call_args_list],['worker_inventory','existing_gate_settings'])
        changed=MagicMock(side_effect=[[{'id':gate.ORIGIN_SERVICE}],entries,settings])
        first=gate.gate_settings(account,GATE,changed)
        self.assertIsNone(first)
        self.assertNotEqual(first,gate.gate_settings(account,GATE,changed,recheck=True))
        self.assertEqual(changed.call_args_list[-1].kwargs['stage'],'existing_gate_settings_recheck')

    def test_provider_failures_are_stage_labeled_and_secret_free(self):
        with patch.dict('os.environ',{'CLOUDFLARE_API_TOKEN':'secret-test-token'}), patch.object(gate.requests,'request') as req:
            r=req.return_value;r.status_code=403
            r.json.return_value={'success':False,'errors':[{'code':'10000','message':'PRIVATE PROVIDER MESSAGE'}]}
            with self.assertRaisesRegex(gate.Stop,'zone_lookup.*HTTP 403.*10000') as err:
                gate.request('GET','/zones?name=private',stage='zone_lookup')
            self.assertNotIn('PRIVATE',str(err.exception));self.assertNotIn('secret-test-token',str(err.exception))
            self.assertNotIn('name=private',str(err.exception))
            r.json.side_effect=ValueError('PRIVATE RAW RESPONSE')
            with self.assertRaisesRegex(gate.Stop,'worker_inventory.*HTTP 403.*non-JSON'):
                gate.request('GET','/account/private',stage='worker_inventory')
            r.json.side_effect=None;r.status_code=200
            r.json.return_value={'success':True,'result':[{'id':gate.ORIGIN_SERVICE}],
                                 'result_info':{'page':1,'total_pages':2,'total_count':20}}
            with self.assertRaisesRegex(gate.Stop,'inventory is incomplete'):
                gate.request('GET','/account/private',stage='worker_inventory')

    def test_no_catchall_or_api_route_and_all_extended_locale_reports_covered(self):
        pats=gate.route_patterns(HOST,manifest())
        self.assertNotIn(HOST+'/*',pats)
        self.assertFalse(any('/api' in p for p in pats))
        self.assertIn(HOST+'/.well-known/edge-release/*',pats)
        self.assertEqual([p for p in pats if p.startswith('www.')],['www.'+HOST+'/.well-known/edge-release/*'])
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

    def test_alias_route_conflicts_respect_the_exact_alias_and_namespace(self):
        alias='www.'+HOST;scope='/.well-known/edge-release/';routes=[alias+scope+'*']
        other={'id':'another','script':'unchanged'}
        allowed=[CANON,{**other,'pattern':alias+'/*'},{**other,'pattern':alias+'/reports/*'},
                 {**other,'pattern':'elsewhere.test'+scope+'specific*'}]
        self.assertEqual(gate.route_plan(allowed,HOST,GATE,routes),routes)
        for p in [alias+scope+'*','https://'+alias+scope+'specific*','*.test'+scope+'specific*']:
            with self.subTest(p=p),self.assertRaises(gate.Stop):
                gate.route_plan([*allowed,{**other,'pattern':p}],HOST,GATE,routes)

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
            if o=='https://www.'+HOST:return 301,{'Location':ORIGIN+p}
            if p==control: return 200,{}
            if p.split('?',1)[0] in m['blocked_paths']: return 403,{'cf-ray':'edge'}
            return 410,{'x-publisher-privacy':'blocked','Cache-Control':'private, no-store','X-Robots-Tag':'noindex'}
        self.assertTrue(gate.verify_live(ORIGIN,m,control,read))
        self.assertFalse(gate.verify_live(ORIGIN,m,control,lambda *a:(403,{'cf-ray':'edge'})))
        self.assertFalse(gate.verify_live(ORIGIN,m,control,lambda o,p:(200,{}) if '/.well-known/' in p else read(o,p)))
        self.assertFalse(gate.verify_live(ORIGIN,m,control,lambda o,p:(410,{}) if p==control else read(o,p)))

    def test_live_shared_files_are_hashed_and_successor_requires_an_independently_clean_catalog(self):
        m=manifest();m['replacements']={'data/catalog.json':{'sha256':SHA,'size':5},'sitemap-en.xml':{'sha256':SHA,'size':5}}
        state={'schema_version':1,'release_id':VER,'slot':'a','tree_sha256':SHA}
        catalog={'items':[{'id':'b'*24,'bank_code':'XYZ'}]}
        def read(o,p):
            return json.dumps(state if p.endswith('edge-state') else catalog).encode()
        def obj(o,p):
            return 200,{'x-publisher-privacy':'filtered','Cache-Control':'no-store'},SHA,5
        self.assertTrue(gate.verify_replacements(ORIGIN,m,obj,read))
        self.assertFalse(gate.verify_replacements(ORIGIN,m,lambda o,p:(200,{},SHA,5),read))
        self.assertFalse(gate.verify_replacements(ORIGIN,m,lambda o,p:(*obj(o,p)[:2],'4'*64,5) if 'sitemap' in p else obj(o,p),read))
        state['release_id']='5'*32
        new=lambda o,p:(200,{'x-origin-class':'edge-static'},'3'*64,100)
        self.assertTrue(gate.verify_replacements(ORIGIN,m,new,read))
        catalog['items'][0]['bank_code']='JEF'
        self.assertFalse(gate.verify_replacements(ORIGIN,m,new,read))

    def test_static_release_search_range_checks_exact_status_headers_and_length(self):
        get=MagicMock();r=get.return_value.__enter__.return_value
        r.status_code=206;r.headers={'x-origin-class':'edge-static','Content-Range':'bytes 0-1023/4096'}
        r.raw.read.return_value=b'x'*1024
        self.assertTrue(gate.check_search_range(ORIGIN,4096,get))
        self.assertEqual(get.call_args.kwargs['headers'],{'Accept-Encoding':'identity','Range':'bytes=0-1023'})
        self.assertFalse(gate.check_search_range(ORIGIN,4095,get))
        r.status_code=200;self.assertFalse(gate.check_search_range(ORIGIN,4096,get))
        r.status_code=206;r.raw.read.return_value=b'x'*1023;self.assertFalse(gate.check_search_range(ORIGIN,4096,get))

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

    def test_full_activation_and_verified_rollback_without_writing_origin_or_r2(self):
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as tmp, ExitStack() as patcher:
                out=Path(tmp)/'generated'
                archive=[dict(CANON)]
                calls=[]
                def api(method, path, **kwargs):
                    calls.append((method,path,kwargs))
                    if path.endswith('/workers/scripts'): return [{'id':gate.ORIGIN_SERVICE}]
                    if path.endswith('/settings'): raise AssertionError('absent gate cannot have settings')
                    if path.endswith('/workers/routes'):
                        if method=='GET': return [dict(r) for r in archive]
                        if method=='POST':
                            row={**kwargs['json'],'id':'test-'+str(len(archive))}
                            archive.append(row)
                            return row
                    if method=='DELETE':
                        ident=path.rsplit('/',1)[1]
                        archive[:]=[r for r in archive if r['id']!=ident]
                        return {}
                    if method=='PUT': return {}
                    if path.endswith('/subdomain'): return {'enabled':False,'previews_enabled':False}
                    raise AssertionError('unexpected call')
                def build(o,p,prefix,phase,**kw):
                    p.mkdir()
                    m=manifest()
                    m['blocked_report_ids']=[f'{i:024x}' for i in range(68)]
                    m['managed_shared_paths']=[]
                    (p/'manifest.json').write_text(json.dumps(m))
                env={'GITHUB_ACTIONS':'true','GITHUB_REPOSITORY':'org/repo','GITHUB_EVENT_NAME':'workflow_dispatch',
                     'GITHUB_REF':'refs/heads/main','GITHUB_RUN_ID':'123','GITHUB_RUN_ATTEMPT':'1',
                     'GITHUB_WORKFLOW_REF':'org/repo/.github/workflows/publisher-privacy-gate.yml@refs/heads/main',
                     'PORTAL_SITE_URL':ORIGIN,'CLOUDFLARE_ACCOUNT_ID':'f'*32}
                patcher.enter_context(patch.dict('os.environ',env,clear=True))
                for name,kwargs in [('build',{'side_effect':build}),('zone_for',{'return_value':'z'*32}),
                                    ('source_state',{'return_value':manifest()}),('get_status',{'return_value':(200,{})}),
                                    ('current_gate_inputs',{}),('verify_live',{'return_value':not fail}),('time.sleep',{})]:
                    patcher.enter_context(patch('deploy_publisher_privacy_gate.'+name,**kwargs))
                if fail:
                    with self.assertRaises(gate.Stop):
                        gate.run('routes',out,api)
                else:
                    gate.run('routes',out,api)
                self.assertTrue(all(r['id']=='keep' or r['script']==GATE for r in archive))
                self.assertEqual((archive==[CANON]),fail)
                uploads=[c for c in calls if c[0]=='PUT']
                self.assertEqual(len(uploads),1)
                before=calls[:calls.index(uploads[0])]
                self.assertEqual([c[2]['stage'] for c in before if c[1].endswith('/workers/scripts')],['worker_inventory','worker_inventory_recheck'])
                self.assertEqual(before[-1][2]['stage'],'worker_inventory_recheck')
                self.assertTrue(uploads[0][1].endswith('/scripts/'+GATE))
                bindings=json.loads(uploads[0][2]['files']['metadata'][1])['bindings']
                self.assertFalse(any(b['type']=='r2_bucket' for b in bindings))
                self.assertFalse(any(c[0]!='GET' and c[1].endswith('/keep') for c in calls))

    def test_dashboard_prepares_without_any_route_api_or_public_protected_probe(self):
        env={'GITHUB_ACTIONS':'true','GITHUB_REPOSITORY':'org/repo','GITHUB_EVENT_NAME':'workflow_dispatch',
             'GITHUB_REF':'refs/heads/main','GITHUB_RUN_ID':'123','GITHUB_RUN_ATTEMPT':'1',
             'GITHUB_WORKFLOW_REF':'org/repo/.github/workflows/publisher-privacy-gate.yml@refs/heads/main',
             'PORTAL_SITE_URL':ORIGIN,'CLOUDFLARE_ACCOUNT_ID':'f'*32}
        m=manifest();m['blocked_report_ids']=[f'{i:024x}' for i in range(68)]
        with tempfile.TemporaryDirectory() as tmp,ExitStack() as mocks:
            out=Path(tmp)/'candidate'
            def build(*args,**kwargs):
                out.mkdir();(out/'manifest.json').write_text(json.dumps(m))
            calls=[]
            installed={}
            def api(method,path,**kw):
                calls.append((method,path))
                assert '/workers/routes' not in path
                if path.endswith('/workers/scripts'): return [{'id':gate.ORIGIN_SERVICE}]
                if method=='PUT':
                    installed.update(json.loads(kw['files']['metadata'][1]))
                    return {}
                if path.endswith('/settings'):return installed
                if path.endswith('/subdomain'):return {'enabled':False,'previews_enabled':False}
                raise AssertionError('unexpected API call')
            mocks.enter_context(patch.dict('os.environ',env,clear=True))
            for name,kw in [('build',{'side_effect':build}),('zone_for',{'return_value':'z'*32}),
                            ('current_gate_inputs',{}),('source_state',{'return_value':m}),
                            ('verify_live',{'side_effect':AssertionError}),('get_status',{'side_effect':AssertionError})]:
                mocks.enter_context(patch('deploy_publisher_privacy_gate.'+name,**kw))
            gate.run('routes',out,api,routing='dashboard')
            receipt=out/'dashboard-routing.json'
            self.assertEqual(receipt.stat().st_mode&0o777,0o600)
            result=json.loads(receipt.read_bytes())
            self.assertEqual(result['status'],'prepared_awaiting_routes')
            self.assertEqual(result['gate'],GATE);self.assertNotIn(HOST+'/*',result['patterns'])
            self.assertTrue(any(m=='POST' and p.endswith('/subdomain') for m,p in calls))
            self.assertTrue(any(m=='GET' and p.endswith('/subdomain') for m,p in calls))

    def test_dashboard_existing_mediation_must_survive_update(self):
        m=manifest();first='/reports/'+RID+'.html'
        def getter(o,p):
            if p==first: return 410,{'x-publisher-privacy':'blocked','Cache-Control':'no-store'}
            return 200,{}
        seen=gate.coverage_before_update(ORIGIN,m,getter)
        self.assertEqual(seen,{first:'blocked'})
        self.assertTrue(gate.verify_existing_coverage(ORIGIN,m,seen,'/control',getter))
        self.assertFalse(gate.verify_existing_coverage(ORIGIN,m,seen,'/control',lambda *a:(200,{})))

    def test_dashboard_restores_owned_live_version_if_prior_coverage_regresses(self):
        env={'GITHUB_ACTIONS':'true','GITHUB_REPOSITORY':'org/repo','GITHUB_EVENT_NAME':'workflow_dispatch',
             'GITHUB_REF':'refs/heads/main','GITHUB_RUN_ID':'123','GITHUB_RUN_ATTEMPT':'1',
             'GITHUB_WORKFLOW_REF':'org/repo/.github/workflows/publisher-privacy-gate.yml@refs/heads/main',
             'PORTAL_SITE_URL':ORIGIN,'CLOUDFLARE_ACCOUNT_ID':'f'*32}
        version='01234567-89ab-4cde-9111-000000000001'
        newer='01234567-89ab-4cde-9111-000000000002'
        active=version
        m=manifest();m['blocked_report_ids']=[RID]+[f'{i:024x}' for i in range(68)]
        with tempfile.TemporaryDirectory() as d,ExitStack() as mocks:
            out=Path(d)/'candidate'
            settings=owned()
            def api(method,path,**kw):
                nonlocal active,settings
                self.assertNotIn('/workers/routes',path)
                if path.endswith('/workers/scripts'):return [{'id':gate.ORIGIN_SERVICE},{'id':GATE}]
                if path.endswith('/settings'):return settings
                if path.endswith('/deployments'):
                    if method=='POST': active=kw['json']['versions'][0]['version_id'];return {}
                    return {'deployments':[{'id':version,'versions':[{'version_id':active,'percentage':100}]}]}
                if method=='PUT':
                    settings=json.loads(kw['files']['metadata'][1]);active=newer;return {}
                if path.endswith('/subdomain'):return {'enabled':False,'previews_enabled':False}
                raise AssertionError('unexpected API call')
            def build(*a,**kw):
                out.mkdir();(out/'manifest.json').write_text(json.dumps(m))
            mocks.enter_context(patch.dict('os.environ',env,clear=True))
            for name,kw in [('build',{'side_effect':build}),('zone_for',{'return_value':'z'*32}),
                            ('current_gate_inputs',{}),('source_state',{'return_value':m}),('time.sleep',{}),
                            ('get_status',{'return_value':(200,{})}),('coverage_before_update',{'return_value':{'/known':'blocked'}}),
                            ('verify_existing_coverage',{'return_value':False})]:
                mocks.enter_context(patch('deploy_publisher_privacy_gate.'+name,**kw))
            with self.assertRaisesRegex(gate.Stop,'previously mediated public traffic regressed'):
                gate.run('routes',out,api,routing='dashboard')
            self.assertEqual(active,version)
            self.assertFalse((out/'dashboard-routing.json').exists())

    def test_local_execution_has_no_remote_side_effects(self):
        mock=MagicMock()
        with patch.dict('os.environ',{},clear=True),self.assertRaises(gate.Stop):
            gate.run('routes',Path('/tmp/unused'),mock)
        mock.assert_not_called()


if __name__=='__main__':
    unittest.main()
