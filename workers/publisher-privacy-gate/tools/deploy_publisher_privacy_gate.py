#!/usr/bin/env python3
"""Activate an isolated publisher gate. The existing edge and catch-all are read-only."""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlencode, urlsplit
import zlib

import requests

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(1,str(ROOT/'scripts'))

from build_jefferies_privacy_overlay import build, source_state, public_get, catalog_ids
from capture_edge_worker_deployment import active_rollback_target

MODULE = ROOT / 'workers/publisher-privacy-gate/src/index.js'
MARKER = '/*__PUBLISHER_MANIFEST__*/ null'
ORIGIN_SERVICE = 'svc-04df8d213b73'
# Static route manifests can add extended languages independently of the three translated catalogs.
LOC = tuple('en fr pt es ja tr ru ar ko th it de vi ms id tl hi zh-Hant pl cs nl km my fa gu ur te mr he bn ta uk bo kk mn ug yue'.split())
OWNER = 'publisher-privacy-gate-v1'
PREFIX = 'publisher-privacy/releases/'
HUB = '/reports/institutions/jefferies/'
SHA = re.compile('[a-f0-9]{64}')
RID = re.compile('[a-f0-9]{24}')
CF = 'https://api.cloudflare.com/client/v4'


class Stop(Exception):
    pass


def require(condition, label):
    if not condition:
        raise Stop(label)


def site_host(value):
    u = urlsplit(value)
    require(u.scheme == 'https' and u.netloc == u.hostname and u.path in ('','/')
            and not u.query and not u.fragment and re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)+', u.netloc),
            'invalid canonical origin')
    return u.hostname


def provider_codes(obj):
    if not isinstance(obj,dict):
        return []
    entries=obj.get('errors')
    entries=(entries[:8] if isinstance(entries,list) else []) + [obj.get('error'),obj]
    codes=[]
    for entry in entries:
        value=entry.get('code') if isinstance(entry,dict) else None
        if type(value) is int or isinstance(value,str) and re.fullmatch(r'[0-9]{1,7}',value):
            code=int(value)
            if 0<=code<10_000_000 and code not in codes:
                codes.append(code)
    return codes[:8]


def request(method, path, *, stage, **kwargs):
    # Only fixed operation labels, status and numeric provider codes may enter logs.
    require(re.fullmatch(r'[a-z_]+',stage),'invalid API operation label')
    try:
        r = requests.request(method, CF + path, timeout=(8, 120), allow_redirects=False,
                             headers={'Authorization':'Bearer ' + os.environ['CLOUDFLARE_API_TOKEN'],
                                      'Accept':'application/json'}, **kwargs)
    except requests.RequestException:
        raise Stop(f'{stage}: cloud API {method} transport failed') from None
    try:
        obj=r.json()
    except ValueError:
        raise Stop(f'{stage}: cloud API {method} HTTP {r.status_code}, non-JSON response') from None
    require(200<=r.status_code<300 and isinstance(obj,dict) and obj.get('success') is True,
            f'{stage}: cloud API {method} HTTP {r.status_code}, provider codes {provider_codes(obj)}')
    result=obj.get('result')
    if stage in ('worker_inventory','worker_inventory_recheck'):
        # This endpoint is documented as an unpaginated list. Never infer absence
        # from a partial page should the provider start returning a paged result.
        info=obj.get('result_info') or {}
        require(isinstance(result,list) and isinstance(info,dict) and not info.get('cursor')
                and not (info.get('cursors') or {}).get('after') and info.get('page',1)==1
                and info.get('total_pages',1)<=1 and info.get('total_count',len(result))==len(result),
                'worker inventory is incomplete')
    return result


def zone_for(host, account, api=request):
    labels = host.split('.')
    for idx in range(len(labels)-1):
        name = '.'.join(labels[idx:])
        # Use the already deployed canonical route lookup and verify its result's account.
        query=urlencode({'name':name,'status':'active','per_page':50})
        rows=api('GET','/zones?'+query,stage='zone_lookup')
        require(isinstance(rows,list),'zone lookup returned an invalid inventory')
        if rows:
            require(len(rows)==1 and isinstance(rows[0],dict) and rows[0].get('account',{}).get('id') == account
                    and rows[0].get('name') == name and re.fullmatch('[a-f0-9]{32}', rows[0].get('id','')),
                    'cannot confirm zone ownership')
            return rows[0]['id']
    raise Stop('zone unavailable')


