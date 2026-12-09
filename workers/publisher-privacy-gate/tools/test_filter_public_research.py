import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import filter_public_research as r

BAD='aa'+'1'*22
NEW='bb'+'2'*22
GOOD='cc'+'3'*22
CLEAN='dd'+'4'*22
PREFIX='publisher-privacy/releases/unit/'
def encode(obj):
    return (json.dumps(obj,ensure_ascii=False,indent=2)+'\n').encode()

def large(items):
    return {'schema_version':1,'updated_at_bjt':'fixture','item_count':len(items),'sources':{'source_rows':len(items)},
            'items':items,'text_storage_limit_bytes':10000000,'text_pruned_dates':[],'text_storage_size_bytes':0}

def detail(*rows):
    return encode({'schema_version':1,'reports':{item['id']:{'item':item,'related':related} for item,related in rows}})

class Reader:
    def __init__(self,data): self.data=data;self.reads=[];self.streams=[]
    def __call__(self,key,optional=False):
        self.reads.append(key)
        if key==r.LARGE:raise AssertionError('large object was buffered')
        return self.data.get(key) if optional else self.data[key]
    def to_file(self,key,path): self.streams.append(key);path.write_bytes(self.data[key])

class Tests(unittest.TestCase):
    def test_streams_long_rows_and_preserves_whitespace_within_text_and_unknown_subjects(self):
        with TemporaryDirectory() as temp:
            source,target=Path(temp)/'src',Path(temp)/'clean'
            long='有关 Jefferies 的其他机构资料“页”\n\t☃'*32_000
            for compact in [True,False]:
                obj=large([{'id':BAD,'text':'restricted words'}, {'id':GOOD,'text':long}])
                source.write_bytes(json.dumps(obj,ensure_ascii=False,separators=(',',':')).encode() if compact else encode(obj))
                result=r.filter_aggregate(source,target,{BAD});clean=target.read_bytes();filtered=json.loads(clean)
                self.assertEqual((result['rows'],result['removed_rows'],result['removed_characters']),(2,1,16))
                self.assertEqual(filtered['items'],[{'id':GOOD,'text':long}])
                self.assertEqual(filtered['text_storage_size_bytes'],len(clean))
                self.assertEqual(filtered['item_count'],1)
                self.assertEqual(encode(filtered),clean)
    def test_unknown_data_refused_and_clean_input_not_rewritten(self):
        with TemporaryDirectory() as temp:
            raw,out=Path(temp)/'input',Path(temp)/'out'
            raw.write_bytes(encode(large([{'id':GOOD,'text':'keep'}])))
            self.assertEqual(r.filter_aggregate(raw,out,{BAD})['removed_rows'],0)
            self.assertFalse(out.exists())
            for obj in [{**large([]),'unexpected':[]},{**large([]),'item_count':8},large([{'id':BAD,'mystery':'hidden'}]),
                        large([{'id':'id not supported','text':'x'}])]:
                raw.write_bytes(encode(obj))
                with self.assertRaises(ValueError):r.filter_aggregate(raw,out,{BAD})
            raw.write_bytes(b'{"items":[],"items":[]}')
            with self.assertRaises(ValueError):r.filter_aggregate(raw,out,{BAD})
            with self.assertRaises(ValueError):r.detail_rows(encode({'schema_version':1,'reports':{BAD:{'item':{'id':GOOD},'related':[]}}}))
    def test_all_removed_file_still_exists_and_matches_recorded_size(self):
        with TemporaryDirectory() as temp:
            raw,out=Path(temp)/'in',Path(temp)/'out'
            raw.write_bytes(encode(large([{'id':BAD,'text':'long lost'}])))
            self.assertEqual(r.filter_aggregate(raw,out,{BAD})['removed_rows'],1)
            data=out.read_bytes();obj=json.loads(data)
            self.assertEqual(obj['items'],[]);self.assertEqual(obj['text_storage_size_bytes'],len(data))
    def test_injected_io_cross_shard_discovery_and_preexisting_overlay_preserved(self):
        other={'id':GOOD,'bank':'GS','title':'Coverage of Jefferies'}
        old={'id':BAD,'bank':'JEF'}
        new={'id':NEW,'publisher':'Other','filename':'01.【ＪＥＦ】金融.pdf'}
        data={r.DETAIL+'aa.json':detail((old,[new])),
              r.DETAIL+'bb.json':detail(({'id':NEW},[old])),
              r.DETAIL+'cc.json':detail((other,[{'id':NEW},{'id':BAD},{'id':CLEAN}])),
              r.DETAIL+'dd.json':detail(({'id':CLEAN},[other])),
              r.LARGE:encode(large([{'id':NEW,'text':'private excerpt'},{'id':GOOD,'text':'names Jefferies safely'}]))}
        state={'blocked_report_ids':[BAD],'blocked_paths':['/reports/old.html'],'replacements':{'data/catalog.json':{'placeholder':True}},'managed_shared_paths':['data/catalog.json']}
        reader=Reader(data);ids={BAD}
        with TemporaryDirectory() as temp:
            def shards(**kw):
                self.assertEqual(kw['ids'],{BAD,NEW});self.assertIs(kw['read'],reader)
                kw['save']('data/search_index_current/shard_unit.json',b'{"items":[]}', 'application/json')
                return {'removed_rows':1}
            with patch('filter_public_search_shards.build_search_shards',side_effect=shards):
                stats=r.build_research_overlay(read=reader,ids=ids,out=Path(temp),prefix=PREFIX,manifest=state)
            self.assertEqual(stats['new_restricted_ids'],1);self.assertEqual(ids,{BAD,NEW})
            self.assertEqual(reader.streams,[r.LARGE]);self.assertEqual(len(reader.reads),256)
            self.assertEqual(stats['details']['removed_rows'],2);self.assertEqual(stats['details']['removed_related_cards_on_public_reports'],2)
            self.assertEqual(state['blocked_report_ids'],sorted(ids));self.assertIn('/reports/'+NEW+'.html',state['blocked_paths'])
            self.assertEqual(state['replacements']['data/catalog.json'],{'placeholder':True})
            self.assertNotIn(r.DETAIL+'dd.json',state['replacements'])
            def clean(path):
                d=state['replacements'][path]
                body=(Path(temp)/'objects'/d['sha256']).read_bytes();self.assertEqual(hashlib.sha256(body).hexdigest(),d['sha256'])
                self.assertEqual(d['key'],PREFIX+'objects/'+d['sha256']);self.assertEqual(d['size'],len(body))
                return json.loads(body)
            self.assertEqual(clean(r.DETAIL+'bb.json')['reports'],{})
            self.assertEqual(clean(r.DETAIL+'cc.json')['reports'][GOOD],{'item':other,'related':[{'id':CLEAN}]})
            self.assertEqual(clean(r.LARGE)['items'],[{'id':GOOD,'text':'names Jefferies safely'}])
            self.assertEqual(sorted(state['replacements']),state['managed_shared_paths'])
            self.assertEqual([f.name for f in Path(temp).iterdir()],['objects'])
    def test_bad_shard_does_not_modify_manifest(self):
        raw=Reader({r.DETAIL+'dd.json': detail(({'id':GOOD},[]))})
        m={'blocked_report_ids':[BAD],'blocked_paths':[],'managed_shared_paths':[],'replacements':{}}
        with TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError,'Misplaced'):
                r.build_research_overlay(read=raw,ids={BAD},out=Path(temp),prefix=PREFIX,manifest=m)
        self.assertFalse(m['replacements']);self.assertFalse(m['managed_shared_paths'])
if __name__=='__main__':unittest.main()
