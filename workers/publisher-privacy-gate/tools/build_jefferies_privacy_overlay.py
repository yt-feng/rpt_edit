#!/usr/bin/env python3
"""Build a temporary overlay from a single public release. This program only sends GET requests."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from portal_report_visibility import member_only_report, public_catalog_projection

HUB = '/reports/institutions/jefferies/'
REPORT = re.compile(r'^/reports/([a-f0-9]{24})\.html$')
LOCALES = ('ko', 'ja', 'ar')
GENERATION = re.compile(r'[0-9a-f]{32}')
RELEASE_STATE = '/.well-known/edge-state'


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, separators=(',', ':')) + '\n').encode()


def check(condition, message):
    if not condition:
        raise ValueError(message)


def public_get(origin, path, *, optional=False):
    # No redirects, cookies or authorization. Only generator-owned, same-origin paths.
    u = urlsplit(path)
    check(not u.scheme and not u.netloc and path.startswith('/') and not path.startswith('//')
          and not any(x in path for x in ('..', '?', '#', '\\', '\n', '\r')), 'Invalid public input path')
    with tempfile.TemporaryFile() as body:
        result = subprocess.run(['curl', '--disable', '--silent', '--show-error', '--compressed', '--retry', '2',
                                 '--connect-timeout', '8', '--max-time', '120', '--max-filesize', str(160*1024*1024),
                                 '--output', '/dev/fd/' + str(body.fileno()), '--write-out', '%{http_code}', origin+path],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(body.fileno(),))
        status = result.stdout.decode()
        if optional and not result.returncode and (status in ('404','410') or (path == HUB and status == '403')):
            return None
        check(not result.returncode and status == '200', 'Public input unavailable: ' + re.sub(r'[a-f0-9]{24,}', '<id>', path) + ' (' + status + ')')
        check(body.seek(0, 2) <= 160*1024*1024, 'Public input exceeded its size limit')
        body.seek(0)
        return body.read()


def same_origin_path(origin, href, *, base='/'):
    target = urlsplit(urljoin(origin + base, href))
    check(not target.username and not target.password, 'Unexpected credentialed public link')
    if (target.scheme, target.netloc) == (urlsplit(origin).scheme, urlsplit(origin).netloc):
        return target.path
    return ''


class HubLinks(HTMLParser):
    def __init__(self, origin):
        super().__init__()
        self.origin, self.ids = origin, set()
    def handle_starttag(self, tag, attrs):
        if tag == 'a' and (href := dict(attrs).get('href')):
            path = same_origin_path(self.origin, href, base=HUB)
            if match := REPORT.fullmatch(path):
                self.ids.add(match[1])


def catalog_ids(catalog):
    check(isinstance(catalog, dict) and isinstance(catalog.get('items'), list) and catalog['items'],
          'Invalid public catalog')
    ids = {row['id'] for row in catalog['items'] if member_only_report(row)}
    check(all(isinstance(i, str) and re.fullmatch('[a-f0-9]{24}',i) for i in ids), 'Unexpected public report ID format')
    return ids


def source_state(read):
    value = json.loads(read(RELEASE_STATE))
    check(isinstance(value,dict) and GENERATION.fullmatch(str(value.get('release_id') or ''))
          and re.fullmatch(r'[0-9a-f]{64}', str(value.get('tree_sha256') or '')) and value.get('slot') in ('a','b'),
          'Unrecognized public release state')
    return value


def collect_routes(origin, read, previous_catalog=None, previous_urls=None):
    # A legacy hub is publisher-scoped. If it points at an unrelated catalog row
    # (for example a future related-content widget), that row must stay public.
    catalog = json.loads(read('/data/catalog.json'))
    ids = catalog_ids(catalog)
    known_public_ids = {row['id'] for row in catalog['items'] if isinstance(row, dict) and row.get('id')} - ids
    if previous_catalog:
        ids |= catalog_ids(previous_catalog)
    if previous_urls:
        check(isinstance(previous_urls,list), 'Previous URL inventory must be a list')
        for url in previous_urls:
            path = same_origin_path(origin, url)
            if match := REPORT.fullmatch(path):
                ids.add(match[1])
            else:
                check(path == HUB, 'Unexpected previous URL outside the restricted report or hub inventory')
    raw = read(HUB, optional=True)
    if raw:
        hub = HubLinks(origin); hub.feed(raw.decode()); hub.close()
        ids |= hub.ids - known_public_ids
    return catalog, ids


def build(origin, out, prefix, phase='routes', *, read=None, previous_catalog=None, previous_urls=None,
          min_reports=1, expected_release=None, include_research=False):
    parsed = urlsplit(origin)
    check(parsed.scheme == 'https' and parsed.hostname and not parsed.username and not parsed.password and not parsed.port
          and not parsed.path.strip('/') and not parsed.query and not parsed.fragment,'Expected bare HTTPS origin')
    origin = origin.rstrip('/')
    check(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_/-]*/',prefix) and '//' not in prefix and '..' not in prefix,
          'Expected an isolated object-key prefix')
    check(not out.exists() or not any(out.iterdir()),'Output directory must be empty')
    check(not out.resolve().is_relative_to(REPO_ROOT),'Generated inventories must be outside the repository')
    read = read or (lambda path, **kw: public_get(origin,path,**kw))
    state = source_state(read)
    check(not expected_release or expected_release == state['release_id'], 'The expected public release is no longer active')
    catalog, ids = collect_routes(origin,read,previous_catalog,previous_urls)
    check(len(ids) >= min_reports, 'Restricted inventory is below the required minimum')
    manifest = {'schema_version':1, 'release_id':state['release_id'], 'tree_sha256':state['tree_sha256'],
                'blocked_report_ids': sorted(ids), 'blocked_paths': sorted({HUB, *(f'/reports/{rid}.html' for rid in ids)}),
                'managed_shared_paths': [], 'replacements': {}}
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    if phase == 'data':
        if include_research:
            from filter_public_research import build_research_overlay
            print(json.dumps(build_research_overlay(read=read, ids=ids, out=out, prefix=prefix, manifest=manifest, workers=4)), flush=True)
        build_data(origin, read, catalog, ids, out, prefix, manifest)
    elif phase != 'routes':
        raise ValueError('Unknown overlay phase')
    check(source_state(read) == state,'Public release changed during collection; discard this candidate')
    (out/'manifest.json').write_bytes(json_bytes(manifest))
    return {'release_id':state['release_id'], 'blocked_reports':len(ids), 'blocked_paths':len(manifest['blocked_paths']),
            'replacements':len(manifest['replacements']), 'replacement_bytes':sum(r['size'] for r in manifest['replacements'].values())}


def locale_free_path(path):
    return re.sub(r'^/[A-Za-z]{2,3}(?:-[A-Za-z]{2,5})?(?=/)', '', path)


def blocked_url(origin, url, ids):
    path = locale_free_path(same_origin_path(origin, url))
    r = REPORT.fullmatch(path)
    return (bool(r) and r[1] in ids) or bool(re.fullmatch(
        r'/reports/institutions/(?:jefferies|jef|杰富瑞|傑富瑞|富瑞)(?:/.*)?', path, re.I))


def prune_sitemap(raw, origin, ids):
    # Keep the exact XML, including alternate-language metadata and namespaces.
    # The pinned site's urlset serialization has standalone <url> children.
    root = ET.fromstring(raw)
    check(root.tag.rsplit('}',1)[-1]=='urlset','Unexpected sitemap type')
    entries = root.findall('./{*}url')
    locs = [row.findtext('./{*}loc') or '' for row in entries]
    check(all(locs),'Sitemap entry has no location')
    remove = [blocked_url(origin, url, ids) for url in locs]
    if not any(remove):
        return raw
    count = 0
    def replace(match):
        nonlocal count
        i=count; count+=1
        check(i < len(remove), 'Unexpected sitemap row count')
        return b'' if remove[i] else match[0]
    revised = re.sub(rb'<url(?:\s[^>]*)?>[\s\S]*?</url>',replace,raw)
    check(count == len(entries) and len(ET.fromstring(revised).findall('./{*}url')) == len(entries)-sum(remove), 'Unexpected sitemap row structure')
    return revised


def filter_catalog(raw, ids, total):
    value=json.loads(raw)
    check(isinstance(value.get('items'),list),'Unrecognized catalog format')
    rows=value['items']
    keep=[r for r in rows if isinstance(r,dict) and r.get('id') not in ids and not member_only_report(r)]
    check(all(isinstance(r,dict) for r in rows),'Invalid catalog row')
    clean = {**value,'items':keep,'item_count':len(keep)}
    for k in ('member_only_text','member_only_blog_slugs'):
        clean.pop(k,None)
    if 'total_item_count' in clean:
        clean['total_item_count']=total
    return (json_bytes(clean) if clean != value else raw),len(keep)


def filter_translation(raw, ids):
    value=json.loads(raw)
    fields=value.get('fields')
    check(isinstance(fields,list) and isinstance(value.get('rows'),list),'Unrecognized translated catalog format')
    kept=[]
    for row in value['rows']:
        check(isinstance(row,list) and len(row)==len(fields)+1 and isinstance(row[0],str),'Unexpected translated catalog row')
        # IDs are taken from the source catalog so translated issuer names cannot conceal a row.
        if row[0] not in ids and not member_only_report(dict(zip(fields,row[1:]))):
            kept.append(row)
    if len(kept) == len(value['rows']):
        return raw,len(kept)
    return json_bytes({**value,'rows':kept,'item_count':len(kept)}),len(kept)


def build_data(origin, read, catalog, ids, out, prefix, manifest):
    objects=out/'objects';objects.mkdir(mode=0o700,exist_ok=True)
    replacements=manifest['replacements']
    def save(path, raw, typ):
        digest=hashlib.sha256(raw).hexdigest()
        (objects/digest).write_bytes(raw)
        replacements[path]={'key':prefix+'objects/'+digest,'sha256':digest,'size':len(raw),
                            'content_type':typ+'; charset=utf-8'}
    def update(path, raw, original, typ):
        if original!=raw:
            save(path,raw,typ)
    total=sum(r.get('id') not in ids and not member_only_report(r) for r in catalog['items'])
    # The source catalog was fetched and parsed once under the current pinned release.
    public=public_catalog_projection(catalog)
    check(not any(r.get('id') in ids for r in public['items']), 'Historical restricted records have changed publisher classification')
    if public != catalog:
        # Keep byte compatibility with the formal publisher and runtime restoration.
        save('data/catalog.json', (json.dumps(public, ensure_ascii=False, indent=2)+'\n').encode('utf-8'), 'application/json')
    for filename in ('catalog_preview.json','catalog_recommendations.json'):
        path='data/'+filename; raw=read('/'+path,optional=True)
        if raw is not None:
            clean,_=filter_catalog(raw,ids,total)
            update(path,clean,raw,'application/json')
    # Preserve manifest-bound integrity/read counts for the localized catalog pair.
    i18n_path='data/i18n/manifest.json'; i18n_raw=read('/'+i18n_path,optional=True)
    if i18n_raw is not None:
        locales=json.loads(i18n_raw); dirty=False
        for code, files in locales.get('catalog_overlays',{}).items():
            if code not in LOCALES: continue
            for kind,filename in [('full','catalog-titles.json'),('preview','catalog-preview.json')]:
                if kind not in files: continue
                descriptor=files[kind];path=f'data/i18n/{code}/{filename}'
                check(descriptor.get('path')==path,'Unexpected locale catalog path')
                raw=read('/'+path)
                check(hashlib.sha256(raw).hexdigest()==descriptor.get('sha256') and len(raw)==descriptor.get('byte_size'),
                      'Locale catalog differs from its public release manifest')
                clean,n=filter_translation(raw,ids)
                if clean != raw:
                    save(path,clean,'application/json')
                    descriptor.update(sha256=replacements[path]['sha256'],byte_size=len(clean),item_count=n)
                    dirty=True
        if 'catalog_item_count' in locales and locales['catalog_item_count'] != total:
            # The shared manifest references the full public source catalog.
            locales['catalog_item_count']=total
            dirty=True
        if dirty:
            save(i18n_path,json_bytes(locales),'application/json')
    # Select only this origin's advertised XML leaf sitemaps, plus the Chinese
    # submission mirrors. Maps that have no restricted URL retain their exact bytes.
    root = ET.fromstring(read('/sitemap.xml'))
    check(root.tag.rsplit('}',1)[-1]=='sitemapindex','Invalid sitemap index')
    paths=set()
    for row in root.findall('./{*}sitemap/{*}loc'):
        path=same_origin_path(origin,row.text or '')
        if not path:continue
        check(re.fullmatch(r'/sitemap-[A-Za-z0-9_-]+\.xml',path),'Unexpected published sitemap location')
        paths.add(path)
    def convert(path):
        original=read(path,optional=path not in paths)
        if original is None:return None
        clean=prune_sitemap(original,origin,ids)
        return (path[1:],clean) if clean!=original else None
    with ThreadPoolExecutor(max_workers=4) as pool:
        for item in pool.map(convert,sorted(paths|{'/sitemap-baidu.xml','/sitemap-sogou.xml'})):
            if item:save(*item,'application/xml')
    manifest['managed_shared_paths']=sorted(replacements)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--origin', required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--prefix', default='portal-privacy/overlay/')
    p.add_argument('--phase', choices=['routes','data'], default='routes')
    p.add_argument('--release-id')
    p.add_argument('--min-reports', type=int, default=1)
    p.add_argument('--previous-catalog', type=Path)
    p.add_argument('--previous-urls', type=Path)
    args=p.parse_args()
    old = lambda path: json.loads(path.read_bytes()) if path else None
    print(json.dumps(build(args.origin,args.out,args.prefix,args.phase,expected_release=args.release_id,
                           previous_catalog=old(args.previous_catalog),previous_urls=old(args.previous_urls),min_reports=args.min_reports)))


if __name__ == '__main__':
    main()