def gate_settings(account, name, api=request, *, recheck=False):
    scope='/accounts/'+account+'/workers/scripts'
    stage='worker_inventory_recheck' if recheck else 'worker_inventory'
    rows=api('GET',scope,stage=stage)
    require(isinstance(rows,list) and all(isinstance(row,dict) and isinstance(row.get('id'),str)
            and row['id'] for row in rows),'worker inventory returned an invalid record')
    names=[row['id'] for row in rows]
    require(len(names)==len(set(names)) and ORIGIN_SERVICE in names and name!=ORIGIN_SERVICE,
            'worker inventory cannot confirm canonical service ownership')
    if name not in names:
        return None
    settings=api('GET',scope+'/'+name+'/settings',stage='existing_gate_settings_recheck' if recheck else 'existing_gate_settings')
    require(isinstance(settings,dict) and isinstance(settings.get('bindings'),list),'existing gate settings could not be verified')
    return settings


def gate_name(host):
    return 'svc-' + hashlib.sha256((OWNER + '/' + host).encode()).hexdigest()[:16]


def policy_floor(ids):
    require(all(isinstance(i, str) and RID.fullmatch(i) for i in ids), 'invalid report identifier')
    return base64.b64encode(zlib.compress(json.dumps(sorted(set(ids)),separators=(',',':')).encode())).decode()


def read_ownership(settings, host):
    if settings is None:
        return None
    b = {r.get('name'):r for r in settings.get('bindings',[])}
    require(b.get('GATE_OWNER',{}).get('text') == OWNER and b.get('SITE_HOST',{}).get('text') == host
            and b.get('ORIGIN',{}).get('type') == 'service' and b['ORIGIN'].get('service') == ORIGIN_SERVICE,
            'existing worker is not this gate')
    old = json.loads(zlib.decompress(base64.b64decode(b['PUBLISHER_FLOOR']['text'])))
    require(isinstance(old,list) and all(isinstance(i,str) and RID.fullmatch(i) for i in old)
            and b.get('GATE_PHASE',{}).get('text') in ('routes','data','research'), 'invalid previous policy')
    return {'ids':set(old), 'phase':b['GATE_PHASE']['text']}


def route_patterns(host, manifest):
    # Each wildcard is terminal so query strings on pretty URLs and file URLs match.
    # The canonical root catch-all is owned by the normal release and never written.
    out = {host+'/.well-known/edge-release/*'}
    for prefix in ('', *('/'+l for l in LOC)):
        if prefix and prefix not in ('/ko','/ja','/ar'):
            out.add(host+prefix+'/*')
        else:
            out.update(host+prefix+'/'+seg+'*' for seg in ('reports','blog','data'))
    for key in manifest.get('managed_shared_paths', []):
        key = key.lstrip('/')
        require(not re.search(r'[^a-zA-Z0-9/_.-]',key) and '..' not in key.split('/'), 'unsupported shared route')
        parts = key.split('/')
        loc = parts.pop(0) if parts[0] in LOC else ''
        stem = parts[0]
        prefix = host + ('/'+loc if loc else '') + '/'
        if not stem or stem in ('index','index.html'):
            out.add(prefix)
            out.add(prefix+'index*')
        else:
            stem = stem.split('.')[0]
            if stem.startswith('sitemap'):
                stem = 'sitemap'
            require(stem in ('data','blog','reports','rss','feed','atom','llms','sitemap','charts','search',
                             'market-views','market_views','newsfeed','research','topics','institutions'),
                    'unknown shared public namespace')
            out.add(prefix+stem+'*')
    require(host+'/*' not in out, 'canonical route is immutable')
    return sorted(out)


def route_plan(rows, host, gate, desired):
    by_pattern = {}
    for r in rows:
        p = r['pattern']
        require(p not in by_pattern, 'ambiguous existing route')
        by_pattern[p] = r
    require(by_pattern.get(host+'/*',{}).get('script') == ORIGIN_SERVICE, 'canonical route ownership changed')
    for p in desired:
        if p in by_pattern:
            require(by_pattern[p].get('script') == gate and by_pattern[p].get('id'), 'route already owned')
    for pattern, row in by_pattern.items():
        bare = re.sub(r'^https?://','',pattern)
        bare_host, _, path = bare.partition('/')
        if not fnmatch.fnmatchcase(host,bare_host):
            continue
        if path=='*' and bare_host == host and pattern != bare:
            require(row.get('script') == ORIGIN_SERVICE,'scheme-specific canonical owner changed')
        if path=='*' or row.get('script') == gate:
            continue
        # Another equal or more-specific route could bypass the gate. Keep it intact and stop.
        for p in desired:
            proposed = p[len(host)+1:]
            old_prefix, new_prefix = path.rstrip('*'), proposed.rstrip('*')
            if (proposed.endswith('*') and old_prefix.startswith(new_prefix)) or proposed == path:
                raise Stop('conflicting existing path route')
    return [p for p in desired if p not in by_pattern]


