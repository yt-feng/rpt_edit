"""Filter all officially advertised current and historical full-text search shards.

read(path) supplies immutable bytes for the selected release. save(path, bytes,
content_type) stages an overlay object. Neither callback takes a leading slash.
Only changed public objects are staged. A shard emptied by filtering must still
replace its original URL so a bookmarked or cached manifest cannot expose it.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import re


def _require(value, message):
    if not value:
        raise ValueError(message)


def _uint(x):
    return type(x) is int and x >= 0


def _compact(x):
    return json.dumps(x, ensure_ascii=False, separators=(',', ':')).encode()


def _pretty(x):
    return json.dumps(x, ensure_ascii=False, indent=2).encode()


_EMPTY = len(_pretty({'items': []}))
_ONE = len(_pretty({'items': [{}]}))
_TWO = len(_pretty({'items': [{}, {}]}))


def _projected_source_size(source_size, old_count, new_count, removed_bytes):
    # The publisher's text_storage_size_bytes includes its aggregate JSON's
    # own decimal width. The current and history manifests carry that size.
    if new_count == 0 < old_count:
        removed_bytes += (_ONE - _EMPTY) - (_TWO - _ONE)
    base = source_size - removed_bytes + len(str(new_count)) - len(str(old_count)) - len(str(source_size))
    measure = base + len(str(source_size))
    for _ in range(8):
        _require(measure >= 0, 'Invalid source storage size for a search manifest')
        revised = base + len(str(measure))
        if measure == revised:
            return measure
        measure = revised
    raise ValueError('Unstable search source storage size')


def build_search_shards(*, read, ids, save, workers=4):
    _require(type(workers) is int and 1 <= workers <= 16, 'Invalid search scan worker count')
    ids = frozenset(ids)
    summary = dict(scanned_files=0, changed_files=0, changed_manifests=0, removed_rows=0, removed_report_ids=0)
    all_removed = set()
    for name, partition, digits in [('current','day',6), ('history','month',4)]:
        root = f'data/search_index_{name}/'
        manifest_path = root+'manifest.json'
        manifest = json.loads(read(manifest_path))
        _require(manifest.get('schema_version')==1 and manifest.get('partition')==partition and
                 isinstance(manifest.get('shards'),list), 'Unexpected public search manifest')
        shards = manifest['shards']
        _require(len(shards) <= 4096, 'Unexpected number of public search shards')
        names = set()
        for desc in shards:
            _require(isinstance(desc,dict), 'Bad public search shard descriptor')
            filename = desc.get('file')
            match = re.fullmatch(rf'shard_(\d{{{digits}}})(?:-(\d{{4}}))?\.json',filename or '')
            key = 'date' if partition=='day' else 'month'
            _require(match and match[1]==desc.get(key) and filename not in names and
                     _uint(desc.get('item_count')) and _uint(desc.get('bytes')), 'Invalid public search shard descriptor')
            if 'sha256' in desc:
                _require(re.fullmatch('[0-9a-f]{64}',str(desc['sha256'])), 'Invalid public search digest')
            names.add(filename)
        old_count=sum(s['item_count'] for s in shards)
        old_bytes=sum(s['bytes'] for s in shards)
        _require(_uint(manifest.get('item_count')) and manifest['item_count']==old_count and
                 _uint(manifest.get('total_bytes')) and manifest['total_bytes']==old_bytes, 'Public search manifest totals disagree')
        def filter_one(desc):
            path = root + desc['file']
            raw = read(path)
            _require(len(raw)==desc['bytes'] and (
                     'sha256' not in desc or hashlib.sha256(raw).hexdigest()==desc['sha256']),
                     'Public search shard differs from its manifest')
            value=json.loads(raw)
            rows=value.get('items') if isinstance(value,dict) else None
            _require(isinstance(rows,list) and len(rows)==desc['item_count'] and
                     all(isinstance(r,dict) and isinstance(r.get('id'),str) and isinstance(r.get('text'),str) for r in rows),
                     'Public search shard has invalid records')
            removed=[r for r in rows if r['id'] in ids]
            if not removed:
                return None
            kept=[r for r in rows if r['id'] not in ids]
            clean=_compact({**value,'items':kept})
            updated={**desc,'bytes':len(clean),'item_count':len(kept)}
            if 'sha256' in desc:
                updated['sha256']=hashlib.sha256(clean).hexdigest()
            # Size contributed by each row within a nonempty aggregate's items
            # array, with the exact publisher indentation and UTF-8 encoding.
            dropped=sum(len(_pretty({'items':[{},r]}))-_ONE for r in removed)
            return path, clean, updated, len(removed), dropped, {r['id'] for r in removed}

        changed_rows, dropped_bytes = 0, 0
        revised_shards = list(shards)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for n,result in enumerate(pool.map(filter_one,shards)):
                summary['scanned_files']+=1
                if result is None:
                    continue
                path, clean, revised_shards[n], count, dropped, hit_ids = result
                save(path,clean,'application/json')
                changed_rows+=count
                dropped_bytes+=dropped
                all_removed.update(hit_ids)
                summary['changed_files']+=1
        if changed_rows:
            new_count=old_count-changed_rows
            updated={**manifest,'shards':revised_shards,'item_count':new_count,
                     'total_bytes':sum(r['bytes'] for r in revised_shards)}
            if 'text_storage_size_bytes' in updated:
                size=updated['text_storage_size_bytes']
                _require(_uint(size), 'Invalid search source storage size')
                updated['text_storage_size_bytes']=_projected_source_size(size, old_count, new_count, dropped_bytes)
            save(manifest_path, _pretty(updated)+b'\n', 'application/json')
            summary['changed_manifests']+=1
            summary['removed_rows']+=changed_rows
    summary['removed_report_ids']=len(all_removed)
    return summary
