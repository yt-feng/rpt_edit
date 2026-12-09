"""Filter public research from a verified release. All I/O is injected or local.

read(path, optional=False) supplies verified immutable slot bytes (None for a missing
optional file). Its to_file(path, target) method streams a large object to a verified
private temporary file. No repository, network, private member catalog or API is modified.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'scripts'))
from portal_report_visibility import member_only_report

ID = re.compile(r'[a-f0-9]{24}')
MAX_ROW = 24 * 1024 * 1024
CHUNK = 128 * 1024
TYPE = 'application/json; charset=utf-8'
DETAIL = 'data/report_details/'
LARGE = 'data/search_index.json'


def require(ok, what):
    if not ok:
        raise ValueError(what)


def no_duplicates(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), 'Duplicate JSON object property')
    return obj


class JsonTokens:
    """Read top-level delimiters and bounded individual values from a UTF-8 stream."""
    def __init__(self, stream):
        self.stream = stream
        self.text = ''
        self.i = 0
        self.end = False
        self.decoder = json.JSONDecoder(object_pairs_hook=no_duplicates)

    def fill(self, amount=CHUNK):
        self.text = self.text[self.i:]
        self.i = 0
        text = self.stream.read(amount)
        self.text += text
        self.end = not text

    def peek(self):
        while True:
            while self.i < len(self.text) and self.text[self.i] in ' \n\r\t':
                self.i += 1
            if self.i < len(self.text):
                return self.text[self.i]
            if self.end:
                return ''
            self.fill()

    def take(self, token):
        require(self.peek() == token, 'Unexpected search index delimiter')
        self.i += 1

    def value(self, limit):
        require(self.peek() != '', 'Unexpected end of search index')
        while True:
            try:
                v, end = self.decoder.raw_decode(self.text, self.i)
            except json.JSONDecodeError:
                n = len(self.text) - self.i
                require(not self.end and n < limit, 'Invalid or oversized search index entry')
                self.fill(min(limit + 1 - n, max(CHUNK, n)))
                continue
            require(end - self.i <= limit, 'Oversized search index entry')
            # A JSON number can be split in the middle. Confirm the delimiter on the next read.
            if end == len(self.text) and not self.end:
                self.fill(CHUNK)
                continue
            self.i = end
            return v


def filter_aggregate(source, cleaned, ids):
    """Parse actual top-level JSON and retain one individual report in memory at a time."""
    known = {'schema_version','updated_at_bjt','item_count','sources','items','text_storage_limit_bytes',
             'text_pruned_dates','text_storage_size_bytes'}
    tag = '-publisher-private-streamed-items-'
    total = removed = removed_chars = 0
    metadata = {}
    with source.open(encoding='utf-8', newline='') as src, cleaned.with_suffix('.rows').open('w+b') as rows:
        tokens = JsonTokens(src)
        tokens.take('{')
        while tokens.peek() != '}':
            key = tokens.value(1024)
            require(isinstance(key,str) and key in known and key not in metadata, 'Unknown or duplicate aggregate field')
            tokens.take(':')
            if key != 'items':
                metadata[key] = tokens.value(1024*1024)
            else:
                metadata[key] = tag
                tokens.take('[')
                while tokens.peek() != ']':
                    row = tokens.value(MAX_ROW)
                    require(isinstance(row,dict) and set(row) == {'id','text'} and isinstance(row['id'],str)
                            and ID.fullmatch(row['id']) and isinstance(row['text'],str), 'Unexpected full text row')
                    total += 1
                    if row['id'] in ids:
                        removed += 1
                        removed_chars += len(row['text'])
                    else:
                        if rows.tell(): rows.write(b',\n')
                        raw = json.dumps(row,ensure_ascii=False,indent=2).encode('utf-8')
                        rows.write(b'    ' + raw.replace(b'\n',b'\n    '))
                    if tokens.peek() == ']': break
                    tokens.take(',')
                    require(tokens.peek() != ']', 'Unexpected trailing array separator')
                tokens.take(']')
            if tokens.peek() == '}': break
            tokens.take(',')
            require(tokens.peek() != '}', 'Unexpected trailing object separator')
        tokens.take('}')
        require(not tokens.peek() and metadata.get('items') == tag and metadata.get('schema_version') == 1
                and type(metadata.get('item_count')) is int and metadata['item_count'] == total
                and type(metadata.get('text_storage_size_bytes')) is int, 'Incomplete or inconsistent full text index')
        require('sources' not in metadata or isinstance(metadata['sources'],dict) and all(
            isinstance(k,str) and re.fullmatch('[A-Za-z0-9_]+',k) and type(v) is int
            for k,v in metadata['sources'].items()), 'Unknown source counters')
        if removed:
            metadata['item_count'] = total - removed
            marker = json.dumps(tag).encode()
            rowsize = rows.tell()
            def parts():
                raw = (json.dumps(metadata,ensure_ascii=False,indent=2)+'\n').encode()
                require(raw.count(marker) == 1, 'Ambiguous aggregate template')
                left,right = raw.split(marker)
                return left + (b'[\n' if rowsize else b'['), (b'\n  ]' if rowsize else b']') + right
            for _ in range(8):
                left,right = parts()
                size = len(left)+rowsize+len(right)
                if metadata['text_storage_size_bytes'] == size: break
                metadata['text_storage_size_bytes'] = size
            else: raise ValueError('Unstable aggregate size')
            rows.seek(0)
            with cleaned.open('wb') as dst:
                dst.write(left)
                shutil.copyfileobj(rows,dst,CHUNK)
                dst.write(right)
            require(cleaned.stat().st_size == size, 'Incomplete filtered aggregate')
    return {'rows':total,'removed_rows':removed,'removed_characters':removed_chars}


def detail_rows(raw):
    data = json.loads(raw,object_pairs_hook=no_duplicates)
    require(isinstance(data,dict) and data.get('schema_version') == 1 and isinstance(data.get('reports'),dict)
            and set(data) <= {'reports','schema_version','updated_at_bjt'}, 'Unexpected detail shard schema')
    for key,entry in data['reports'].items():
        require(ID.fullmatch(key) and isinstance(entry,dict) and set(entry)=={'item','related'} and isinstance(entry['item'],dict)
                and entry['item'].get('id') == key and isinstance(entry['related'],list), 'Malformed report detail')
        for r in entry['related']:
            require(isinstance(r,dict) and isinstance(r.get('id'),str) and ID.fullmatch(r['id']), 'Malformed related report')
    return data


def build_research_overlay(*, read, ids, out, prefix, manifest, workers=4):
    from filter_public_search_shards import build_search_shards
    out = Path(out)
    require(not out.resolve().is_relative_to(ROOT) and out.is_dir(), 'Expected a release directory outside the repository')
    require(re.fullmatch(r'[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)*/',prefix) and '..' not in prefix.split('/'), 'Invalid immutable object prefix')
    require(1 <= workers <= 8 and callable(getattr(read,'to_file',None)), 'Expected bounded workers and verified streaming input')
    initial = set(ids) | set(manifest['blocked_report_ids'])
    require(initial and all(isinstance(i,str) and ID.fullmatch(i) for i in initial), 'Invalid restricted inventory')
    all_ids = set(initial)
    staged = {}
    objects = out/'objects'
    objects.mkdir(mode=0o700,exist_ok=True)
    def describe(key,size,digest,typ):
        staged[key] = {'key':prefix+'objects/'+digest, 'size':size, 'sha256':digest,
                       'content_type':typ if ';' in typ else typ+'; charset=utf-8'}
    def save(key,raw,typ):
        sha = hashlib.sha256(raw).hexdigest()
        (objects/sha).write_bytes(raw)
        describe(key,len(raw),sha,typ)
    def save_file(key,path):
        with path.open('rb') as f:
            sha=hashlib.file_digest(f,'sha256').hexdigest()
        size=path.stat().st_size
        path.replace(objects/sha)
        describe(key,size,sha,TYPE)
    with TemporaryDirectory(prefix='.research-',dir=out) as scratch:
        work = Path(scratch)
        def acquire(bucket):
            key = f'{bucket:02x}.json'
            raw = read(DETAIL+key,optional=True)
            if raw is None: return None
            require(isinstance(raw,bytes) and len(raw) <= 24*1024*1024, 'Unexpected detail shard size')
            rows = detail_rows(raw)['reports']
            discovered = set()
            for k,r in rows.items():
                require(k.startswith(key[:2]), 'Misplaced detail shard entry')
                for item in [r['item'],*r['related']]:
                    if member_only_report(item): discovered.add(item['id'])
            (work/key).write_bytes(raw)
            return key,discovered
        detail_files=[]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for result in pool.map(acquire,range(256)):
                if result:
                    key,found = result
                    all_ids.update(found)
                    detail_files.append(key)
        require(detail_files,'No public detail shards found')
        stats={'files':len(detail_files),'changed_files':0,'rows':0,'removed_rows':0,
               'removed_related_cards':0,'removed_related_cards_on_public_reports':0}
        for key in detail_files:
            data=detail_rows((work/key).read_bytes())
            rows=data['reports']
            dirty=False
            for rid,entry in list(rows.items()):
                stats['rows']+=1
                filtered=[r for r in entry['related'] if r['id'] not in all_ids]
                removed=len(entry['related'])-len(filtered)
                stats['removed_related_cards']+=removed
                if rid in all_ids:
                    del rows[rid];stats['removed_rows']+=1;dirty=True
                elif removed:
                    entry['related']=filtered;stats['removed_related_cards_on_public_reports']+=removed;dirty=True
            if dirty:
                stats['changed_files']+=1
                save(DETAIL+key,(json.dumps(data,ensure_ascii=False,indent=2)+'\n').encode(),TYPE)
        source,clean = work/'original.json',work/'filtered.json'
        read.to_file(LARGE,source)
        require(source.is_file() and 0 < source.stat().st_size <= 512*1024*1024,'Invalid aggregate input file')
        aggregate=filter_aggregate(source,clean,all_ids)
        if aggregate['removed_rows']: save_file(LARGE,clean)
        # The phase's private source receipt must cover both dated index inventories.
        # The helper validates every advertised partition, including unchanged ones.
        shards=build_search_shards(read=read,ids=all_ids,save=save,workers=workers)
    manifest['blocked_report_ids']=sorted(all_ids)
    manifest['blocked_paths']=sorted(set(manifest['blocked_paths'])|{f'/reports/{i}.html' for i in all_ids})
    manifest['replacements'].update(staged)
    manifest['managed_shared_paths']=sorted(set(manifest['managed_shared_paths'])|set(staged))
    if isinstance(ids,set): ids.update(all_ids)
    return {'details':stats,'aggregate':aggregate,'search_shards':shards,'new_restricted_ids':len(all_ids-initial)}