def stage_objects(out, manifest, prefix, bucket, client):
    require(re.fullmatch(PREFIX+r'[0-9]+-[0-9]+/',prefix), 'invalid isolated object prefix')
    seen=set()
    for d in manifest['replacements'].values():
        digest=d['sha256']
        require(SHA.fullmatch(digest) and d['key'] == prefix+'objects/'+digest and type(d['size']) is int,
                'invalid isolated object descriptor')
        if digest in seen:
            continue
        seen.add(digest)
        p=out/'objects'/digest
        require(p.is_file() and not p.is_symlink() and p.stat().st_size==d['size'], 'invalid staged object size')
        with p.open('rb') as f:
            require(hashlib.file_digest(f,'sha256').hexdigest()==digest,'invalid staged content')
            f.seek(0)
            client.put_object(Bucket=bucket, Key=d['key'], Body=f, ContentType=d['content_type'], IfNoneMatch='*',
                              Metadata={'sha256':digest})
        h=client.head_object(Bucket=bucket,Key=d['key'])
        require(h.get('Metadata',{}).get('sha256')==digest and h.get('ContentLength')==d['size'],
                'object verification failed')
    require(seen,'no clean replacements to stage')
    print('Isolated replacement objects verified:',len(seen),flush=True)


def upload(script, manifest, bindings, api=request):
    source=MODULE.read_text()
    require(source.count(MARKER)==1,'unrecognized gate source')
    source=source.replace(MARKER,json.dumps(manifest,ensure_ascii=True,separators=(',',':')))
    require(len(source.encode())<8_000_000,'gate bundle too large')
    meta={'main_module':'index.js','compatibility_date':'2026-10-04',
          'bindings':bindings,'observability':{'enabled':False},'logpush':False}
    api('PUT', script, stage='gate_module_upload', files={
        'metadata':(None,json.dumps(meta),'application/json'),
        'index.js':('index.js',source,'application/javascript+module')})
    api('POST',script+'/subdomain',stage='disable_public_previews',json={'enabled':False,'previews_enabled':False})
    sub=api('GET',script+'/subdomain',stage='verify_public_previews')
    require(sub.get('enabled') is False and sub.get('previews_enabled') is False,'gate preview configuration unverified')


def undo_created(created, route_url, gate, api=request):
    for pattern, ident in reversed(created):
        rows=api('GET',route_url,stage='rollback_route_lookup')
        live=next((r for r in rows if r.get('pattern')==pattern),None)
        if live is None:
            continue
        require(live.get('id')==ident and live.get('script')==gate,'created route changed owner; left untouched')
        api('DELETE',route_url+'/'+ident,stage='rollback_created_route')


def get_status(origin, path, method='HEAD'):
    # Purposefully no API credentials, cookies or automatic redirects on public acceptance.
    with requests.request(method,origin+path,timeout=(5,20),allow_redirects=False,stream=True) as r:
        return r.status_code, r.headers


def object_digest(origin,path):
    size=0
    digest=hashlib.sha256()
    with requests.get(origin+path,timeout=(8,90),allow_redirects=False,stream=True,
                      headers={'Accept-Encoding':'identity'}) as r:
        if r.status_code!=200:
            return r.status_code,r.headers,'',0
        for chunk in r.iter_content(1024*256):
            size+=len(chunk)
            if size>160*1024*1024: return 0,{},'',0
            digest.update(chunk)
        return r.status_code,r.headers,digest.hexdigest(),size


