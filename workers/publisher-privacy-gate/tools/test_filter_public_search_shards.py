import hashlib
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parent))
import filter_public_search_shards as f


class Tests(unittest.TestCase):
    def setUp(self):
        self.store, self.saved = {}, {}
        self.worker_count=2
    def save(self,path,body,kind):
        self.assertEqual(kind,'application/json');self.saved[path]=body
    def run_gate(self):
        return f.build_search_shards(read=self.store.__getitem__,ids={'blocked'},save=self.save,workers=self.worker_count)
    def fixture(self,name,batches,*,hashes=False):
        prefix='data/search_index_'+name+'/'; period,partition,stamp=('date','day','240101') if name=='current' else ('month','month','2401')
        descriptors=[];allitems=[]
        for i,rows in enumerate(batches,1):
            filename='shard_'+stamp+('-'+str(i).zfill(4) if len(batches)>1 else '')+'.json'
            items=[{'id':rid,'text':text} for rid,text in rows];allitems+=items
            body=f._compact({'items':items});d={'file':filename,'bytes':len(body),'item_count':len(items),period:stamp}
            if hashes:d['sha256']=hashlib.sha256(body).hexdigest()
            self.store[prefix+filename]=body;descriptors.append(d)
        size=self.aggregate_size(allitems)
        v={'schema_version':1,'partition':partition,'item_count':len(allitems),
           'total_bytes':sum(i['bytes'] for i in descriptors),'shards':descriptors,
           'text_storage_size_bytes':size,'text_pruned_dates':['old'],'extra':'keep'}
        self.store[prefix+'manifest.json']=f._pretty(v)+b'\n';return prefix,descriptors,allitems
    @staticmethod
    def aggregate_size(items):
        v={'schema_version':1,'sources':{'source':5},'item_count':len(items),'items':items,'text_storage_size_bytes':0}
        for _ in range(8):v['text_storage_size_bytes']=len(f._pretty(v))+1
        return v['text_storage_size_bytes']
    def test_both_manifests_scan_every_file_and_remove_only_matching_records(self):
        cur,cd,allitems=self.fixture('current',[[('blocked','秘密正文'),('ok','keep ✓')],[('outside','Unrelated text about the issuer')]],hashes=True)
        hist,hd,_=self.fixture('history',[[('blocked','完整摘录')]])
        result=self.run_gate()
        self.assertEqual(result,dict(scanned_files=3,changed_files=2,changed_manifests=2,removed_rows=2,removed_report_ids=1))
        self.assertNotIn(cur+cd[1]['file'],self.saved)
        for root,rows,kept,safe in [(cur,cd,[r for r in allitems if r['id']!='blocked'],1),(hist,hd,[],0)]:
            m=json.loads(self.saved[root+'manifest.json'])
            first=self.saved[root+rows[0]['file']]
            self.assertNotIn(b'blocked',first)
            self.assertEqual(m['shards'][0]['bytes'],len(first))
            self.assertEqual(m['shards'][0]['item_count'],safe)
            self.assertEqual(m['item_count'],len(kept))
            self.assertEqual(m['total_bytes'],sum(d['bytes'] for d in m['shards']))
            self.assertEqual(m['text_storage_size_bytes'],self.aggregate_size(kept))
            self.assertEqual(m['extra'],'keep');self.assertEqual(m['text_pruned_dates'],['old'])
        self.assertEqual(json.loads(self.saved[hist+hd[0]['file']]),{'items':[]})
        self.assertEqual(json.loads(self.saved[cur+'manifest.json'])['shards'][0]['sha256'],
                         hashlib.sha256(self.saved[cur+cd[0]['file']]).hexdigest())
    def test_clean_files_are_never_overridden(self):
        self.fixture('current',[[('ok','留存')]]);self.fixture('history',[])
        self.assertEqual(self.run_gate()['changed_files'],0);self.assertEqual(self.saved,{})
    def test_untrusted_manifest_references_and_mismatched_shards_are_rejected(self):
        self.fixture('history',[])
        for bad in ('duplicate','path','bytes','count','digest'):
            with self.subTest(bad=bad):
                prefix,ds,_=self.fixture('current',[[('ok','sample')]],hashes=True)
                p=prefix+'manifest.json';m=json.loads(self.store[p])
                if bad=='duplicate':m['shards']*=2
                if bad=='path':m['shards'][0]['file']='../other.json'
                if bad=='bytes':self.store[prefix+ds[0]['file']]+=b' '
                if bad=='count':m['item_count']+=1
                if bad=='digest':m['shards'][0]['sha256']='0'*64
                self.store[p]=f._pretty(m)
                with self.assertRaises(ValueError):self.run_gate()
                self.assertEqual(self.saved,{})

if __name__=='__main__':
    unittest.main()