def verify_replacements(origin,manifest,check=object_digest,read=public_get):
    descriptors=manifest['replacements']
    if not descriptors:
        return True
    state=lambda:source_state(lambda path:read(origin,path))
    before=state()
    successor=before['release_id']!=manifest['release_id']
    def valid(entry):
        key,d=entry
        status,h,digest,n=check(origin,'/'+key)
        if status!=200: return False
        if h.get('x-publisher-privacy')=='filtered':
            return 'no-store' in h.get('Cache-Control','') and (digest,n)==(d['sha256'],d['size'])
        if not successor or h.get('x-origin-class')!='edge-static': return False
        pin='/.well-known/edge-release/'+before['release_id']+'/'+key
        status,_,pin_digest,pin_size=check(origin,pin)
        return status==200 and (pin_digest,pin_size)==(digest,n)
    with ThreadPoolExecutor(max_workers=4) as pool:
        if not all(pool.map(valid,descriptors.items())): return False
    if successor:
        current=json.loads(read(origin,'/data/catalog.json'))
        if catalog_ids(current) or set(manifest['blocked_report_ids']).intersection(row.get('id') for row in current['items']):
            return False
    return before==state()


def verify_live(origin, manifest, control, getter=get_status):
    protected=list(manifest['blocked_paths'])
    first='/reports/'+manifest['blocked_report_ids'][0]+'.html'
    protected+=['/'+l+first for l in LOC]+['/.well-known/edge-release/'+manifest['release_id']+first, first+'?verify=1']
    def hidden(path):
        status, headers=getter(origin,path)
        if status==403 and path.split('?',1)[0] in manifest['blocked_paths'] and headers.get('cf-ray'):
            # The pre-existing perimeter rule blocks canonical detail requests before Workers.
            # Independent locale and pinned requests below must still return this gate's 410.
            return True
        return status==410 and headers.get('x-publisher-privacy')=='blocked' and 'no-store' in headers.get('Cache-Control','') and 'noindex' in headers.get('X-Robots-Tag','')
    with ThreadPoolExecutor(max_workers=8) as pool:
        ok = all(pool.map(hidden,protected))
    if not ok:
        return False
    status, h=getter(origin,control)
    if status != 200 or 'x-publisher-privacy' in h:
        return False
    return verify_replacements(origin,manifest)


def active_version(api, script):
    d=api('GET',script+'/deployments',stage='active_gate_version')
    return active_rollback_target(d['deployments'])[1]


def run(phase,out,api=request):
    env=os.environ
    repo=env.get('GITHUB_REPOSITORY','')
    require(env.get('GITHUB_ACTIONS')=='true' and env.get('GITHUB_EVENT_NAME')=='workflow_dispatch'
            and env.get('GITHUB_WORKFLOW_REF')==repo+'/.github/workflows/publisher-privacy-gate.yml@refs/heads/main'
            and env.get('GITHUB_REF')=='refs/heads/main','manual default-branch workflow required')
    account=env['CLOUDFLARE_ACCOUNT_ID']
    serial=env.get('GITHUB_RUN_ID','')+'-'+env.get('GITHUB_RUN_ATTEMPT','')
    require(re.fullmatch('[a-f0-9]{32}',account) and re.fullmatch('[0-9]+-[0-9]+',serial),'invalid execution identity')
    host=site_host(env['PORTAL_SITE_URL'])
    origin='https://'+host
    name=gate_name(host)
    prefix=PREFIX+serial+'/'
    print('Checking canonical zone ownership.',flush=True)
    zone=zone_for(host,account,api)
    routes='/zones/'+zone+'/workers/routes'
    script='/accounts/'+account+'/workers/scripts/'+name
    print('Checking account Worker inventory and existing gate ownership.',flush=True)
    settings=gate_settings(account,name,api)
    previous=read_ownership(settings,host)
    require(not previous or previous['phase']=='routes' or phase=='data','cannot downgrade an active data gate')
    old_version=active_version(api,script) if previous else None
    known=sorted(previous['ids']) if previous else []
    manifest_path=out/'manifest.json'
    read = None
    if phase=='data':
        import boto3
        from botocore.config import Config
        require(env.get('R2_ACCOUNT_ID')==account,'R2 account differs from gate account')
        client=boto3.client('s3',endpoint_url=f'https://{account}.r2.cloudflarestorage.com',region_name='auto',
                            config=Config(request_checksum_calculation='when_required',response_checksum_validation='when_required'),
                            aws_access_key_id=env['R2_ACCESS_KEY_ID'],aws_secret_access_key=env['R2_SECRET_ACCESS_KEY'])
        from slot_source import SlotSource
        read = SlotSource(client,env['R2_BUCKET'],lambda:source_state(lambda path:public_get(origin,path)))
    build(origin,out,prefix,phase,read=read,include_research=(phase=='data'),previous_urls=[origin+'/reports/'+i+'.html' for i in known],min_reports=68)
    manifest=json.loads(manifest_path.read_bytes())
    ids=manifest['blocked_report_ids']
    require(set(known)<=set(ids) and len(set(ids))>=68,'historical policy floor lost')
    floor=policy_floor(ids)
    require(len(floor.encode())<=4800,'policy floor exceeds settings size')
    plans=route_patterns(host,manifest)
    initial=api('GET',routes,stage='route_inventory')
    to_create=route_plan(initial,host,name,plans)
    require(previous is not None or all(r.get('script')!=name for r in initial),'unrecognized gate routes exist')
    if phase=='data':
        stage_objects(out,manifest,prefix,env['R2_BUCKET'],client)
    control='/reports/institutions/bernstein/'
    require(get_status(origin,control)[0]==200,'unrelated report control unavailable before activation')
    state=source_state(lambda path:public_get(origin,path))
    require((state['release_id'],state['tree_sha256'])==(manifest['release_id'],manifest['tree_sha256']),
            'release changed before activation')
    plain={'GATE_OWNER':OWNER,'GATE_PHASE':('research' if phase=='data' else 'routes'),'SITE_HOST':host,'PUBLISHER_FLOOR':floor,'PRIVACY_PREFIX':prefix}
    bindings=[{'name':k,'type':'plain_text','text':v} for k,v in plain.items()]
    bindings.append({'name':'ORIGIN','type':'service','service':ORIGIN_SERVICE})
    if phase=='data':
        bindings.append({'name':'PRIVACY_BUCKET','type':'r2_bucket','bucket_name':env['R2_BUCKET']})
    require(route_plan(api('GET',routes,stage='route_inventory_recheck'),host,name,plans)==to_create,'route ownership changed before activation')
    print('Rechecking account inventory immediately before upload.',flush=True)
    require(gate_settings(account,name,api,recheck=True)==settings,'gate ownership changed before upload')
    print('Confirmed existing origin and independent gate ownership. New path routes:',len(to_create),flush=True)
    created=[]
    try:
        upload(script,manifest,bindings,api)
        for p in to_create:
            outrow=api('POST',routes,stage='route_create',json={'pattern':p,'script':name})
            ident=outrow.get('id','')
            require(re.fullmatch(r'[a-zA-Z0-9_-]+',ident),'provider did not return new route identity')
            created.append((p,ident))
        require(not route_plan(api('GET',routes,stage='verify_routes'),host,name,plans),'activated route set incomplete')
        for attempt in range(8):
            try:
                if verify_live(origin,manifest,control):
                    print('Public acceptance passed; blocked original report count:',len(ids),flush=True)
                    return
            except requests.RequestException:
                pass
            time.sleep(min(30,2**attempt))
        raise Stop('public acceptance did not converge')
    except Exception:
        # Capture and check every exact ID before deletion. A pre-existing route is never deleted.
        undo_created(created,routes,name,api)
        if previous and old_version:
            # A lost upload response can still mean the new version went live.
            current=api('GET',script+'/settings',stage='rollback_gate_ownership')
            now=read_ownership(current,host)
            if now is not None and active_version(api,script)!=old_version:
                require(any(b.get('name')=='PRIVACY_PREFIX' and b.get('text')==prefix
                            for b in current['bindings']), 'gate changed elsewhere; left untouched')
                api('POST',script+'/deployments',stage='restore_gate_version',json={'strategy':'percentage','versions':[{'version_id':old_version,'percentage':100}]})
                require(active_version(api,script)==old_version,'previous independent gate version not restored')
        print('Rolled back newly created routes:',len(created),flush=True)
        raise


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--phase',choices=('routes','data'),required=True)
    ap.add_argument('--out',type=Path,required=True)
    args=ap.parse_args()
    try:
        run(args.phase,args.out)
    except Stop as err:
        print('Gate activation stopped:',str(err),file=sys.stderr)
        return 1
    except Exception as err:
        # Provider errors sometimes include signed requests, endpoint metadata or account IDs.
        print('Gate activation stopped at an unexpected error ('+type(err).__name__+').',file=sys.stderr)
        return 1
    return 0


if __name__=='__main__':
    sys.exit(main())
